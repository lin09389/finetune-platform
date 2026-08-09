from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from agent_session.work_unit import (
    WORK_UNIT_TERMINAL_STATUSES,
    WorkUnit,
    WorkUnitResult,
    parse_work_unit,
    require_work_unit_status_transition,
    sanitize_work_unit_event_data,
    serialize_work_unit,
    serialize_work_unit_result,
)
from core.db_manager import dynamic_update, get_db_pool, validate_column_names
from core.storage import APP_DB_PATH

logger = logging.getLogger(__name__)

LEGACY_SUBTASK_RECORD_KIND = "legacy_async_subtask"
WORK_UNIT_RECORD_KIND = "typed_work_unit"
WORK_UNIT_ENVELOPE_SCHEMA_VERSION = 1


class WorkUnitRepositoryError(ValueError):
    """Base class for fail-closed typed WorkUnit persistence errors."""


class WorkUnitIdentityConflict(WorkUnitRepositoryError):
    """Raised when a stable WorkUnit ID is reused for different content."""


class WorkUnitStateConflict(WorkUnitRepositoryError):
    """Raised when an attempt, child revision, or status CAS fails."""


class WorkUnitEventConflict(WorkUnitRepositoryError):
    """Raised when a durable event ID is reused for different content."""


class PromptLeasePayloadConflict(ValueError):
    """Raised when a stable prompt command is reused with another payload."""


class PromptLeaseIdentityConflict(ValueError):
    """Raised when a prompt lease identity is malformed or cannot be bound."""


PROMPT_LEASE_ACTIVE = "active"
PROMPT_LEASE_TERMINAL_STATES = frozenset(
    {"released", "completed", "failed", "interrupted", "cancelled", "manual_review"}
)
PROMPT_LEASE_MAX_ATTEMPTS = 8
_PROMPT_LEASE_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _now() -> str:
    return datetime.now().isoformat()


