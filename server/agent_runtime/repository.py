"""SQLite authority for the provider-neutral Pi runtime substrate.

The repository owns reads and transaction construction.  Runtime writes that
span more than one table are implemented by :mod:`agent_runtime.unit_of_work`;
they receive one checked-out connection from the existing SQLite pool and do
not call legacy repository methods that open their own transactions.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.db_manager import get_db_pool
from core.storage import APP_DB_PATH, run_schema_migrations

from .contracts import FORBIDDEN_SECRET_FIELD_NAMES, verify_platform_session_state_digest
from .reducer import SNAPSHOT_SCHEMA_VERSION, replay_events, state_digest

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_ABSOLUTE_HOST_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"']+|/(?:Users|home|var|tmp|etc)/[^\s\"']+)"
)
_AUTHORIZATION_VALUE = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,]+")
_API_KEY_VALUE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_HIDDEN_REASONING_KEY = re.compile(
    r"(?:chain[_-]?of[_-]?thought|reasoning|scratchpad|thoughts?)", re.IGNORECASE
)


class AgentRuntimeRepositoryError(ValueError):
    """Base class for fail-closed runtime persistence errors."""


class RuntimeIdentityConflict(AgentRuntimeRepositoryError):
    """A stable frame/operation/idempotency identity changed its payload."""


class RuntimeSequenceConflict(AgentRuntimeRepositoryError):
    """A journal append would create a duplicate or a sequence gap."""


class RuntimeSnapshotConflict(AgentRuntimeRepositoryError):
    """A snapshot identity or sequence is already bound to different state."""


class RuntimeOutboxConflict(AgentRuntimeRepositoryError):
    """An outbox row cannot be acknowledged by the current delivery lease."""


@dataclass(frozen=True)
class RuntimeWriteResult:
    """The durable rows produced by one command/event transaction."""

    operation: dict[str, Any]
    journal: dict[str, Any]
    outbox: dict[str, Any] | None = None
    duplicate: bool = False

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


def utc_now() -> str:
    return datetime.now(UTC).strftime(_UTC_FORMAT)


def _as_json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return _as_json_value(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(key): _as_json_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_as_json_value(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(_as_json_value(item) for item in value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if hasattr(value, "value") and not isinstance(value, str | bytes | bytearray):
        return _as_json_value(value.value)
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(
        _as_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def payload_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def load_json(value: str | bytes | None, default: Any = None) -> Any:
    if value is None or value == "":
        return {} if default is None else default
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {} if default is None else default


def _reject_secret_keys(value: Any, *, path: str = "$") -> None:
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key)
            normalized = key.lower().replace("-", "_")
            if normalized in FORBIDDEN_SECRET_FIELD_NAMES:
                raise AgentRuntimeRepositoryError(
                    f"secret-bearing field {key!r} is forbidden at {path}"
                )
            _reject_secret_keys(nested, path=f"{path}.{key}")
    elif isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        for index, nested in enumerate(value):
            _reject_secret_keys(nested, path=f"{path}[{index}]")


def sanitize_public_payload(value: Any) -> Any:
    """Return a JSON-safe public projection with credentials/host paths removed."""

    if isinstance(value, Mapping):
        safe: dict[str, Any] = {}
        for raw_key, nested in value.items():
            key = str(raw_key)
            normalized = key.lower().replace("-", "_")
            if _HIDDEN_REASONING_KEY.search(key):
                continue
            if normalized in FORBIDDEN_SECRET_FIELD_NAMES:
                safe[key] = "[REDACTED]"
            else:
                safe[key] = sanitize_public_payload(nested)
        return safe
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [sanitize_public_payload(item) for item in value]
    if isinstance(value, str):
        value = _AUTHORIZATION_VALUE.sub(r"\1[REDACTED]", value)
        value = _API_KEY_VALUE.sub("[REDACTED]", value)
        return _ABSOLUTE_HOST_PATH.sub("[REDACTED_PATH]", value)
    return _as_json_value(value)


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _decode_payload(row: dict[str, Any], *, field: str = "payload_json") -> dict[str, Any]:
    raw = row.pop(field, None)
    value = load_json(raw, {})
    row["payload"] = value if isinstance(value, dict) else {}
    return row


def _decode_outbox(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    _decode_payload(data)
    expected = payload_digest(
        {
            "event_type": data.get("event_type"),
            "message": data.get("message"),
            "payload": data.get("payload") or {},
        }
    )
    if data.get("payload_digest") != expected:
        raise RuntimeOutboxConflict("public outbox payload digest mismatch")
    return data


class AgentRuntimeRepository:
    """Read facade and UnitOfWork factory for one SQLite database path."""

    def __init__(self, db_path: str = APP_DB_PATH, *, auto_migrate: bool = True):
        self.db_path = str(Path(db_path).expanduser())
        if auto_migrate:
            # This is the existing checksum-aware migration runner, not a
            # second runtime-specific migration mechanism.
            run_schema_migrations(self.db_path)

    def unit_of_work(
        self,
        *,
        on_commit: Callable[[list[dict[str, Any]]], None] | None = None,
        failure_injector: Callable[[str], None] | None = None,
    ):
        from .unit_of_work import AgentRuntimeUnitOfWork

        return AgentRuntimeUnitOfWork(
            self,
            on_commit=on_commit,
            failure_injector=failure_injector,
        )

    def accept_command(self, **kwargs: Any) -> RuntimeWriteResult:
        with self.unit_of_work() as uow:
            result = uow.accept_command(**kwargs)
        return result

    def enqueue_intervention(self, **kwargs: Any) -> RuntimeWriteResult:
        """Atomically admit one bounded Pi steering/follow-up command."""

        with self.unit_of_work() as uow:
            result = uow.enqueue_intervention(**kwargs)
        return result

    def record_queue_transition(self, **kwargs: Any) -> RuntimeWriteResult:
        """Persist one idempotent worker queue acknowledgement."""

        with self.unit_of_work() as uow:
            result = uow.record_queue_transition(**kwargs)
        return result

    def cancel_turn(self, **kwargs: Any) -> RuntimeWriteResult:
        """Atomically persist cancellation and invalidate resumable facts."""

        with self.unit_of_work() as uow:
            result = uow.cancel_turn(**kwargs)
        return result

    def append_model_request(self, **kwargs: Any) -> RuntimeWriteResult:
        """Atomically persist one provider-neutral ``model.sample`` request."""

        with self.unit_of_work() as uow:
            result = uow.append_model_request(**kwargs)
        return result

    def append_model_event(self, **kwargs: Any) -> RuntimeWriteResult:
        """Atomically persist one model response fact and optional terminal status."""

        with self.unit_of_work() as uow:
            result = uow.append_model_event(**kwargs)
        return result

    def append_runtime_event(self, **kwargs: Any) -> RuntimeWriteResult:
        with self.unit_of_work() as uow:
            result = uow.append_runtime_event(**kwargs)
        return result

    def record_pi_session_state(self, **kwargs: Any) -> RuntimeWriteResult:
        """Atomically append a normalized Pi session-state event and snapshot."""

        if not verify_platform_session_state_digest(
            kwargs.get("state"),
            kwargs.get("state_digest"),
        ):
            raise AgentRuntimeRepositoryError("Pi session-state digest mismatch")
        with self.unit_of_work() as uow:
            result = uow.record_pi_session_state(**kwargs)
        return result

    def suspend_tool_approval(self, **kwargs: Any) -> tuple[RuntimeWriteResult, dict[str, Any]]:
        with self.unit_of_work() as uow:
            result = uow.suspend_tool_approval(**kwargs)
        return result

    def resolve_tool_approval(self, **kwargs: Any) -> RuntimeWriteResult:
        with self.unit_of_work() as uow:
            result = uow.resolve_tool_approval(**kwargs)
        return result

    def append_tool_result(self, **kwargs: Any) -> RuntimeWriteResult:
        """Atomically persist a terminal tool result and invocation status."""

        with self.unit_of_work() as uow:
            result = uow.append_tool_result(**kwargs)
        return result

    def save_snapshot(
        self,
        *,
        session_id: str,
        snapshot_id: str,
        sequence: int,
        state: Mapping[str, Any],
        schema_version: str = SNAPSHOT_SCHEMA_VERSION,
    ) -> dict[str, Any]:
        with self.unit_of_work() as uow:
            return uow.save_snapshot(
                session_id=session_id,
                snapshot_id=snapshot_id,
                sequence=sequence,
                state=state,
                schema_version=schema_version,
            )

    def get_operation(self, session_id: str, operation_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_runtime_operations
                WHERE session_id = ? AND operation_id = ?
                """,
                (session_id, operation_id),
            ).fetchone()
        data = _row_to_dict(row)
        return _decode_payload(data) if data is not None else None

    def list_journal(
        self,
        session_id: str,
        *,
        after_sequence: int = -1,
    ) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                """
                SELECT journal_id, frame_id AS event_id, session_id, sequence,
                       frame_id, operation_id, event_type, payload_json,
                       payload_digest, occurred_at
                FROM agent_runtime_journal
                WHERE session_id = ? AND sequence > ?
                ORDER BY sequence ASC
                """,
                (session_id, int(after_sequence)),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = _row_to_dict(row) or {}
            _decode_payload(data)
            result.append(data)
        return result

    def get_journal_event(self, session_id: str, frame_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                """
                SELECT journal_id, frame_id AS event_id, session_id, sequence,
                       frame_id, operation_id, event_type, payload_json,
                       payload_digest, occurred_at
                FROM agent_runtime_journal
                WHERE session_id = ? AND frame_id = ?
                """,
                (session_id, frame_id),
            ).fetchone()
        data = _row_to_dict(row)
        if data is None:
            return None
        _decode_payload(data)
        return data

    def list_model_requests(self, session_id: str) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_runtime_model_requests WHERE session_id = ? ORDER BY sequence ASC",
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            data = _row_to_dict(raw) or {}
            data["messages"] = load_json(data.pop("messages_json", None), [])
            data["tools"] = load_json(data.pop("tools_json", None), [])
            result.append(data)
        return result

    def get_model_request(self, request_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_model_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        if row is None:
            return None
        data = _row_to_dict(row) or {}
        data["messages"] = load_json(data.pop("messages_json", None), [])
        data["tools"] = load_json(data.pop("tools_json", None), [])
        return data

    def list_model_events(self, session_id: str, request_id: str) -> list[dict[str, Any]]:
        """Return committed model response facts for one request in journal order."""

        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                """
                SELECT journal_id, frame_id AS event_id, session_id, sequence,
                       frame_id, operation_id, event_type, payload_json,
                       payload_digest, occurred_at
                FROM agent_runtime_journal
                WHERE session_id = ?
                  AND event_type IN ('model.delta', 'model.completion', 'model.error')
                ORDER BY sequence ASC
                """,
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = _row_to_dict(row) or {}
            _decode_payload(data)
            payload = data.get("payload")
            if not isinstance(payload, dict):
                continue
            nested = next((value for value in payload.values() if isinstance(value, dict)), None)
            if nested is not None and nested.get("request_id") == request_id:
                result.append(data)
        return result

    def list_queue(self, session_id: str) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_runtime_queue WHERE session_id = ? ORDER BY accepted_sequence ASC",
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            data = _row_to_dict(raw) or {}
            _decode_payload(data)
            result.append(data)
        return result

    def list_accepted_interventions_for_runtime(
        self,
        runtime_instance_id: str,
    ) -> list[dict[str, Any]]:
        """Return durable queue entries eligible for reconnect delivery."""

        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                """
                SELECT q.*
                FROM agent_runtime_queue AS q
                JOIN agent_runtime_bindings AS b ON b.session_id = q.session_id
                JOIN agent_sessions AS s ON s.id = q.session_id
                WHERE b.instance_id = ?
                  AND q.state = 'accepted'
                  AND s.status IN ('running', 'waiting_approval')
                ORDER BY q.accepted_sequence ASC
                """,
                (runtime_instance_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            data = _row_to_dict(raw) or {}
            _decode_payload(data)
            result.append(data)
        return result

    def get_queue(self, session_id: str, queue_entry_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_queue WHERE session_id = ? AND queue_entry_id = ?",
                (session_id, queue_entry_id),
            ).fetchone()
        data = _row_to_dict(row)
        return _decode_payload(data) if data is not None else None

    def get_runtime_binding(self, session_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        data = _row_to_dict(row)
        if data is None:
            return None
        data["capabilities"] = load_json(data.pop("capabilities_json", None), {})
        return data

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        from agent_session.repository import AgentSessionRepository

        return AgentSessionRepository(self.db_path).get_session(session_id)

    def get_part(self, part_id: str) -> dict[str, Any] | None:
        """Read the session permission part needed for stale-approval checks."""

        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute("SELECT * FROM agent_parts WHERE id = ?", (part_id,)).fetchone()
        data = _row_to_dict(row)
        if data is None:
            return None
        data["payload"] = load_json(data.get("payload"), {})
        return data

    def get_invocation(self, invocation_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_invocations WHERE invocation_id = ?",
                (invocation_id,),
            ).fetchone()
        data = _row_to_dict(row)
        if data is None:
            return None
        data["arguments"] = load_json(data.pop("arguments_json", None), {})
        _decode_payload(data)
        return data

    def list_invocations(self, session_id: str) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_runtime_invocations WHERE session_id = ? ORDER BY sequence ASC",
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            data = _row_to_dict(raw) or {}
            data["arguments"] = load_json(data.pop("arguments_json", None), {})
            _decode_payload(data)
            result.append(data)
        return result

    def list_approvals(self, session_id: str) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_runtime_approvals WHERE session_id = ? ORDER BY created_at ASC",
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            data = _row_to_dict(raw) or {}
            _decode_payload(data)
            result.append(data)
        return result

    def classify_and_record_recovery(self, **kwargs: Any) -> RuntimeWriteResult:
        with self.unit_of_work() as uow:
            result = uow.classify_and_record_recovery(**kwargs)
        return result

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_approvals WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        data = _row_to_dict(row)
        return _decode_payload(data) if data is not None else None

    def get_workbench_projection(self, session_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_workbench_projection WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        data = _row_to_dict(row)
        if data is None:
            return None
        data["state"] = load_json(data.pop("state_json", None), {})
        return data

    def list_public_outbox(
        self,
        session_id: str | None = None,
        *,
        statuses: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM agent_runtime_public_outbox"
        params: list[Any] = []
        clauses: list[str] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(sorted(statuses))
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY session_id ASC, sequence ASC"
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            result.append(_decode_outbox(raw))
        return result

    def get_public_outbox(self, outbox_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_public_outbox WHERE id = ?",
                (outbox_id,),
            ).fetchone()
        return _decode_outbox(row) if row is not None else None

    def claim_public_outbox(
        self,
        *,
        consumer_id: str,
        session_id: str | None = None,
        limit: int = 100,
        lease_seconds: int = 30,
    ) -> list[dict[str, Any]]:
        consumer_id = str(consumer_id).strip()
        if not consumer_id:
            raise ValueError("consumer_id is required")
        now = datetime.now(UTC)
        now_text = now.strftime(_UTC_FORMAT)
        expires_text = (now + timedelta(seconds=max(1, int(lease_seconds)))).strftime(_UTC_FORMAT)
        query = """
            SELECT id FROM agent_runtime_public_outbox
            WHERE (status = 'pending' OR (status = 'leased' AND lease_expires_at < ?))
        """
        params: list[Any] = [now_text]
        if session_id is not None:
            query += " AND session_id = ?"
            params.append(session_id)
        query += " ORDER BY created_at ASC, sequence ASC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with get_db_pool(self.db_path).get_connection() as conn:
            ids = [row["id"] for row in conn.execute(query, tuple(params)).fetchall()]
            for outbox_id in ids:
                conn.execute(
                    """
                    UPDATE agent_runtime_public_outbox
                    SET status = 'leased', attempts = attempts + 1,
                        lease_owner = ?, lease_expires_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (consumer_id, expires_text, now_text, outbox_id),
                )
            if not ids:
                return []
            placeholders = ", ".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT * FROM agent_runtime_public_outbox WHERE id IN ({placeholders}) ORDER BY sequence ASC",
                tuple(ids),
            ).fetchall()
            return [_decode_outbox(raw) for raw in rows]

    def mark_public_outbox_delivered(self, outbox_id: str, *, consumer_id: str) -> bool:
        now = utc_now()
        with get_db_pool(self.db_path).get_connection() as conn:
            changed = conn.execute(
                """
                UPDATE agent_runtime_public_outbox
                SET status = 'delivered', delivered_at = ?, updated_at = ?,
                    lease_owner = NULL, lease_expires_at = NULL
                WHERE id = ? AND status = 'leased' AND lease_owner = ?
                """,
                (now, now, outbox_id, consumer_id),
            ).rowcount
        return changed == 1

    def mark_public_outbox_failed(
        self,
        outbox_id: str,
        *,
        consumer_id: str,
        error: str,
        max_attempts: int = 5,
    ) -> bool:
        now = utc_now()
        with get_db_pool(self.db_path).get_connection() as conn:
            row = conn.execute(
                "SELECT attempts FROM agent_runtime_public_outbox WHERE id = ? AND status = 'leased' AND lease_owner = ?",
                (outbox_id, consumer_id),
            ).fetchone()
            if row is None:
                return False
            next_status = "dead" if int(row["attempts"]) >= max(1, int(max_attempts)) else "pending"
            conn.execute(
                """
                UPDATE agent_runtime_public_outbox
                SET status = ?, last_error = ?, updated_at = ?,
                    lease_owner = NULL, lease_expires_at = NULL
                WHERE id = ? AND status = 'leased' AND lease_owner = ?
                """,
                (next_status, str(error)[:2000], now, outbox_id, consumer_id),
            )
        return True

    def list_snapshots(self, session_id: str) -> list[dict[str, Any]]:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_runtime_snapshots WHERE session_id = ? ORDER BY sequence DESC",
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            data = _row_to_dict(raw) or {}
            data["state"] = load_json(data.pop("state_json", None), None)
            result.append(data)
        return result

    def recover_session_state(self, session_id: str) -> dict[str, Any]:
        journal = self.list_journal(session_id)
        for snapshot in self.list_snapshots(session_id):
            state = snapshot.get("state")
            if not isinstance(state, dict):
                continue
            if snapshot.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
                continue
            if state.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
                continue
            if state.get("session_id") != session_id:
                continue
            if int(state.get("sequence", -2)) != int(snapshot.get("sequence", -1)):
                continue
            if state_digest(state) != snapshot.get("state_digest"):
                continue
            try:
                tail = [
                    event
                    for event in journal
                    if int(event.get("sequence", -1)) > int(snapshot["sequence"])
                ]
                return replay_events(
                    tail,
                    session_id=session_id,
                    initial_state=state,
                )
            except Exception:
                # A valid-looking snapshot with an invalid tail is not an
                # authority boundary.  Try an older snapshot or full replay.
                continue
        return replay_events(journal, session_id=session_id)

    def bind_runtime(self, **kwargs: Any) -> dict[str, Any]:
        with self.unit_of_work() as uow:
            return uow.bind_runtime(**kwargs)

    def rebind_runtime(self, **kwargs: Any) -> dict[str, Any]:
        with self.unit_of_work() as uow:
            return uow.rebind_runtime(**kwargs)


__all__ = [
    "AgentRuntimeRepository",
    "AgentRuntimeRepositoryError",
    "RuntimeIdentityConflict",
    "RuntimeOutboxConflict",
    "RuntimeSequenceConflict",
    "RuntimeSnapshotConflict",
    "RuntimeWriteResult",
    "canonical_json",
    "load_json",
    "payload_digest",
    "sanitize_public_payload",
    "utc_now",
]
