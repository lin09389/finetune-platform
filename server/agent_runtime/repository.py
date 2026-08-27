"""SQLite authority for the provider-neutral Pi runtime substrate.

The repository owns reads and transaction construction.  Runtime writes that
span more than one table are implemented by :mod:`agent_runtime.unit_of_work`;
they receive one checked-out connection from the existing SQLite pool and do
not call legacy repository methods that open their own transactions.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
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
from .workbench_projection import (
    CODING_WORKBENCH_EVENT_TYPES,
    MAX_WORKBENCH_TIMELINE_ITEMS,
    MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES,
    WORKBENCH_PROJECTION_SCHEMA_VERSION,
    WorkbenchProjectionError,
    build_workbench_timeline,
    normalize_workbench_projection,
    public_event_payload_digest,
    validate_coding_workbench_event,
    validate_public_event_payload,
    validate_workbench_projection,
)

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_ABSOLUTE_HOST_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"']+|\\\\[^\\\s\"']+\\[^\s\"']+|/(?:Users|home|var|tmp|etc|workspace)/[^\s\"']+)"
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


class AgentClientTicketError(AgentRuntimeRepositoryError):
    """A public client ticket is invalid, expired, replayed, or out of scope."""


class AgentClientCommandConflict(AgentRuntimeRepositoryError):
    """A stable public command identity changed payload or scope."""


@dataclass(frozen=True)
class RuntimeWriteResult:
    """The durable rows produced by one command/event transaction."""

    operation: dict[str, Any]
    journal: dict[str, Any]
    outbox: dict[str, Any] | None = None
    duplicate: bool = False

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


class IssuedClientTicket:
    """Opaque one-time ticket handle whose representation never reveals it."""

    __slots__ = ("_value", "expires_at", "generation", "intent", "session_id", "workspace_id")

    def __init__(
        self,
        *,
        value: str,
        generation: str,
        workspace_id: str,
        session_id: str | None,
        intent: str,
        expires_at: str,
    ) -> None:
        self._value = value
        self.generation = generation
        self.workspace_id = workspace_id
        self.session_id = session_id
        self.intent = intent
        self.expires_at = expires_at

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return (
            "IssuedClientTicket(value=[REDACTED], "
            f"generation={self.generation!r}, intent={self.intent!r})"
        )


def utc_now() -> str:
    return datetime.now(UTC).strftime(_UTC_FORMAT)


def _utc_timestamp(value: datetime | None = None) -> str:
    current = value or datetime.now(UTC)
    if current.tzinfo is None:
        raise AgentClientTicketError("ticket time must be timezone-aware")
    return current.astimezone(UTC).strftime(_UTC_FORMAT)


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
                continue
            else:
                safe[key] = sanitize_public_payload(nested)
        return safe
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [sanitize_public_payload(item) for item in value]
    if isinstance(value, str):
        value = _AUTHORIZATION_VALUE.sub(r"\1[REDACTED]", value)
        value = _API_KEY_VALUE.sub("[REDACTED]", value)
        return _ABSOLUTE_HOST_PATH.sub("[REDACTED_PATH]", value)
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AgentRuntimeRepositoryError("public payload number must be finite")
        return value
    converted = _as_json_value(value)
    if converted is value:
        raise AgentRuntimeRepositoryError("public payload contains an unsupported value type")
    return sanitize_public_payload(converted)


def _sanitize_public_message(message: str) -> str:
    value = sanitize_public_payload(message)
    return str(value).encode("utf-8")[:10_000].decode("utf-8", errors="ignore")


def prepare_public_event(value: Mapping[str, Any]) -> dict[str, Any]:
    """Create the one bounded public event stored in both outbox and snapshot."""

    if not isinstance(value, Mapping):
        raise AgentRuntimeRepositoryError("public event must be an object")
    event_type = str(value.get("event_type") or value.get("type") or "").strip()
    if not event_type or len(event_type.encode("utf-8")) > 200:
        raise AgentRuntimeRepositoryError("public event requires a bounded event_type")
    message = _sanitize_public_message(str(value.get("message") or event_type))
    raw_payload = value.get("payload") or {}
    if event_type in CODING_WORKBENCH_EVENT_TYPES:
        try:
            raw_payload = validate_coding_workbench_event(event_type, raw_payload)
        except WorkbenchProjectionError as exc:
            raise AgentRuntimeRepositoryError("public event payload violates its versioned contract") from exc
    payload = sanitize_public_payload(raw_payload)
    if not isinstance(payload, dict):
        raise AgentRuntimeRepositoryError("public event payload must be an object")
    try:
        payload_bytes = len(canonical_json(payload).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise AgentRuntimeRepositoryError("public event payload is not strict JSON") from exc
    if payload_bytes > MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES:
        payload = {
            "degraded": True,
            "reason": "payload_too_large",
            "sanitized_payload_digest": payload_digest(payload),
        }
    try:
        payload = validate_public_event_payload(payload)
    except WorkbenchProjectionError as exc:
        raise AgentRuntimeRepositoryError("public event payload violates its public contract") from exc
    return {"event_type": event_type, "message": message, "payload": payload}


def _is_pre_payload_v2_projection(value: Any, *, sequence: int) -> bool:
    """Recognize only the exact v2 timeline shape emitted before payload freeze."""

    if not isinstance(value, Mapping) or set(value) != {
        "schema_version", "status", "terminal", "recovery", "timeline",
        "pending_approval", "queues", "session_tree", "compaction", "goal",
        "context", "provenance",
    }:
        return False
    if value.get("schema_version") != WORKBENCH_PROJECTION_SCHEMA_VERSION:
        return False
    timeline = value.get("timeline")
    if not isinstance(timeline, Mapping) or set(timeline) != {
        "availability", "cursor", "before_sequence", "truncated", "items"
    }:
        return False
    if timeline.get("availability") != "available" or timeline.get("cursor") != sequence:
        return False
    before_sequence = timeline.get("before_sequence")
    if before_sequence is not None and (
        not isinstance(before_sequence, int)
        or isinstance(before_sequence, bool)
        or before_sequence < 0
    ):
        return False
    if timeline.get("truncated") != (before_sequence is not None):
        return False
    items = timeline.get("items")
    if not isinstance(items, list) or len(items) > MAX_WORKBENCH_TIMELINE_ITEMS:
        return False
    previous = -1
    for item in items:
        if not isinstance(item, Mapping) or set(item) != {
            "sequence", "event_type", "message", "payload_digest", "projection_sequence"
        }:
            return False
        item_sequence = item.get("sequence")
        if (
            not isinstance(item_sequence, int)
            or isinstance(item_sequence, bool)
            or item_sequence <= previous
            or item_sequence > sequence
            or item.get("projection_sequence") != item_sequence
        ):
            return False
        event_type = item.get("event_type")
        message = item.get("message")
        digest = item.get("payload_digest")
        if (
            not isinstance(event_type, str)
            or not event_type
            or len(event_type.encode("utf-8")) > 200
            or not isinstance(message, str)
            or not message
            or len(message.encode("utf-8")) > 10_000
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            return False
        previous = item_sequence
    if before_sequence is not None and (not items or before_sequence >= int(items[0]["sequence"])):
        return False
    without_items = dict(value)
    without_items["timeline"] = {
        "availability": "available",
        "cursor": sequence,
        "before_sequence": None,
        "truncated": False,
        "items": [],
    }
    try:
        validate_workbench_projection(without_items)
    except WorkbenchProjectionError:
        return False
    return True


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
    prepared = prepare_public_event(
        {
            "event_type": data.get("event_type"),
            "message": data.get("message"),
            "payload": data.get("payload") or {},
        }
    )
    if (
        prepared["event_type"] != data.get("event_type")
        or prepared["message"] != data.get("message")
        or prepared["payload"] != data.get("payload")
    ):
        raise RuntimeOutboxConflict("public outbox is not in canonical safe form")
    expected = public_event_payload_digest(**prepared)
    if data.get("payload_digest") != expected:
        raise RuntimeOutboxConflict("public outbox payload digest mismatch")
    return data


def _decode_client_command(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    receipt = load_json(data.pop("receipt_json", None), {})
    data["receipt"] = receipt if isinstance(receipt, dict) else {}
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

    def issue_client_ticket(
        self,
        *,
        user_id: str,
        workspace_id: str,
        session_id: str | None,
        intent: str,
        ttl_seconds: int = 30,
        now: datetime | None = None,
    ) -> IssuedClientTicket:
        """Persist only a digest for one short-lived public WebSocket ticket."""

        if intent not in {"bind", "create"}:
            raise AgentClientTicketError("client ticket intent is invalid")
        if intent == "bind" and not session_id:
            raise AgentClientTicketError("bind ticket requires a session")
        if intent == "create" and session_id is not None:
            raise AgentClientTicketError("create ticket cannot bind an existing session")
        if not user_id or not workspace_id or not 1 <= int(ttl_seconds) <= 120:
            raise AgentClientTicketError("client ticket scope is invalid")
        current = now or datetime.now(UTC)
        expires = current + timedelta(seconds=int(ttl_seconds))
        raw = secrets.token_urlsafe(32)
        digest = hashlib.sha256(raw.encode("ascii")).hexdigest()
        generation = f"client-generation-{secrets.token_hex(16)}"
        with get_db_pool(self.db_path).get_connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_client_tickets
                    (ticket_digest, generation, user_id, workspace_id, session_id,
                     intent, expires_at, consumed_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    digest,
                    generation,
                    user_id,
                    workspace_id,
                    session_id,
                    intent,
                    _utc_timestamp(expires),
                    _utc_timestamp(current),
                ),
            )
        return IssuedClientTicket(
            value=raw,
            generation=generation,
            workspace_id=workspace_id,
            session_id=session_id,
            intent=intent,
            expires_at=_utc_timestamp(expires),
        )

    def consume_client_ticket(
        self,
        ticket: str,
        *,
        expected_user_id: str | None = None,
        expected_workspace_id: str | None = None,
        expected_session_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically validate and consume one ticket digest exactly once."""

        if not isinstance(ticket, str) or not 32 <= len(ticket) <= 128:
            raise AgentClientTicketError("client ticket is invalid")
        digest = hashlib.sha256(ticket.encode("utf-8")).hexdigest()
        consumed_at = _utc_timestamp(now)
        with get_db_pool(self.db_path).get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_client_tickets WHERE ticket_digest = ?",
                (digest,),
            ).fetchone()
            if row is None:
                raise AgentClientTicketError("client ticket is invalid")
            data = dict(row)
            if data.get("consumed_at") is not None or str(data.get("expires_at")) <= consumed_at:
                raise AgentClientTicketError("client ticket is unavailable")
            if expected_user_id is not None and data.get("user_id") != expected_user_id:
                raise AgentClientTicketError("client ticket scope mismatch")
            if expected_workspace_id is not None and data.get("workspace_id") != expected_workspace_id:
                raise AgentClientTicketError("client ticket scope mismatch")
            if expected_session_id is not None and data.get("session_id") != expected_session_id:
                raise AgentClientTicketError("client ticket scope mismatch")
            updated = conn.execute(
                """
                UPDATE agent_client_tickets
                SET consumed_at = ?
                WHERE ticket_digest = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (consumed_at, digest, consumed_at),
            ).rowcount
            if updated != 1:
                raise AgentClientTicketError("client ticket is unavailable")
        data["consumed_at"] = consumed_at
        data.pop("ticket_digest", None)
        return data

    def begin_client_command(
        self,
        *,
        command_id: str,
        idempotency_key: str,
        command_kind: str,
        user_id: str,
        workspace_id: str,
        session_id: str | None,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Durably begin or recover one scope-bound client command receipt."""

        from .client_protocol import CLIENT_COMMAND_KINDS

        if command_kind not in CLIENT_COMMAND_KINDS:
            raise AgentClientCommandConflict("client command kind is invalid")
        digest = payload_digest(payload)
        now = utc_now()
        identity = (
            command_id,
            idempotency_key,
            command_kind,
            user_id,
            workspace_id,
            session_id,
            digest,
        )
        with get_db_pool(self.db_path).get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_client_commands
                WHERE command_id = ? OR (user_id = ? AND workspace_id = ? AND idempotency_key = ?)
                """,
                (command_id, user_id, workspace_id, idempotency_key),
            ).fetchone()
            if row is not None:
                data = _decode_client_command(row)
                identity_keys = (
                    "command_id",
                    "idempotency_key",
                    "command_kind",
                    "user_id",
                    "workspace_id",
                    "payload_digest",
                )
                persisted = tuple(data.get(key) for key in identity_keys)
                requested = tuple(
                    {
                        "command_id": command_id,
                        "idempotency_key": idempotency_key,
                        "command_kind": command_kind,
                        "user_id": user_id,
                        "workspace_id": workspace_id,
                        "payload_digest": digest,
                    }[key]
                    for key in identity_keys
                )
                session_matches = (
                    command_kind == "session.create" and session_id is None
                ) or data.get("session_id") == session_id
                if persisted != requested or not session_matches:
                    raise AgentClientCommandConflict("client command identity conflict")
                data["duplicate"] = True
                return data
            conn.execute(
                """
                INSERT INTO agent_client_commands
                    (command_id, idempotency_key, command_kind, user_id, workspace_id,
                     session_id, payload_digest, state, receipt_json, receipt_digest,
                     error_code, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'begun', '{}', NULL, NULL, ?, ?)
                """,
                (*identity[:-1], digest, now, now),
            )
            row = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        data = _decode_client_command(row)
        data["duplicate"] = False
        return data

    def bind_client_command_session(self, command_id: str, session_id: str) -> dict[str, Any]:
        """Bind a creation receipt to its single resulting Session."""

        with get_db_pool(self.db_path).get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            if row is None or (row["session_id"] is not None and row["session_id"] != session_id):
                raise AgentClientCommandConflict("client command session conflict")
            conn.execute(
                "UPDATE agent_client_commands SET session_id = ?, updated_at = ? WHERE command_id = ?",
                (session_id, utc_now(), command_id),
            )
            updated = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        return _decode_client_command(updated)

    def complete_client_command(self, command_id: str, *, receipt: Mapping[str, Any]) -> dict[str, Any]:
        """Commit a bounded public receipt before any acknowledgement is sent."""

        safe = sanitize_public_payload(receipt)
        receipt_json = canonical_json(safe)
        if len(receipt_json.encode("utf-8")) > 16_384:
            raise AgentClientCommandConflict("client command receipt exceeds byte limit")
        digest = hashlib.sha256(receipt_json.encode("utf-8")).hexdigest()
        with get_db_pool(self.db_path).get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            if row is None:
                raise AgentClientCommandConflict("client command was not begun")
            if row["state"] == "completed":
                if row["receipt_digest"] != digest:
                    raise AgentClientCommandConflict("client command receipt conflict")
                return _decode_client_command(row)
            if row["state"] != "begun":
                raise AgentClientCommandConflict("client command is terminal")
            conn.execute(
                """
                UPDATE agent_client_commands
                SET state = 'completed', receipt_json = ?, receipt_digest = ?,
                    error_code = NULL, updated_at = ?
                WHERE command_id = ? AND state = 'begun'
                """,
                (receipt_json, digest, utc_now(), command_id),
            )
            updated = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        return _decode_client_command(updated)

    def fail_client_command(self, command_id: str, *, error_code: str) -> dict[str, Any]:
        if not error_code or len(error_code) > 100:
            raise AgentClientCommandConflict("client command error code is invalid")
        receipt = {"error_code": error_code}
        receipt_json = canonical_json(receipt)
        digest = hashlib.sha256(receipt_json.encode("utf-8")).hexdigest()
        with get_db_pool(self.db_path).get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            if row is None:
                raise AgentClientCommandConflict("client command was not begun")
            if row["state"] == "failed":
                if row["error_code"] != error_code:
                    raise AgentClientCommandConflict("client command failure conflict")
                return _decode_client_command(row)
            if row["state"] != "begun":
                raise AgentClientCommandConflict("client command is terminal")
            conn.execute(
                """
                UPDATE agent_client_commands
                SET state = 'failed', receipt_json = ?, receipt_digest = ?,
                    error_code = ?, updated_at = ?
                WHERE command_id = ? AND state = 'begun'
                """,
                (receipt_json, digest, error_code, utc_now(), command_id),
            )
            updated = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        return _decode_client_command(updated)

    def get_client_command(self, command_id: str) -> dict[str, Any] | None:
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_client_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        return _decode_client_command(row) if row is not None else None

    def get_session_created_by_client_command(
        self,
        command_id: str,
        *,
        user_id: str,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        """Find the single Session durably tagged by a client create command."""

        if not command_id:
            return None
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agent_sessions
                WHERE json_extract(metadata, '$.agent_client_command_id') = ?
                  AND json_extract(metadata, '$.user_id') = ?
                  AND json_extract(metadata, '$.workspace.id') = ?
                ORDER BY created_at ASC
                LIMIT 2
                """,
                (command_id, user_id, workspace_id),
            ).fetchall()
        if len(rows) > 1:
            raise AgentClientCommandConflict("client create command produced multiple sessions")
        if not rows:
            return None
        value = dict(rows[0])
        for field in ("metadata", "messages"):
            if field in value:
                value[field] = load_json(value[field], {} if field == "metadata" else [])
        return value

    def projection_digest_at(self, session_id: str, sequence: int) -> str | None:
        """Return a projection digest only when it is proven for one sequence."""

        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            projection = conn.execute(
                """
                SELECT state_digest FROM agent_runtime_workbench_projection
                WHERE session_id = ? AND sequence = ?
                """,
                (session_id, int(sequence)),
            ).fetchone()
            if projection is not None:
                return str(projection["state_digest"])
            outbox = conn.execute(
                """
                SELECT projection_digest FROM agent_runtime_public_outbox
                WHERE session_id = ? AND sequence = ?
                """,
                (session_id, int(sequence)),
            ).fetchone()
        if outbox is None or outbox["projection_digest"] is None:
            return None
        return str(outbox["projection_digest"])

    def accept_command(self, **kwargs: Any) -> RuntimeWriteResult:
        with self.unit_of_work() as uow:
            result = uow.accept_command(**kwargs)
        return result

    def get_memory_snapshot(
        self, session_id: str, turn_id: str
    ) -> dict[str, Any] | None:
        """Private admitted memory; never include this in generic projections."""
        from .memory_context import MemoryContextError, validate_memory_snapshot

        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT snapshot_json, digest FROM agent_runtime_memory_snapshots WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
        if row is None:
            return None
        value = validate_memory_snapshot(load_json(row["snapshot_json"]))
        if (
            value["sessionId"] != session_id
            or value["turnId"] != turn_id
            or value["digest"] != row["digest"]
        ):
            raise MemoryContextError("memory_snapshot_invalid")
        return value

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

    def upgrade_legacy_workbench_projection(self, session_id: str) -> dict[str, Any] | None:
        """Atomically rebuild a stored projection from authoritative public facts.

        v1 state JSON is never trusted.  A valid v2 contributes only its
        already-validated non-approval status/terminal partition; the pending
        approval and timeline always come from Session, permission-part, and
        public-outbox authority.  The immediately preceding v2 timeline shape
        (items without ``payload``) is recognized exactly and nothing broader.
        """

        with get_db_pool(self.db_path).get_connection() as conn:
            projection = conn.execute(
                "SELECT * FROM agent_runtime_workbench_projection WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if projection is None:
                return None
            row = dict(projection)
            schema_version = str(row.get("schema_version") or "")
            state = load_json(row.get("state_json"), {})
            validated_v2: dict[str, Any] | None = None
            if schema_version == WORKBENCH_PROJECTION_SCHEMA_VERSION:
                try:
                    validated_v2 = validate_workbench_projection(state)
                except WorkbenchProjectionError:
                    if not _is_pre_payload_v2_projection(state, sequence=int(row["sequence"])):
                        raise AgentRuntimeRepositoryError("stored Workbench projection is invalid") from None
            elif schema_version != "agent.pi.workbench.projection.v1":
                raise AgentRuntimeRepositoryError("stored Workbench projection version is unsupported")
            session = conn.execute(
                "SELECT status FROM agent_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise AgentRuntimeRepositoryError("legacy Workbench projection session is missing")
            pending_rows = conn.execute(
                """
                SELECT id, payload FROM agent_parts
                WHERE session_id = ? AND type = 'permission' AND status = 'pending'
                ORDER BY created_at ASC, id ASC
                """,
                (session_id,),
            ).fetchall()
            if len(pending_rows) > 1:
                raise RuntimeIdentityConflict("legacy Workbench projection has ambiguous pending approvals")
            if str(session["status"]) == "waiting_approval" and len(pending_rows) != 1:
                raise RuntimeIdentityConflict("legacy waiting approval session lacks one permission part")
            pending_approval = None
            if pending_rows:
                if str(session["status"]) != "waiting_approval":
                    raise RuntimeIdentityConflict("legacy pending approval does not match session status")
                part = pending_rows[0]
                part_payload = load_json(part["payload"], {})
                tool_name = part_payload.get("tool") if isinstance(part_payload, dict) else None
                if not isinstance(tool_name, str) or not tool_name or len(tool_name.encode("utf-8")) > 200:
                    tool_name = "tool"
                summary = part_payload.get("public_summary") if isinstance(part_payload, dict) else None
                summary = sanitize_public_payload(summary or "Approval required")
                if not isinstance(summary, str) or not summary or len(summary.encode("utf-8")) > 10_000:
                    summary = "Approval required"
                pending_approval = {
                    "part_id": str(part["id"]),
                    "allowed_decisions": ["approve", "reject"],
                    "tool": {"name": tool_name, "summary": summary},
                }
            sequence = int(row["sequence"])
            outbox_rows = conn.execute(
                """
                SELECT *
                FROM agent_runtime_public_outbox
                WHERE session_id = ? AND sequence <= ?
                ORDER BY sequence DESC
                LIMIT ?
                """,
                (session_id, sequence, MAX_WORKBENCH_TIMELINE_ITEMS + 1),
            ).fetchall()
            kept = list(reversed(outbox_rows))
            timeline_items: list[dict[str, Any]] = []
            for raw_event in kept:
                event = dict(raw_event)
                raw_payload = load_json(event.get("payload_json"), {})
                prepared = prepare_public_event(
                    {
                        "event_type": event.get("event_type"),
                        "message": event.get("message"),
                        "payload": raw_payload,
                    }
                )
                event_digest = public_event_payload_digest(**prepared)
                if (
                    prepared["event_type"] != event.get("event_type")
                    or prepared["message"] != event.get("message")
                    or prepared["payload"] != raw_payload
                    or event_digest != event.get("payload_digest")
                ):
                    conn.execute(
                        """
                        UPDATE agent_runtime_public_outbox
                        SET event_type = ?, message = ?, payload_json = ?,
                            payload_digest = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            prepared["event_type"],
                            prepared["message"],
                            canonical_json(prepared["payload"]),
                            event_digest,
                            utc_now(),
                            event["id"],
                        ),
                    )
                timeline_items.append(
                    {
                        "sequence": int(event["sequence"]),
                        "event_type": prepared["event_type"],
                        "message": prepared["message"],
                        "payload": prepared["payload"],
                        "payload_digest": event_digest,
                        "projection_sequence": int(event["projection_sequence"]),
                    }
                )
            try:
                timeline = build_workbench_timeline(
                    timeline_items,
                    projection_sequence=sequence,
                )
            except WorkbenchProjectionError as exc:
                raise AgentRuntimeRepositoryError("legacy public timeline cannot be safely rebuilt") from exc
            try:
                if validated_v2 is not None:
                    current_status = str(validated_v2["status"])
                elif schema_version == WORKBENCH_PROJECTION_SCHEMA_VERSION and isinstance(state, dict):
                    current_status = str(state.get("status") or session["status"])
                else:
                    current_status = str(session["status"])
                status = (
                    str(session["status"])
                    if str(session["status"]) == "waiting_approval" or current_status == "waiting_approval"
                    else current_status
                )
                projection_source: dict[str, Any] = {
                    "status": status,
                    "pending_approval": pending_approval,
                }
                if validated_v2 is not None and validated_v2.get("terminal") is not None:
                    projection_source["terminal"] = validated_v2["terminal"]
                upgraded = normalize_workbench_projection(
                    projection_source,
                    sequence=sequence,
                    timeline=timeline,
                )
            except WorkbenchProjectionError as exc:
                raise AgentRuntimeRepositoryError("legacy Workbench projection cannot be safely upgraded") from exc
            digest = state_digest(upgraded)
            if state != upgraded or row.get("state_digest") != digest or schema_version != WORKBENCH_PROJECTION_SCHEMA_VERSION:
                conn.execute(
                    """
                    UPDATE agent_runtime_workbench_projection
                    SET schema_version = ?, state_json = ?, state_digest = ?, updated_at = ?
                    WHERE session_id = ? AND schema_version = ? AND state_digest = ?
                    """,
                    (
                        WORKBENCH_PROJECTION_SCHEMA_VERSION,
                        canonical_json(upgraded),
                        digest,
                        utc_now(),
                        session_id,
                        schema_version,
                        row["state_digest"],
                    ),
                )
            updated = conn.execute(
                "SELECT * FROM agent_runtime_workbench_projection WHERE session_id = ?", (session_id,)
            ).fetchone()
            if updated is None:
                raise RuntimeError("legacy Workbench projection disappeared during upgrade")
        result = dict(updated)
        result["state"] = load_json(result.pop("state_json", None), {})
        return result

    def list_public_outbox(
        self,
        session_id: str | None = None,
        *,
        statuses: set[str] | None = None,
        after_sequence: int | None = None,
        limit: int | None = None,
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
        if after_sequence is not None:
            clauses.append("sequence > ?")
            params.append(int(after_sequence))
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY session_id ASC, sequence ASC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(1, min(int(limit), 512)))
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            result.append(_decode_outbox(raw))
        return result

    def list_public_timeline_before(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Page canonical public-outbox history backwards, returned oldest first."""

        page_limit = max(1, min(int(limit), 100))
        params: list[Any] = [session_id]
        clause = "session_id = ?"
        if before_sequence is not None:
            clause += " AND sequence < ?"
            params.append(max(0, int(before_sequence)))
        params.append(page_limit + 1)
        with get_db_pool(self.db_path).get_readonly_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM agent_runtime_public_outbox WHERE {clause} "
                "ORDER BY sequence DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        decoded = [_decode_outbox(row) for row in rows]
        has_more = len(decoded) > page_limit
        selected = list(reversed(decoded[:page_limit]))
        items = [
            {
                "sequence": int(item["sequence"]),
                "event_type": item["event_type"],
                "message": item["message"],
                "payload": item["payload"],
                "payload_digest": item["payload_digest"],
                "projection_sequence": int(item["sequence"]),
            }
            for item in selected
        ]
        return {
            "items": items,
            "before_sequence": items[0]["sequence"] if items else before_sequence,
            "has_more": has_more,
        }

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