def _prompt_lease_time(value: datetime | str | None = None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _prompt_lease_timestamp(value: datetime | str | None = None) -> str:
    return _prompt_lease_time(value).strftime(_PROMPT_LEASE_TIME_FORMAT)


def _prompt_lease_payload_digest(payload: Any) -> str:
    try:
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            default=str,
        )
    except (TypeError, ValueError) as exc:
        raise PromptLeaseIdentityConflict("prompt lease payload is not canonical JSON") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _prompt_lease_row(row: Any | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _load(value: str | None, default: Any = None) -> Any:
    if not value:
        return {} if default is None else default
    try:
        return json.loads(value)
    except Exception:
        return {} if default is None else default


def _row(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in ("metadata", "payload"):
        if key in data:
            data[key] = _load(data.get(key))
    return data


def _subtask_row(row: Any | None) -> dict[str, Any] | None:
    data = _row(row)
    if data is None:
        return None
    for key in ("input_json", "result_json", "previous_child_session_ids"):
        if key in data:
            data[key] = _load(data.get(key))
    return data


def _subtask_event_row(row: Any | None) -> dict[str, Any] | None:
    data = _row(row)
    if data is None:
        return None
    if "payload_json" in data:
        data["payload"] = _load(data.pop("payload_json"))
    return data


def _work_unit_envelope(work_unit: WorkUnit) -> dict[str, Any]:
    return {
        "schema_version": WORK_UNIT_ENVELOPE_SCHEMA_VERSION,
        "type": WORK_UNIT_RECORD_KIND,
        "work_unit": serialize_work_unit(work_unit),
    }


def _parse_work_unit_envelope(raw: object) -> WorkUnit:
    if (
        not isinstance(raw, dict)
        or raw.get("schema_version") != WORK_UNIT_ENVELOPE_SCHEMA_VERSION
        or raw.get("type") != WORK_UNIT_RECORD_KIND
    ):
        raise WorkUnitIdentityConflict("invalid typed WorkUnit envelope")
    try:
        return parse_work_unit(raw.get("work_unit"))
    except Exception as exc:
        raise WorkUnitIdentityConflict("invalid typed WorkUnit payload") from exc


def _validate_work_unit_record(data: dict[str, Any] | None) -> WorkUnit:
    if data is None or data.get("record_kind") != WORK_UNIT_RECORD_KIND:
        raise WorkUnitIdentityConflict("typed WorkUnit record is missing")
    work_unit = _parse_work_unit_envelope(data.get("input_json"))
    if (
        data.get("id") != work_unit.work_unit_id
        or data.get("parent_session_id") != work_unit.parent_session_id
        or data.get("plan_fingerprint") != work_unit.plan_fingerprint
    ):
        raise WorkUnitIdentityConflict("typed WorkUnit row binding is invalid")
    return work_unit


def _safe_work_unit_event_payload(
    *,
    work_unit_id: str,
    attempt: int,
    payload: dict[str, Any] | None,
) -> dict[str, Any]:
    safe_payload = sanitize_work_unit_event_data(payload or {})
    return {
        "schema_version": 1,
        "work_unit_id": work_unit_id,
        "attempt": attempt,
        "data": safe_payload,
    }


class AgentSessionRepository:
    def __init__(self, db_path: str = APP_DB_PATH):
        self.db_path = db_path
        self.ensure_schema()

    def ensure_schema(self) -> None:
        get_db_pool(self.db_path).safe_execute_script(
                """
                CREATE TABLE IF NOT EXISTS agent_sessions (
                    id TEXT PRIMARY KEY,
                    chat_session_id TEXT,
                    agent_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    project_path TEXT,
                    provider TEXT,
                    model TEXT,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_parts (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    status TEXT,
                    title TEXT,
                    content TEXT,
                    payload TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_events (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_subtasks (
                    id TEXT PRIMARY KEY,
                    parent_session_id TEXT NOT NULL,
                    child_session_id TEXT,
                    agent_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    record_kind TEXT NOT NULL DEFAULT 'legacy_async_subtask',
                    plan_fingerprint TEXT,
                    work_unit_attempt INTEGER NOT NULL DEFAULT 0,
                    input_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_checked_at TEXT,
                    started_at TEXT,
                    completed_at TEXT,
                    cancelled_at TEXT,
                    restart_count INTEGER NOT NULL DEFAULT 0,
                    previous_child_session_ids TEXT NOT NULL DEFAULT '[]'
                );

                CREATE TABLE IF NOT EXISTS agent_subtask_events (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    parent_session_id TEXT NOT NULL,
                    child_session_id TEXT,
                    event_type TEXT NOT NULL,
                    status TEXT,
                    message TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_agent_subtask_events_task_created
                    ON agent_subtask_events(task_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_agent_subtask_events_parent_created
                    ON agent_subtask_events(parent_session_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_agent_subtask_events_type
                    ON agent_subtask_events(event_type);

                CREATE TABLE IF NOT EXISTS agent_training_links (
                    task_id TEXT PRIMARY KEY,
                    proposal_id TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    owner_id TEXT,
                    part_id TEXT NOT NULL UNIQUE,
                    last_event_sequence INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued',
                    sync_failures INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_training_links_active
                    ON agent_training_links(status, updated_at);
                CREATE INDEX IF NOT EXISTS idx_agent_training_links_session
                    ON agent_training_links(session_id);
                """
            )
        self._ensure_subtask_columns()
        self._ensure_subtask_event_columns()
        self._ensure_training_link_columns()
        self._ensure_prompt_lease_schema()

    def _ensure_prompt_lease_schema(self) -> None:
        """Install the checksum-managed prompt lease migration for direct users.

        Application startup already runs the canonical storage migration pass.
        AgentSessionRepository is also used directly by tests and local
        workers, so it performs the same pass only when the new table is not
        present yet.  The SQL file remains the sole schema definition.
        """

        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'agent_prompt_leases'"
            ).fetchone()
        if row is not None:
            return
        from core.storage import run_schema_migrations

        run_schema_migrations(self.db_path)

    def _ensure_training_link_columns(self) -> None:
        with get_db_pool(self.db_path).get_connection() as conn:
            rows = conn.execute("PRAGMA table_info(agent_training_links)").fetchall()
            existing = {row["name"] for row in rows}
            if "sync_failures" not in existing:
                conn.execute(
                    "ALTER TABLE agent_training_links ADD COLUMN sync_failures INTEGER NOT NULL DEFAULT 0"
                )

    def _ensure_subtask_columns(self) -> None:
        expected = {
            "started_at": "TEXT",
            "completed_at": "TEXT",
            "cancelled_at": "TEXT",
            "restart_count": "INTEGER NOT NULL DEFAULT 0",
            "previous_child_session_ids": "TEXT NOT NULL DEFAULT '[]'",
            "record_kind": "TEXT NOT NULL DEFAULT 'legacy_async_subtask'",
            "plan_fingerprint": "TEXT",
            "work_unit_attempt": "INTEGER NOT NULL DEFAULT 0",
        }
        with get_db_pool(self.db_path).get_connection() as conn:
            rows = conn.execute("PRAGMA table_info(agent_subtasks)").fetchall()
            existing = {row["name"] for row in rows}
            for column, definition in expected.items():
                if column not in existing:
                    validate_column_names([column])
                    conn.execute(f"ALTER TABLE agent_subtasks ADD COLUMN {column} {definition}")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_subtasks_work_unit_plan
                ON agent_subtasks(
                    record_kind,
                    parent_session_id,
                    plan_fingerprint,
                    created_at
                )
                """
            )

    def _ensure_subtask_event_columns(self) -> None:
        expected = {
            "child_session_id": "TEXT",
            "status": "TEXT",
            "payload_json": "TEXT NOT NULL DEFAULT '{}'",
        }
        with get_db_pool(self.db_path).get_connection() as conn:
            rows = conn.execute("PRAGMA table_info(agent_subtask_events)").fetchall()
            existing = {row["name"] for row in rows}
            for column, definition in expected.items():
                if column not in existing:
                    validate_column_names([column])
                    conn.execute(f"ALTER TABLE agent_subtask_events ADD COLUMN {column} {definition}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_subtask_events_task_created ON agent_subtask_events(task_id, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_subtask_events_parent_created ON agent_subtask_events(parent_session_id, created_at)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_subtask_events_type ON agent_subtask_events(event_type)")

    def create_session(self, data: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        session_id = data.get("id") or f"ags_{uuid.uuid4().hex}"
        with get_db_pool(self.db_path).get_connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_sessions
                    (id, chat_session_id, agent_id, status, title, project_path, provider, model, metadata, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    data.get("chat_session_id"),
                    data.get("agent_id") or "build",
                    data.get("status") or "idle",
                    data.get("title") or "Agent Session",
                    data.get("project_path"),
                    data.get("provider"),
                    data.get("model"),
                    _json(data.get("metadata") or {}),
                    now,
                    now,
                ),
            )
        return self.get_session(session_id) or {}

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute("SELECT * FROM agent_sessions WHERE id = ?", (session_id,)).fetchone()
        return _row(row)

    @staticmethod
    def _prompt_lease_identity_matches(
        lease: dict[str, Any],
        *,
        prompt_id: str,
        command_id: str,
        owner_instance_id: str,
        attempt: int | None,
    ) -> bool:
        return bool(
            lease.get("prompt_id") == prompt_id
            and lease.get("command_id") == command_id
            and lease.get("owner_instance_id") == owner_instance_id
            and (attempt is None or int(lease.get("attempt") or 0) == int(attempt))
        )

    @staticmethod
    def _prompt_lease_result(
        status: str,
        lease: dict[str, Any] | None,
        *,
        reason_code: str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"status": status, "lease": lease}
        if reason_code:
            result["reason_code"] = reason_code
        return result

    def get_prompt_lease(self, session_id: str) -> dict[str, Any] | None:
        """Read the one durable prompt lease bound to ``session_id``."""

        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return _prompt_lease_row(row)

    def inspect_prompt_lease(self, session_id: str) -> dict[str, Any] | None:
        """Compatibility name for callers that treat lease reads as inspection."""

        return self.get_prompt_lease(session_id)

    def acquire_prompt_lease(
        self,
        *,
        session_id: str,
        prompt_id: str,
        command_id: str,
        owner_instance_id: str,
        payload: Any,
        lease_seconds: float = 60.0,
        now: datetime | str | None = None,
        max_attempts: int = PROMPT_LEASE_MAX_ATTEMPTS,
        _reclaim_only: bool = False,
    ) -> dict[str, Any]:
        """CAS-admit one prompt using one ``BEGIN IMMEDIATE`` transaction.

        The session row is the sole lease key.  A matching command/payload is
        idempotent; a different payload for the same command is a durable
        identity conflict.  A live owner is reported as a stable ``busy``
        result so callers do not need to inspect process-local task maps.
        """

        identifiers = (session_id, prompt_id, command_id, owner_instance_id)
        if any(not str(value).strip() for value in identifiers):
            raise PromptLeaseIdentityConflict("prompt lease identifiers are required")
        if lease_seconds <= 0:
            raise PromptLeaseIdentityConflict("prompt lease duration must be positive")
        if max_attempts < 1 or max_attempts > PROMPT_LEASE_MAX_ATTEMPTS:
            raise PromptLeaseIdentityConflict("prompt lease max_attempts is outside the bounded range")

        moment = _prompt_lease_time(now)
        acquired_at = _prompt_lease_timestamp(moment)
        expires_at = _prompt_lease_timestamp(moment + timedelta(seconds=float(lease_seconds)))
        digest = _prompt_lease_payload_digest(payload)
        with get_db_pool(self.db_path).get_connection() as conn:
            current = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            lease = _prompt_lease_row(current)
            if lease is None:
                if _reclaim_only:
                    return self._prompt_lease_result(
                        "missing",
                        None,
                        reason_code="prompt_lease_missing",
                    )
                conn.execute(
                    """
                    INSERT INTO agent_prompt_leases (
                        session_id, prompt_id, command_id, owner_instance_id,
                        state, payload_digest, attempt, acquired_at,
                        renewed_at, expires_at, terminal_at
                    ) VALUES (?, ?, ?, ?, 'active', ?, 1, ?, ?, ?, NULL)
                    """,
                    (
                        session_id,
                        prompt_id,
                        command_id,
                        owner_instance_id,
                        digest,
                        acquired_at,
                        acquired_at,
                        expires_at,
                    ),
                )
                created = conn.execute(
                    "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                return self._prompt_lease_result(
                    "acquired",
                    _prompt_lease_row(created),
                    reason_code="prompt_lease_acquired",
                )

            same_command = lease.get("command_id") == command_id
            if same_command and lease.get("payload_digest") != digest:
                raise PromptLeasePayloadConflict(
                    "prompt lease command is already bound to a different payload"
                )
            if same_command:
                # A stable command may already have crossed the process
                # boundary.  Expiry only permits a *different* recovery
                # command to take ownership; it must never replay the same
                # command after losing its heartbeat.
                return self._prompt_lease_result(
                    "idempotent",
                    lease,
                    reason_code="prompt_lease_idempotent",
                )

            is_active = lease.get("state") == PROMPT_LEASE_ACTIVE
            is_expired = _prompt_lease_time(lease.get("expires_at")) <= moment
            if _reclaim_only and (not is_active or not is_expired):
                return self._prompt_lease_result(
                    "busy" if is_active else "not_expired",
                    lease,
                    reason_code=(
                        "prompt_lease_busy" if is_active else "prompt_lease_not_expired"
                    ),
                )
            if is_active and not is_expired:
                return self._prompt_lease_result(
                    "idempotent" if same_command else "busy",
                    lease,
                    reason_code=(
                        "prompt_lease_idempotent"
                        if same_command
                        else "prompt_lease_busy"
                    ),
                )
            reclaimed = is_active and is_expired
            next_attempt = int(lease.get("attempt") or 0) + 1 if reclaimed else 1
            if reclaimed and next_attempt > max_attempts:
                return self._prompt_lease_result(
                    "attempt_exhausted",
                    lease,
                    reason_code="prompt_lease_attempt_limit",
                )
            conn.execute(
                """
                UPDATE agent_prompt_leases
                SET prompt_id = ?, command_id = ?, owner_instance_id = ?,
                    state = 'active', payload_digest = ?, attempt = ?,
                    acquired_at = ?, renewed_at = ?, expires_at = ?, terminal_at = NULL
                WHERE session_id = ?
                  AND ((state = 'active' AND expires_at <= ?) OR state != 'active')
                """,
                (
                    prompt_id,
                    command_id,
                    owner_instance_id,
                    digest,
                    next_attempt,
                    acquired_at,
                    acquired_at,
                    expires_at,
                    session_id,
                    acquired_at,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            status = "reclaimed" if reclaimed else "acquired"
            return self._prompt_lease_result(
                status,
                _prompt_lease_row(updated),
                reason_code=(
                    "prompt_lease_reclaimed"
                    if reclaimed
                    else "prompt_lease_acquired"
                ),
            )

    def reclaim_expired_prompt_lease(self, **kwargs: Any) -> dict[str, Any]:
        """Take over only an expired active lease; never create a new one."""

        kwargs["_reclaim_only"] = True
        return self.acquire_prompt_lease(**kwargs)

    def renew_prompt_lease(
        self,
        *,
        session_id: str,
        prompt_id: str,
        command_id: str,
        owner_instance_id: str,
        attempt: int | None = None,
        lease_seconds: float = 60.0,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        if lease_seconds <= 0:
            raise PromptLeaseIdentityConflict("prompt lease duration must be positive")
        moment = _prompt_lease_time(now)
        timestamp = _prompt_lease_timestamp(moment)
        expires_at = _prompt_lease_timestamp(moment + timedelta(seconds=float(lease_seconds)))
        with get_db_pool(self.db_path).get_connection() as conn:
            current = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            lease = _prompt_lease_row(current)
            if lease is None:
                return self._prompt_lease_result(
                    "not_found", None, reason_code="prompt_lease_missing"
                )
            if not self._prompt_lease_identity_matches(
                lease,
                prompt_id=prompt_id,
                command_id=command_id,
                owner_instance_id=owner_instance_id,
                attempt=attempt,
            ):
                return self._prompt_lease_result(
                    "stale", lease, reason_code="prompt_lease_not_owner"
                )
            if lease.get("state") != PROMPT_LEASE_ACTIVE:
                return self._prompt_lease_result(
                    "terminal", lease, reason_code="prompt_lease_terminal"
                )
            if _prompt_lease_time(lease.get("expires_at")) <= moment:
                return self._prompt_lease_result(
                    "expired", lease, reason_code="prompt_lease_expired"
                )
            conn.execute(
                """
                UPDATE agent_prompt_leases
                SET renewed_at = ?, expires_at = ?
                WHERE session_id = ? AND prompt_id = ? AND command_id = ?
                  AND owner_instance_id = ? AND attempt = ? AND state = 'active'
                """,
                (
                    timestamp,
                    expires_at,
                    session_id,
                    prompt_id,
                    command_id,
                    owner_instance_id,
                    int(lease.get("attempt") or 0),
                ),
            )
            updated = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._prompt_lease_result(
                "renewed",
                _prompt_lease_row(updated),
                reason_code="prompt_lease_renewed",
            )

    def release_prompt_lease(
        self,
        *,
        session_id: str,
        prompt_id: str,
        command_id: str,
        owner_instance_id: str,
        attempt: int | None = None,
        state: str = "released",
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        if state not in PROMPT_LEASE_TERMINAL_STATES:
            raise PromptLeaseIdentityConflict(f"unsupported prompt lease terminal state: {state}")
        timestamp = _prompt_lease_timestamp(now)
        with get_db_pool(self.db_path).get_connection() as conn:
            current = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            lease = _prompt_lease_row(current)
            if lease is None:
                return self._prompt_lease_result(
                    "not_found", None, reason_code="prompt_lease_missing"
                )
            if not self._prompt_lease_identity_matches(
                lease,
                prompt_id=prompt_id,
                command_id=command_id,
                owner_instance_id=owner_instance_id,
                attempt=attempt,
            ):
                return self._prompt_lease_result(
                    "stale", lease, reason_code="prompt_lease_not_owner"
                )
            if lease.get("state") == state:
                return self._prompt_lease_result(
                    "idempotent", lease, reason_code="prompt_lease_idempotent"
                )
            if lease.get("state") != PROMPT_LEASE_ACTIVE:
                return self._prompt_lease_result(
                    "stale", lease, reason_code="prompt_lease_terminal"
                )
            if _prompt_lease_time(lease.get("expires_at")) <= _prompt_lease_time(timestamp):
                return self._prompt_lease_result(
                    "expired", lease, reason_code="prompt_lease_expired"
                )
            conn.execute(
                """
                UPDATE agent_prompt_leases
                SET state = ?, renewed_at = ?, terminal_at = ?
                WHERE session_id = ? AND prompt_id = ? AND command_id = ?
                  AND owner_instance_id = ? AND attempt = ? AND state = 'active'
                """,
                (
                    state,
                    timestamp,
                    timestamp,
                    session_id,
                    prompt_id,
                    command_id,
                    owner_instance_id,
                    int(lease.get("attempt") or 0),
                ),
            )
            updated = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._prompt_lease_result(
                "released",
                _prompt_lease_row(updated),
                reason_code="prompt_lease_released",
            )

    def cancel_prompt_lease(
        self,
        *,
        session_id: str,
        prompt_id: str | None = None,
        command_id: str | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Cancel the current session prompt without trusting a local owner."""

        timestamp = _prompt_lease_timestamp(now)
        with get_db_pool(self.db_path).get_connection() as conn:
            current = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            lease = _prompt_lease_row(current)
            if lease is None:
                return self._prompt_lease_result(
                    "not_found", None, reason_code="prompt_lease_missing"
                )
            if prompt_id is not None and lease.get("prompt_id") != prompt_id:
                return self._prompt_lease_result(
                    "stale", lease, reason_code="prompt_lease_not_current"
                )
            if command_id is not None and lease.get("command_id") != command_id:
                return self._prompt_lease_result(
                    "stale", lease, reason_code="prompt_lease_not_current"
                )
            if lease.get("state") == "cancelled":
                return self._prompt_lease_result(
                    "idempotent", lease, reason_code="prompt_lease_idempotent"
                )
            if lease.get("state") != PROMPT_LEASE_ACTIVE:
                return self._prompt_lease_result(
                    "stale", lease, reason_code="prompt_lease_terminal"
                )
            conn.execute(
                """
                UPDATE agent_prompt_leases
                SET state = 'cancelled', renewed_at = ?, terminal_at = ?
                WHERE session_id = ? AND prompt_id = ? AND command_id = ? AND state = 'active'
                """,
                (
                    timestamp,
                    timestamp,
                    session_id,
                    lease.get("prompt_id"),
                    lease.get("command_id"),
                ),
            )
            updated = conn.execute(
                "SELECT * FROM agent_prompt_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._prompt_lease_result(
                "cancelled",
                _prompt_lease_row(updated),
                reason_code="prompt_lease_cancelled",
            )

    @staticmethod
    def get_session_with_connection(
        conn: sqlite3.Connection,
        session_id: str,
    ) -> dict[str, Any] | None:
        """Read a session through a caller-owned transaction.

        Runtime Units of Work use this narrow seam so the existing session
        state machine can update lifecycle metadata without opening a second
        SQLite connection or committing outside the runtime transaction.
        """

        row = conn.execute(
            "SELECT * FROM agent_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        return _row(row)

    def run_write_with_retry(self, operation, *, attempts: int = 5, base_delay: float = 0.05) -> Any:
        last_exc: Exception | None = None
        for attempt in range(max(1, attempts)):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if "locked" not in str(exc).lower() or attempt >= attempts - 1:
                    raise
                delay = base_delay * (2 ** attempt)
                logger.warning("SQLite write locked; retrying AgentSessionRepository write in %.2fs", delay)
                time.sleep(delay)
        if last_exc:
            raise last_exc
        return operation()

    def list_sessions_by_status(self, statuses: set[str]) -> list[dict[str, Any]]:
        if not statuses:
            return []
        placeholders = ", ".join("?" for _ in statuses)
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM agent_sessions WHERE status IN ({placeholders}) ORDER BY updated_at ASC",
                tuple(sorted(statuses)),
            ).fetchall()
        return [_row(row) or {} for row in rows]

    def list_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_sessions ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [_row(row) or {} for row in rows]

    def list_sessions_for_workspace(self, workspace_id: str, owner_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """Return only sessions owned by ``owner_id`` for a single Workspace.

        Workspace and owner live in JSON metadata for backwards compatibility,
        so this method applies the authorization predicate before exposing any
        row to callers.
        """
        bounded_limit = max(1, min(int(limit), 100))
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_sessions ORDER BY updated_at DESC",
            ).fetchall()
        matches: list[dict[str, Any]] = []
        for row in rows:
            session = _row(row) or {}
            metadata = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
            workspace = metadata.get("workspace") if isinstance(metadata.get("workspace"), dict) else {}
            if str(workspace.get("id") or "") != workspace_id:
                continue
            if str(metadata.get("user_id") or "") != owner_id:
                continue
            matches.append(session)
            if len(matches) >= bounded_limit:
                break
        return matches

    _SESSION_UPDATABLE = {"status", "title", "project_path", "provider", "model", "metadata", "updated_at"}

    def update_session(self, session_id: str, **updates: Any) -> dict[str, Any]:
        if "metadata" in updates:
            updates["metadata"] = _json(updates["metadata"])
        updates["updated_at"] = _now()
        with get_db_pool(self.db_path).get_connection() as conn:
            dynamic_update(conn, "agent_sessions", "id", session_id, updates, self._SESSION_UPDATABLE)
        return self.get_session(session_id) or {}

    @classmethod
    def update_session_with_connection(
        cls,
        conn: sqlite3.Connection,
        session_id: str,
        **updates: Any,
    ) -> dict[str, Any]:
        """Update a session without taking ownership of the transaction."""

        values = dict(updates)
        if "metadata" in values:
            values["metadata"] = _json(values["metadata"])
        values["updated_at"] = _now()
        dynamic_update(
            conn,
            "agent_sessions",
            "id",
            session_id,
            values,
            cls._SESSION_UPDATABLE,
        )
        return cls.get_session_with_connection(conn, session_id) or {}

    def add_part(
        self,
        session_id: str,
        part_type: str,
        *,
        status: str | None = None,
        title: str | None = None,
        content: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _now()
        part_id = f"agp_{uuid.uuid4().hex}"
        with get_db_pool(self.db_path).get_connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_parts (id, session_id, type, status, title, content, payload, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (part_id, session_id, part_type, status, title, content, _json(payload or {}), now, now),
            )
        return self.get_part(part_id) or {}

    _PART_UPDATABLE = {"status", "title", "content", "payload", "type", "updated_at"}

    def update_part(self, part_id: str, **updates: Any) -> dict[str, Any]:
        if "payload" in updates:
            updates["payload"] = _json(updates["payload"])
        updates["updated_at"] = _now()
        with get_db_pool(self.db_path).get_connection() as conn:
            dynamic_update(conn, "agent_parts", "id", part_id, updates, self._PART_UPDATABLE)
        return self.get_part(part_id) or {}

    def update_part_if_status(self, part_id: str, expected_status: str, **updates: Any) -> dict[str, Any] | None:
        if "payload" in updates:
            updates["payload"] = _json(updates["payload"])
        updates["updated_at"] = _now()
        validate_column_names(updates.keys(), self._PART_UPDATABLE)
        assignments = ", ".join(f"{key} = ?" for key in updates)
        values = list(updates.values()) + [part_id, expected_status]
        with get_db_pool(self.db_path).get_connection() as conn:
            changed = conn.execute(
                f"UPDATE agent_parts SET {assignments} WHERE id = ? AND status = ?",
                values,
            ).rowcount
        return self.get_part(part_id) if changed else None

    def get_part(self, part_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute("SELECT * FROM agent_parts WHERE id = ?", (part_id,)).fetchone()
        return _row(row)

    def list_parts(self, session_id: str) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute("SELECT * FROM agent_parts WHERE session_id = ? ORDER BY created_at ASC", (session_id,)).fetchall()
        return [_row(row) or {} for row in rows]

    def create_training_link(
        self,
        *,
        session_id: str,
        owner_id: str | None,
        proposal_id: str,
        task_id: str,
    ) -> dict[str, Any]:
        """Atomically create the one timeline card bound to an approved task.

        The Worker never calls this method.  Repeating the identical request is
        safe; attempting to rebind either task or proposal is rejected.
        """
        session_id, proposal_id, task_id = (str(value or "").strip() for value in (session_id, proposal_id, task_id))
        owner_id = str(owner_id or "").strip() or None
        if not session_id or not proposal_id or not task_id:
            raise ValueError("Training links require session, proposal, and task identifiers")
        now = _now()

        def operation() -> dict[str, Any]:
            with get_db_pool(self.db_path).get_connection() as conn:
                session = conn.execute("SELECT metadata FROM agent_sessions WHERE id = ?", (session_id,)).fetchone()
                if session is None:
                    raise ValueError("Agent session not found")
                metadata = _load(session["metadata"], {})
                session_owner = str(metadata.get("user_id") or "").strip() or None
                if session_owner != owner_id:
                    raise PermissionError("Training link owner does not match Agent session owner")
                if metadata.get("task_mode") not in {"train", "hybrid"}:
                    raise ValueError("Only Train or Hybrid Agent sessions can link training tasks")
                existing = conn.execute(
                    "SELECT * FROM agent_training_links WHERE task_id = ? OR proposal_id = ?",
                    (task_id, proposal_id),
                ).fetchone()
                if existing is not None:
                    link = dict(existing)
                    if (link["task_id"], link["proposal_id"], link["session_id"], link["owner_id"]) != (
                        task_id, proposal_id, session_id, owner_id,
                    ):
                        raise ValueError("Training task or proposal is already bound to another Agent session")
                    return _row(existing) or {}
                part_id = f"agp_{uuid.uuid4().hex}"
                activity = {
                    "kind": "submission",
                    "source_tool": "submit_training",
                    "proposal_id": proposal_id,
                    "task_id": task_id,
                    "status": "queued",
                    "summary": "Training task queued.",
                }
                conn.execute(
                    """INSERT INTO agent_parts (id, session_id, type, status, title, content, payload, created_at, updated_at)
                       VALUES (?, ?, 'tool_result', 'running', ?, ?, ?, ?, ?)""",
                    (part_id, session_id, "训练运行", "Training task queued.", _json({"tool": "submit_training", "training_activity": activity}), now, now),
                )
                conn.execute(
                    """INSERT INTO agent_training_links
                       (task_id, proposal_id, session_id, owner_id, part_id, last_event_sequence, status, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 0, 'queued', ?, ?)""",
                    (task_id, proposal_id, session_id, owner_id, part_id, now, now),
                )
            return self.get_training_link(task_id) or {}

        return self.run_write_with_retry(operation)

    @staticmethod
    def _training_link_row(row: Any | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get_training_link(self, task_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute("SELECT * FROM agent_training_links WHERE task_id = ?", (task_id,)).fetchone()
        return self._training_link_row(row)

    def get_terminal_training_link(self, task_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_training_links WHERE task_id = ? AND status IN ('completed', 'failed', 'cancelled', 'stopped', 'interrupted', 'missing')",
                (task_id,),
            ).fetchone()
        return self._training_link_row(row)

    def list_training_links_for_reconciliation(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                """SELECT * FROM agent_training_links
                   WHERE status NOT IN ('completed', 'failed', 'cancelled', 'stopped', 'interrupted', 'missing')
                   ORDER BY updated_at ASC LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [self._training_link_row(row) or {} for row in rows]

    def advance_training_link(
        self,
        task_id: str,
        *,
        sequence: int,
        status: str,
        activity: dict[str, Any] | None = None,
    ) -> bool:
        """CAS-advance a cursor and its one part in the same SQLite transaction."""
        sequence = int(sequence)
        if sequence < 0:
            raise ValueError("Training event sequence must be non-negative")
        now = _now()

        def operation() -> bool:
            with get_db_pool(self.db_path).get_connection() as conn:
                link = conn.execute("SELECT * FROM agent_training_links WHERE task_id = ?", (task_id,)).fetchone()
                if link is None:
                    return False
                if sequence <= int(link["last_event_sequence"]):
                    return False
                current_status = str(link["status"] or "queued")
                effective_status = current_status if current_status in {"completed", "failed", "cancelled", "stopped", "interrupted", "missing"} else status
                existing_part = conn.execute("SELECT payload FROM agent_parts WHERE id = ?", (link["part_id"],)).fetchone()
                if existing_part is None:
                    raise ValueError("Training link timeline part is missing")
                payload = _load(existing_part["payload"], {})
                if activity is not None:
                    payload["training_activity"] = activity
                terminal = effective_status in {"completed", "failed", "cancelled", "stopped", "interrupted", "missing"}
                conn.execute(
                    "UPDATE agent_parts SET status = ?, title = ?, content = ?, payload = ?, updated_at = ? WHERE id = ?",
                    ("completed" if terminal else "running", "训练运行", str((activity or payload.get("training_activity") or {}).get("summary") or "Training run updated."), _json(payload), now, link["part_id"]),
                )
                changed = conn.execute(
                    """UPDATE agent_training_links
                       SET last_event_sequence = ?, status = ?, sync_failures = 0, updated_at = ?
                       WHERE task_id = ? AND last_event_sequence < ?""",
                    (sequence, effective_status, now, task_id, sequence),
                ).rowcount
                if changed != 1:
                    raise RuntimeError("Training link cursor compare-and-advance lost its write race")
            return True

        return bool(self.run_write_with_retry(operation))

    def record_training_sync_issue(
        self,
        task_id: str,
        *,
        missing: bool,
        missing_after: int = 5,
    ) -> str | None:
        """Persist a safe degraded/missing projection without inventing an event cursor."""
        now = _now()
        threshold = max(1, int(missing_after))

        def operation() -> str | None:
            with get_db_pool(self.db_path).get_connection() as conn:
                link = conn.execute(
                    "SELECT * FROM agent_training_links WHERE task_id = ?", (task_id,)
                ).fetchone()
                if link is None:
                    return None
                current = str(link["status"] or "queued")
                if current in {"completed", "failed", "cancelled", "stopped", "interrupted", "missing"}:
                    return current
                failures = int(link["sync_failures"] or 0) + 1
                next_status = "missing" if missing and failures >= threshold else "degraded"
                part = conn.execute(
                    "SELECT payload FROM agent_parts WHERE id = ?", (link["part_id"],)
                ).fetchone()
                if part is None:
                    raise ValueError("Training link timeline part is missing")
                payload = _load(part["payload"], {})
                activity = payload.get("training_activity")
                if not isinstance(activity, dict):
                    activity = {}
                activity = dict(activity)
                activity["status"] = next_status
                activity["summary"] = (
                    "Training task record is unavailable and needs review."
                    if next_status == "missing"
                    else "Live training progress is temporarily unavailable."
                )
                payload["training_activity"] = activity
                conn.execute(
                    "UPDATE agent_parts SET status = ?, content = ?, payload = ?, updated_at = ? WHERE id = ?",
                    (
                        "completed" if next_status == "missing" else "running",
                        activity["summary"],
                        _json(payload),
                        now,
                        link["part_id"],
                    ),
                )
                conn.execute(
                    "UPDATE agent_training_links SET status = ?, sync_failures = ?, updated_at = ? WHERE task_id = ?",
                    (next_status, failures, now, task_id),
                )
                return next_status

        return self.run_write_with_retry(operation)

    def add_event(self, session_id: str, event_type: str, message: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        event_id = f"age_{uuid.uuid4().hex}"
        now = _now()
        with get_db_pool(self.db_path).get_connection() as conn:
            conn.execute(
                "INSERT INTO agent_events (id, session_id, event_type, message, payload, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (event_id, session_id, event_type, message, _json(payload or {}), now),
            )
        return self.get_event(event_id) or {}

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute("SELECT * FROM agent_events WHERE id = ?", (event_id,)).fetchone()
        return _row(row)

    def list_events(self, session_id: str) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute("SELECT * FROM agent_events WHERE session_id = ? ORDER BY created_at ASC, rowid ASC", (session_id,)).fetchall()
        return [_row(row) or {} for row in rows]

    def list_events_after(self, session_id: str, event_id: str | None) -> list[dict[str, Any]]:
        events = self.list_events(session_id)
        if not event_id:
            return events
        for index, event in enumerate(events):
            if event.get("id") == event_id:
                return events[index + 1 :]
        return events

    @staticmethod
    def _work_unit_row_in_transaction(
        conn: sqlite3.Connection,
        work_unit_id: str,
    ) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT * FROM agent_subtasks
            WHERE id = ? AND record_kind = ?
            """,
            (work_unit_id, WORK_UNIT_RECORD_KIND),
        ).fetchone()
        return _subtask_row(row)

    @staticmethod
    def _ensure_work_unit_event_once(
        conn: sqlite3.Connection,
        *,
        event_id: str,
        work_unit_id: str,
        parent_session_id: str,
        child_session_id: str | None,
        attempt: int,
        event_type: str,
        status: str | None,
        payload: dict[str, Any] | None,
    ) -> bool:
        safe_payload = _safe_work_unit_event_payload(
            work_unit_id=work_unit_id,
            attempt=attempt,
            payload=payload,
        )
        message = event_type
        existing_row = conn.execute(
            "SELECT * FROM agent_subtask_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        existing = _subtask_event_row(existing_row)
        if existing is not None:
            expected = {
                "task_id": work_unit_id,
                "parent_session_id": parent_session_id,
                "child_session_id": child_session_id,
                "event_type": event_type,
                "status": status,
                "message": message,
                "payload": safe_payload,
            }
            if any(existing.get(key) != value for key, value in expected.items()):
                raise WorkUnitEventConflict(
                    f"event ID {event_id} is already bound to different content"
                )
            return False
        conn.execute(
            """
            INSERT INTO agent_subtask_events
                (
                    id, task_id, parent_session_id, child_session_id,
                    event_type, status, message, payload_json, created_at
                )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                work_unit_id,
                parent_session_id,
                child_session_id,
                event_type,
                status,
                message,
                _json(safe_payload),
                _now(),
            ),
        )
        return True

    def create_work_unit_if_absent(self, work_unit: WorkUnit) -> dict[str, Any]:
        if not isinstance(work_unit, WorkUnit):
            raise TypeError("work_unit must be a validated WorkUnit")
        envelope = _work_unit_envelope(work_unit)
        now = _now()

        def operation() -> dict[str, Any]:
            with get_db_pool(self.db_path).get_connection() as conn:
                parent = conn.execute(
                    "SELECT id, agent_id FROM agent_sessions WHERE id = ?",
                    (work_unit.parent_session_id,),
                ).fetchone()
                if parent is None or str(parent["agent_id"]) != "build":
                    raise WorkUnitIdentityConflict(
                        "typed WorkUnit parent must be an existing Build session"
                    )
                existing_row = conn.execute(
                    "SELECT * FROM agent_subtasks WHERE id = ?",
                    (work_unit.work_unit_id,),
                ).fetchone()
                existing = _subtask_row(existing_row)
                if existing is not None:
                    existing_unit = _validate_work_unit_record(existing)
                    if existing_unit != work_unit:
                        raise WorkUnitIdentityConflict(
                            f"WorkUnit ID {work_unit.work_unit_id} has different content"
                        )
                    return existing
                conn.execute(
                    """
                    INSERT INTO agent_subtasks
                        (
                            id, parent_session_id, child_session_id, agent_name,
                            status, record_kind, plan_fingerprint,
                            work_unit_attempt, input_json, result_json, error,
                            created_at, updated_at, last_checked_at, started_at,
                            completed_at, cancelled_at, restart_count,
                            previous_child_session_ids
                        )
                    VALUES (?, ?, NULL, ?, ?, ?, ?, 0, ?, '{}', NULL, ?, ?, NULL,
                            NULL, NULL, NULL, 0, '[]')
                    """,
                    (
                        work_unit.work_unit_id,
                        work_unit.parent_session_id,
                        work_unit.owner,
                        "planned",
                        WORK_UNIT_RECORD_KIND,
                        work_unit.plan_fingerprint,
                        _json(envelope),
                        now,
                        now,
                    ),
                )
                created_row = conn.execute(
                    "SELECT * FROM agent_subtasks WHERE id = ?",
                    (work_unit.work_unit_id,),
                ).fetchone()
                return _subtask_row(created_row) or {}

        return self.run_write_with_retry(operation)

    def get_work_unit_record(self, work_unit_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_subtasks
                WHERE id = ? AND record_kind = ?
                """,
                (work_unit_id, WORK_UNIT_RECORD_KIND),
            ).fetchone()
        data = _subtask_row(row)
        if data is not None:
            _validate_work_unit_record(data)
        return data

    def list_work_unit_records(
        self,
        parent_session_id: str,
        *,
        plan_fingerprint: str | None = None,
    ) -> list[dict[str, Any]]:
        query = """
            SELECT * FROM agent_subtasks
            WHERE parent_session_id = ? AND record_kind = ?
        """
        params: tuple[Any, ...] = (
            parent_session_id,
            WORK_UNIT_RECORD_KIND,
        )
        if plan_fingerprint is not None:
            query += " AND plan_fingerprint = ?"
            params = (*params, plan_fingerprint)
        query += " ORDER BY created_at ASC, rowid ASC"
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, params).fetchall()
        records = [_subtask_row(row) or {} for row in rows]
        for record in records:
            _validate_work_unit_record(record)
        return records

    def advance_work_unit_attempt(
        self,
        work_unit_id: str,
        *,
        expected_attempt: int,
        event_id: str,
    ) -> dict[str, Any]:
        def operation() -> dict[str, Any]:
            with get_db_pool(self.db_path).get_connection() as conn:
                record = self._work_unit_row_in_transaction(conn, work_unit_id)
                work_unit = _validate_work_unit_record(record)
                next_attempt = expected_attempt + 1
                event_payload = {
                    "previous_attempt": expected_attempt,
                    "attempt": next_attempt,
                }
                inserted = self._ensure_work_unit_event_once(
                    conn,
                    event_id=event_id,
                    work_unit_id=work_unit_id,
                    parent_session_id=work_unit.parent_session_id,
                    child_session_id=None,
                    attempt=next_attempt,
                    event_type="work_unit_attempt_advanced",
                    status=None,
                    payload=event_payload,
                )
                if not inserted:
                    return record or {}
                current_attempt = int(record["work_unit_attempt"])
                if current_attempt != expected_attempt:
                    raise WorkUnitStateConflict(
                        "WorkUnit attempt compare-and-swap failed"
                    )
                if str(record["status"]) in WORK_UNIT_TERMINAL_STATUSES:
                    raise WorkUnitStateConflict(
                        "terminal WorkUnit attempts cannot advance"
                    )
                if next_attempt > work_unit.budget.max_attempts:
                    raise WorkUnitStateConflict(
                        "WorkUnit attempt budget is exhausted"
                    )
                previous_child_ids = list(
                    record.get("previous_child_session_ids") or []
                )
                current_child_id = record.get("child_session_id")
                if current_child_id and current_child_id not in previous_child_ids:
                    previous_child_ids.append(current_child_id)
                conn.execute(
                    """
                    UPDATE agent_subtasks
                    SET work_unit_attempt = ?,
                        child_session_id = NULL,
                        previous_child_session_ids = ?,
                        updated_at = ?
                    WHERE id = ? AND record_kind = ? AND work_unit_attempt = ?
                    """,
                    (
                        next_attempt,
                        _json(previous_child_ids),
                        _now(),
                        work_unit_id,
                        WORK_UNIT_RECORD_KIND,
                        expected_attempt,
                    ),
                )
                updated = self._work_unit_row_in_transaction(conn, work_unit_id)
                return updated or {}

        return self.run_write_with_retry(operation)

    def bind_work_unit_child_once(
        self,
        work_unit_id: str,
        *,
        attempt: int,
        child_session_id: str,
        event_id: str,
    ) -> dict[str, Any]:
        if not child_session_id.strip():
            raise WorkUnitStateConflict("child_session_id is required")

        def operation() -> dict[str, Any]:
            with get_db_pool(self.db_path).get_connection() as conn:
                record = self._work_unit_row_in_transaction(conn, work_unit_id)
                work_unit = _validate_work_unit_record(record)
                inserted = self._ensure_work_unit_event_once(
                    conn,
                    event_id=event_id,
                    work_unit_id=work_unit_id,
                    parent_session_id=work_unit.parent_session_id,
                    child_session_id=child_session_id,
                    attempt=attempt,
                    event_type="work_unit_child_bound",
                    status=None,
                    payload={"child_session_id": child_session_id},
                )
                if not inserted:
                    return record or {}
                if int(record["work_unit_attempt"]) != attempt:
                    raise WorkUnitStateConflict(
                        "child revision attempt does not match current WorkUnit"
                    )
                current_child_id = record.get("child_session_id")
                if current_child_id not in {None, child_session_id}:
                    raise WorkUnitStateConflict(
                        "a different child revision is already active"
                    )
                if current_child_id is None:
                    conn.execute(
                        """
                        UPDATE agent_subtasks
                        SET child_session_id = ?, updated_at = ?
                        WHERE id = ? AND record_kind = ?
                          AND work_unit_attempt = ?
                          AND child_session_id IS NULL
                        """,
                        (
                            child_session_id,
                            _now(),
                            work_unit_id,
                            WORK_UNIT_RECORD_KIND,
                            attempt,
                        ),
                    )
                updated = self._work_unit_row_in_transaction(conn, work_unit_id)
                return updated or {}

        return self.run_write_with_retry(operation)

    def transition_work_unit(
        self,
        work_unit_id: str,
        *,
        expected_attempt: int,
        target_status: str,
        event_id: str,
        event_type: str,
        payload: dict[str, Any] | None,
        result: WorkUnitResult | None = None,
        expected_child_session_id: str | None = None,
    ) -> dict[str, Any]:
        def operation() -> dict[str, Any]:
            with get_db_pool(self.db_path).get_connection() as conn:
                record = self._work_unit_row_in_transaction(conn, work_unit_id)
                work_unit = _validate_work_unit_record(record)
                inserted = self._ensure_work_unit_event_once(
                    conn,
                    event_id=event_id,
                    work_unit_id=work_unit_id,
                    parent_session_id=work_unit.parent_session_id,
                    child_session_id=expected_child_session_id,
                    attempt=expected_attempt,
                    event_type=event_type,
                    status=target_status,
                    payload=payload,
                )
                if not inserted:
                    return record or {}
                if int(record["work_unit_attempt"]) != expected_attempt:
                    raise WorkUnitStateConflict(
                        "WorkUnit transition attempt is stale"
                    )
                if (
                    expected_child_session_id is not None
                    and record.get("child_session_id")
                    != expected_child_session_id
                ):
                    raise WorkUnitStateConflict(
                        "WorkUnit transition child revision is stale"
                    )
                current_status = str(record["status"])
                try:
                    require_work_unit_status_transition(
                        current_status,
                        target_status,
                    )
                except ValueError as exc:
                    raise WorkUnitStateConflict(str(exc)) from exc
                result_json: dict[str, Any] = (
                    record.get("result_json") or {}
                )
                if result is not None:
                    if (
                        result.work_unit_id != work_unit_id
                        or result.attempt != expected_attempt
                    ):
                        raise WorkUnitStateConflict(
                            "WorkUnit result identity or attempt is stale"
                        )
                    result_json = serialize_work_unit_result(result)
                elif target_status in {"completed", "degraded"}:
                    raise WorkUnitStateConflict(
                        "terminal WorkUnit transitions require a typed result"
                    )
                now = _now()
                completed_at = (
                    now
                    if target_status in {"completed", "degraded"}
                    else record.get("completed_at")
                )
                cancelled_at = (
                    now
                    if target_status == "cancelled"
                    else record.get("cancelled_at")
                )
                conn.execute(
                    """
                    UPDATE agent_subtasks
                    SET status = ?, result_json = ?, updated_at = ?,
                        completed_at = ?, cancelled_at = ?
                    WHERE id = ? AND record_kind = ? AND work_unit_attempt = ?
                    """,
                    (
                        target_status,
                        _json(result_json),
                        now,
                        completed_at,
                        cancelled_at,
                        work_unit_id,
                        WORK_UNIT_RECORD_KIND,
                        expected_attempt,
                    ),
                )
                updated = self._work_unit_row_in_transaction(conn, work_unit_id)
                return updated or {}

        return self.run_write_with_retry(operation)

    def add_work_unit_event_once(
        self,
        *,
        event_id: str,
        work_unit_id: str,
        attempt: int,
        event_type: str,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        def operation() -> dict[str, Any]:
            with get_db_pool(self.db_path).get_connection() as conn:
                record = self._work_unit_row_in_transaction(conn, work_unit_id)
                work_unit = _validate_work_unit_record(record)
                current_attempt = int(record["work_unit_attempt"])
                if attempt < 0 or attempt > current_attempt:
                    raise WorkUnitStateConflict(
                        "WorkUnit event attempt is ahead of durable state"
                    )
                self._ensure_work_unit_event_once(
                    conn,
                    event_id=event_id,
                    work_unit_id=work_unit_id,
                    parent_session_id=work_unit.parent_session_id,
                    child_session_id=record.get("child_session_id"),
                    attempt=attempt,
                    event_type=event_type,
                    status=None,
                    payload=payload,
                )
                event_row = conn.execute(
                    "SELECT * FROM agent_subtask_events WHERE id = ?",
                    (event_id,),
                ).fetchone()
                return _subtask_event_row(event_row) or {}

        return self.run_write_with_retry(operation)

    def list_work_unit_events(
        self,
        work_unit_id: str,
    ) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            typed = conn.execute(
                """
                SELECT id FROM agent_subtasks
                WHERE id = ? AND record_kind = ?
                """,
                (work_unit_id, WORK_UNIT_RECORD_KIND),
            ).fetchone()
            if typed is None:
                return []
            rows = conn.execute(
                """
                SELECT * FROM agent_subtask_events
                WHERE task_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (work_unit_id,),
            ).fetchall()
        return [_subtask_event_row(row) or {} for row in rows]

    def create_subtask(self, data: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        task_id = data.get("id") or f"agt_{uuid.uuid4().hex}"
        if str(task_id).startswith("wu_"):
            raise WorkUnitIdentityConflict(
                "the wu_ ID prefix is reserved for typed WorkUnits"
            )
        with get_db_pool(self.db_path).get_connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_subtasks
                    (
                        id, parent_session_id, child_session_id, agent_name, status,
                        record_kind, plan_fingerprint, work_unit_attempt,
                        input_json, result_json, error, created_at, updated_at, last_checked_at,
                        started_at, completed_at, cancelled_at, restart_count, previous_child_session_ids
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    data.get("parent_session_id"),
                    data.get("child_session_id"),
                    data.get("agent_name"),
                    data.get("status") or "pending",
                    LEGACY_SUBTASK_RECORD_KIND,
                    None,
                    0,
                    _json(data.get("input_json") or {}),
                    _json(data.get("result_json") or {}),
                    data.get("error"),
                    now,
                    now,
                    data.get("last_checked_at"),
                    data.get("started_at"),
                    data.get("completed_at"),
                    data.get("cancelled_at"),
                    int(data.get("restart_count") or 0),
                    _json(data.get("previous_child_session_ids") or []),
                ),
            )
        return self.get_subtask(task_id) or {}

    _SUBTASK_UPDATABLE = {
        "child_session_id",
        "status",
        "input_json",
        "result_json",
        "error",
        "updated_at",
        "last_checked_at",
        "started_at",
        "completed_at",
        "cancelled_at",
        "restart_count",
        "previous_child_session_ids",
    }

    def update_subtask(self, task_id: str, **updates: Any) -> dict[str, Any]:
        if "input_json" in updates:
            updates["input_json"] = _json(updates["input_json"])
        if "result_json" in updates:
            updates["result_json"] = _json(updates["result_json"])
        if "previous_child_session_ids" in updates:
            updates["previous_child_session_ids"] = _json(updates["previous_child_session_ids"])
        updates["updated_at"] = _now()
        with get_db_pool(self.db_path).get_connection() as conn:
            current = conn.execute(
                "SELECT record_kind FROM agent_subtasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if current is not None and current["record_kind"] != LEGACY_SUBTASK_RECORD_KIND:
                raise WorkUnitStateConflict(
                    "typed WorkUnits require the dedicated CAS update methods"
                )
            dynamic_update(conn, "agent_subtasks", "id", task_id, updates, self._SUBTASK_UPDATABLE)
            row = conn.execute(
                """
                SELECT * FROM agent_subtasks
                WHERE id = ? AND record_kind = ?
                """,
                (task_id, LEGACY_SUBTASK_RECORD_KIND),
            ).fetchone()
        return _subtask_row(row) or {}

    def get_subtask(self, task_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_subtasks
                WHERE id = ? AND record_kind = ?
                """,
                (task_id, LEGACY_SUBTASK_RECORD_KIND),
            ).fetchone()
        return _subtask_row(row)

    def list_subtasks(self, parent_session_id: str, status_filter: str | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT * FROM agent_subtasks
            WHERE parent_session_id = ? AND record_kind = ?
        """
        params: tuple[Any, ...] = (
            parent_session_id,
            LEGACY_SUBTASK_RECORD_KIND,
        )
        if status_filter and status_filter != "all":
            query += " AND status = ?"
            params = (
                parent_session_id,
                LEGACY_SUBTASK_RECORD_KIND,
                status_filter,
            )
        query += " ORDER BY created_at ASC, rowid ASC"
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_subtask_row(row) or {} for row in rows]

    def list_all_subtasks(self, statuses: set[str] | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM agent_subtasks WHERE record_kind = ?"
        params: tuple[Any, ...] = (LEGACY_SUBTASK_RECORD_KIND,)
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            query += f" AND status IN ({placeholders})"
            params = (LEGACY_SUBTASK_RECORD_KIND, *tuple(sorted(statuses)))
        query += " ORDER BY created_at ASC, rowid ASC"
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_subtask_row(row) or {} for row in rows]

    def add_subtask_event(
        self,
        task_id: str,
        parent_session_id: str,
        event_type: str,
        message: str,
        *,
        child_session_id: str | None = None,
        status: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event_id = f"aste_{uuid.uuid4().hex}"
        now = _now()
        with get_db_pool(self.db_path).get_connection() as conn:
            task_row = conn.execute(
                "SELECT record_kind FROM agent_subtasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if task_row is not None and task_row["record_kind"] != LEGACY_SUBTASK_RECORD_KIND:
                raise WorkUnitStateConflict(
                    "typed WorkUnit events require add_work_unit_event_once"
                )
            conn.execute(
                """
                INSERT INTO agent_subtask_events
                    (id, task_id, parent_session_id, child_session_id, event_type, status, message, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, task_id, parent_session_id, child_session_id, event_type, status, message, _json(payload or {}), now),
            )
        return self.get_subtask_event(event_id) or {}

    def get_subtask_event(self, event_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                """
                SELECT event.*
                FROM agent_subtask_events AS event
                JOIN agent_subtasks AS task ON task.id = event.task_id
                WHERE event.id = ? AND task.record_kind = ?
                """,
                (event_id, LEGACY_SUBTASK_RECORD_KIND),
            ).fetchone()
        return _subtask_event_row(row)

    def list_subtask_events(self, task_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT event.*
            FROM agent_subtask_events AS event
            JOIN agent_subtasks AS task ON task.id = event.task_id
            WHERE event.task_id = ? AND task.record_kind = ?
            ORDER BY event.created_at ASC, event.rowid ASC
        """
        params: tuple[Any, ...] = (task_id, LEGACY_SUBTASK_RECORD_KIND)
        if limit is not None:
            query += " LIMIT ?"
            params = (
                task_id,
                LEGACY_SUBTASK_RECORD_KIND,
                max(1, int(limit)),
            )
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_subtask_event_row(row) or {} for row in rows]

    def list_parent_subtask_events(self, parent_session_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT event.*
            FROM agent_subtask_events AS event
            JOIN agent_subtasks AS task ON task.id = event.task_id
            WHERE event.parent_session_id = ? AND task.record_kind = ?
            ORDER BY event.created_at ASC, event.rowid ASC
        """
        params: tuple[Any, ...] = (
            parent_session_id,
            LEGACY_SUBTASK_RECORD_KIND,
        )
        if limit is not None:
            query += " LIMIT ?"
            params = (
                parent_session_id,
                LEGACY_SUBTASK_RECORD_KIND,
                max(1, int(limit)),
            )
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_subtask_event_row(row) or {} for row in rows]

    def summarize_subtask_metrics(self, parent_session_id: str) -> dict[str, Any]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            status_rows = conn.execute(
                """
                SELECT status, COUNT(*) AS count
                FROM agent_subtasks
                WHERE parent_session_id = ? AND record_kind = ?
                GROUP BY status
                """,
                (parent_session_id, LEGACY_SUBTASK_RECORD_KIND),
            ).fetchall()
            event_row = conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM agent_subtask_events AS event
                JOIN agent_subtasks AS task ON task.id = event.task_id
                WHERE event.parent_session_id = ? AND task.record_kind = ?
                """,
                (parent_session_id, LEGACY_SUBTASK_RECORD_KIND),
            ).fetchone()
            recovery_row = conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM agent_subtask_events AS event
                JOIN agent_subtasks AS task ON task.id = event.task_id
                WHERE event.parent_session_id = ?
                  AND task.record_kind = ?
                  AND event.event_type = 'recovered'
                """,
                (parent_session_id, LEGACY_SUBTASK_RECORD_KIND),
            ).fetchone()
            last_event_row = conn.execute(
                """
                SELECT event.*
                FROM agent_subtask_events AS event
                JOIN agent_subtasks AS task ON task.id = event.task_id
                WHERE event.parent_session_id = ? AND task.record_kind = ?
                ORDER BY event.created_at DESC, event.rowid DESC
                LIMIT 1
                """,
                (parent_session_id, LEGACY_SUBTASK_RECORD_KIND),
            ).fetchone()
        by_status = {str(row["status"] or "unknown"): int(row["count"] or 0) for row in status_rows}
        total = sum(by_status.values())
        attention = by_status.get("failed", 0)
        event_count = int(event_row["count"] if event_row else 0)
        recovery_count = int(recovery_row["count"] if recovery_row else 0)
        return {
            "total": total,
            "by_status": by_status,
            "running": by_status.get("running", 0),
            "failed": by_status.get("failed", 0),
            "cancelled": by_status.get("cancelled", 0),
            "completed": by_status.get("completed", 0),
            "attention": attention,
            "recovery_count": recovery_count,
            "event_count": event_count,
            "last_event": _subtask_event_row(last_event_row),
        }
