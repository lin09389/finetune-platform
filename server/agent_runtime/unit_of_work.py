"""Atomic SQLite Unit of Work for accepted Pi runtime commands and events."""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Any, Self

from agent_session.repository import AgentSessionRepository
from agent_session.session_state_machine import AgentSessionStateMachine

from core.db_manager import get_db_pool

from .contracts import (
    MAX_INLINE_TEXT_BYTES,
    PlatformSessionState,
    verify_platform_session_state_digest,
)
from .reducer import (
    SNAPSHOT_SCHEMA_VERSION,
    classify_recovery,
    replay_events,
    state_digest,
)
from .repository import (
    AgentRuntimeRepository,
    AgentRuntimeRepositoryError,
    RuntimeIdentityConflict,
    RuntimeSequenceConflict,
    RuntimeSnapshotConflict,
    RuntimeWriteResult,
    _as_json_value,
    _decode_outbox,
    _decode_payload,
    _reject_secret_keys,
    canonical_json,
    load_json,
    payload_digest,
    prepare_public_event,
    sanitize_public_payload,
    utc_now,
)
from .workbench_projection import (
    MAX_WORKBENCH_TIMELINE_ITEMS,
    WORKBENCH_PROJECTION_SCHEMA_VERSION,
    WorkbenchProjectionError,
    build_workbench_timeline,
    normalize_workbench_projection,
    public_event_payload_digest,
)


class _ConnectionBoundSessionRepository:
    """Expose the session state-machine repository API on one UoW connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return AgentSessionRepository.get_session_with_connection(
            self.connection,
            session_id,
        )

    def update_session(self, session_id: str, **updates: Any) -> dict[str, Any]:
        return AgentSessionRepository.update_session_with_connection(
            self.connection,
            session_id,
            **updates,
        )


_PI_SESSION_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "password",
        "provider_secret",
        "runtime_token",
        "secret",
        "secrets",
        "token",
    }
)
_PI_SESSION_HIDDEN_KEYS = frozenset(
    {"thinking", "scratchpad", "chain_of_thought", "chain-of-thought", "thoughts", "reasoning"}
)


def _sanitize_pi_session_value(value: Any, *, key: str | None = None) -> Any:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, nested in value.items():
            name = str(raw_key)
            normalized = name.lower().replace("-", "_")
            if normalized in _PI_SESSION_SECRET_KEYS:
                continue
            if normalized in _PI_SESSION_HIDDEN_KEYS and not (
                normalized == "reasoning" and isinstance(nested, bool)
            ):
                continue
            result[name] = _sanitize_pi_session_value(nested, key=normalized)
        return result
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_sanitize_pi_session_value(item, key=key) for item in value]
    if isinstance(value, str):
        safe = sanitize_public_payload(value)
        if not isinstance(safe, str):
            return safe
        if len(safe.encode("utf-8")) > MAX_INLINE_TEXT_BYTES:
            raise AgentRuntimeRepositoryError(
                "Pi session-state contains oversized text; ResultRef backing store is unavailable"
            )
        return safe
    return _as_json_value(value)


def _prepare_pi_session_state(value: Mapping[str, Any]) -> dict[str, Any]:
    safe = _sanitize_pi_session_value(_as_json_value(dict(value)))
    if not isinstance(safe, dict):
        raise AgentRuntimeRepositoryError("Pi session-state must be an object")
    try:
        PlatformSessionState.model_validate(safe)
    except ValueError as exc:
        raise AgentRuntimeRepositoryError("Pi session-state is invalid") from exc
    prepared = _as_json_value(safe)
    if not isinstance(prepared, dict):
        raise AgentRuntimeRepositoryError("Pi session-state serialization failed")
    _reject_secret_keys(prepared)
    return prepared


def _verify_pi_session_state_digest(value: Mapping[str, Any], supplied_digest: object) -> None:
    try:
        valid = verify_platform_session_state_digest(value, supplied_digest)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise AgentRuntimeRepositoryError("Pi session-state digest mismatch")


class AgentRuntimeUnitOfWork(AbstractContextManager["AgentRuntimeUnitOfWork"]):
    """Hold one physical pooled connection for one atomic runtime operation.

    ``DatabaseConnectionPool.get_connection`` starts ``BEGIN IMMEDIATE`` and
    commits or rolls back the same connection.  Every write below executes on
    ``self.connection`` directly; no legacy repository public method is called.
    Post-commit callbacks run only after the pool context reports a successful
    commit, so a rollback or commit failure cannot publish an event.
    """

    def __init__(
        self,
        repository: AgentRuntimeRepository,
        *,
        on_commit: Callable[[list[dict[str, Any]]], None] | None = None,
        failure_injector: Callable[[str], None] | None = None,
    ) -> None:
        self.repository = repository
        self.on_commit = on_commit
        self.failure_injector = failure_injector
        self.connection: sqlite3.Connection | None = None
        self.committed = False
        self._connection_context: Any | None = None
        self._entered = False
        self._closed = False
        self._outbox_ids: list[str] = []

    def __enter__(self) -> Self:
        if self._entered:
            raise RuntimeError("AgentRuntimeUnitOfWork cannot be entered twice")
        self._entered = True
        self._connection_context = get_db_pool(self.repository.db_path).get_connection()
        self.connection = self._connection_context.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        if self._closed:
            return None
        if self._connection_context is None:
            raise RuntimeError("AgentRuntimeUnitOfWork was not entered")
        try:
            result = self._connection_context.__exit__(exc_type, exc_value, traceback)
        except BaseException:
            self.committed = False
            raise
        else:
            if exc_type is None:
                self.committed = True
                if self.on_commit is not None and self._outbox_ids:
                    rows = [
                        row
                        for outbox_id in self._outbox_ids
                        if (row := self.repository.get_public_outbox(outbox_id)) is not None
                    ]
                    self.on_commit(rows)
            return result
        finally:
            self._closed = True
            self.connection = None

    def _require_connection(self) -> sqlite3.Connection:
        if self.connection is None or self._closed:
            raise RuntimeError("runtime UnitOfWork is not active")
        return self.connection

    def _fail_after(self, step: str) -> None:
        if self.failure_injector is not None:
            self.failure_injector(step)

    @staticmethod
    def _session_exists(conn: sqlite3.Connection, session_id: str) -> None:
        row = conn.execute(
            "SELECT id FROM agent_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise AgentRuntimeRepositoryError(f"Agent session not found: {session_id}")

    def _session_status(self, session_id: str) -> str:
        row = self._require_connection().execute(
            "SELECT status FROM agent_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise AgentRuntimeRepositoryError("Agent session was not found")
        return str(row["status"])

    @staticmethod
    def _operation_row(
        conn: sqlite3.Connection, session_id: str, operation_id: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM agent_runtime_operations WHERE session_id = ? AND operation_id = ?",
            (session_id, operation_id),
        ).fetchone()
        data = dict(row) if row is not None else None
        if data is not None:
            _decode_payload(data)
            data["result"] = load_json(data.pop("result_json", None), {})
        return data

    @staticmethod
    def _journal_row_by_frame(
        conn: sqlite3.Connection,
        session_id: str,
        frame_id: str,
    ) -> dict[str, Any] | None:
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
        data = dict(row) if row is not None else None
        if data is not None:
            _decode_payload(data)
        return data

    @staticmethod
    def _outbox_for_sequence(
        conn: sqlite3.Connection,
        session_id: str,
        sequence: int,
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM agent_runtime_public_outbox WHERE session_id = ? AND sequence = ?",
            (session_id, sequence),
        ).fetchone()
        return _decode_outbox(row) if row is not None else None

    def _next_sequence(self, conn: sqlite3.Connection, session_id: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(sequence), -1) + 1 AS next_sequence FROM agent_runtime_journal WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row["next_sequence"])

    def _append_journal(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None,
        sequence: int | None,
        identity_payload: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        conn = self._require_connection()
        payload_value = _as_json_value(dict(payload or {}))
        _reject_secret_keys(payload_value)
        if not isinstance(payload_value, dict):
            raise AgentRuntimeRepositoryError("runtime event payload must be an object")
        event_identity = _as_json_value(
            dict(
                identity_payload
                or {
                    "operation_id": operation_id,
                    "event_type": event_type,
                    "payload": payload_value,
                }
            )
        )
        if not isinstance(event_identity, dict):
            raise AgentRuntimeRepositoryError("runtime event identity must be an object")
        _reject_secret_keys(event_identity)
        digest = payload_digest(event_identity)
        existing = self._journal_row_by_frame(conn, session_id, frame_id)
        if existing is not None:
            if sequence is not None and int(sequence) != int(existing["sequence"]):
                raise RuntimeSequenceConflict(
                    f"frame_id {frame_id} is bound to sequence {existing['sequence']}"
                )
            if (
                existing.get("operation_id") != operation_id
                or existing.get("event_type") != event_type
                or existing.get("payload_digest") != digest
                or existing.get("payload") != payload_value
            ):
                raise RuntimeIdentityConflict(
                    f"frame_id {frame_id} is already bound to different journal content"
                )
            return existing, True
        expected = self._next_sequence(conn, session_id)
        actual = expected if sequence is None else int(sequence)
        if actual != expected:
            raise RuntimeSequenceConflict(f"journal sequence must be {expected}, received {actual}")
        occurred_at = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_journal
                (session_id, sequence, frame_id, operation_id, event_type,
                 payload_json, payload_digest, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                actual,
                frame_id,
                operation_id,
                event_type,
                canonical_json(payload_value),
                digest,
                occurred_at,
            ),
        )
        row = self._journal_row_by_frame(conn, session_id, frame_id)
        if row is None:
            raise RuntimeError("journal insert did not produce a row")
        return row, False

    def _write_session_status(self, session_id: str, status: str) -> None:
        conn = self._require_connection()
        self._session_exists(conn, session_id)
        state_machine = AgentSessionStateMachine(_ConnectionBoundSessionRepository(conn))
        normalized = str(status).strip()
        if normalized == "running":
            state_machine.mark_running(session_id)
        elif normalized == "waiting_approval":
            state_machine.mark_waiting_approval(session_id)
        elif normalized == "completed":
            state_machine.mark_completed(session_id)
        elif normalized in {"failed", "needs_manual_review"}:
            state_machine.mark_failed(session_id, status=normalized)
        elif normalized == "interrupted":
            state_machine.mark_interrupted(session_id)
        else:
            raise AgentRuntimeRepositoryError(
                f"unsupported atomic session status transition: {normalized or '<empty>'}"
            )

    def _write_model_request(
        self,
        *,
        session_id: str,
        operation_id: str,
        journal_sequence: int,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        conn = self._require_connection()
        request_value = _as_json_value(dict(request))
        if not isinstance(request_value, dict):
            raise AgentRuntimeRepositoryError("model request must be an object")
        _reject_secret_keys(request_value)
        request_id = str(request_value.get("request_id") or "").strip()
        turn_id = str(request_value.get("turn_id") or "").strip()
        model_ref = str(request_value.get("model_ref") or "").strip()
        if not request_id or not turn_id or not model_ref:
            raise AgentRuntimeRepositoryError(
                "model request requires request_id, turn_id, and model_ref"
            )
        messages = request_value.get("messages")
        tools = request_value.get("tools", [])
        if not isinstance(messages, list) or not isinstance(tools, list):
            raise AgentRuntimeRepositoryError("model request messages/tools must be lists")
        idempotency_key = str(request_value.get("idempotency_key") or request_id)
        digest = payload_digest(request_value)
        existing = conn.execute(
            "SELECT * FROM agent_runtime_model_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if existing is not None:
            if (
                existing["session_id"] != session_id
                or existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(f"model request {request_id} payload conflict")
            row = dict(existing)
            row["messages"] = load_json(row.pop("messages_json", None), [])
            row["tools"] = load_json(row.pop("tools_json", None), [])
            return row
        existing = conn.execute(
            """
            SELECT * FROM agent_runtime_model_requests
            WHERE session_id = ? AND idempotency_key = ?
            """,
            (session_id, idempotency_key),
        ).fetchone()
        if existing is not None:
            if (
                existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(
                    f"model request idempotency key {idempotency_key} payload conflict"
                )
            row = dict(existing)
            row["messages"] = load_json(row.pop("messages_json", None), [])
            row["tools"] = load_json(row.pop("tools_json", None), [])
            return row
        now = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_model_requests
                (request_id, session_id, operation_id, turn_id, model_ref,
                 messages_json, tools_json, idempotency_key, sequence, attempt,
                 payload_digest, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', ?, ?)
            """,
            (
                request_id,
                session_id,
                operation_id,
                turn_id,
                model_ref,
                canonical_json(messages),
                canonical_json(tools),
                idempotency_key,
                int(request_value.get("sequence", journal_sequence)),
                max(1, int(request_value.get("attempt", 1))),
                digest,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_model_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("model request insert did not produce a row")
        result = dict(row)
        result["messages"] = load_json(result.pop("messages_json", None), [])
        result["tools"] = load_json(result.pop("tools_json", None), [])
        return result

    @staticmethod
    def _model_request_row(
        conn: sqlite3.Connection,
        request_id: str,
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM agent_runtime_model_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["messages"] = load_json(result.pop("messages_json", None), [])
        result["tools"] = load_json(result.pop("tools_json", None), [])
        return result

    def _update_model_request_status(
        self,
        *,
        request_id: str,
        session_id: str,
        operation_id: str,
        status: str,
    ) -> dict[str, Any]:
        conn = self._require_connection()
        row = self._model_request_row(conn, request_id)
        if row is None:
            raise AgentRuntimeRepositoryError("model request fact is missing")
        if row["session_id"] != session_id or row["operation_id"] != operation_id:
            raise RuntimeIdentityConflict("model request correlation conflict")
        normalized = str(status).strip()
        if normalized not in {"requested", "completed", "failed", "interrupted"}:
            raise AgentRuntimeRepositoryError("unsupported model request status")
        current = str(row["status"])
        if current != normalized:
            if current != "requested" or normalized not in {"completed", "failed", "interrupted"}:
                raise RuntimeIdentityConflict(
                    f"model request {request_id} status cannot transition from {current} to {normalized}"
                )
            now = utc_now()
            conn.execute(
                "UPDATE agent_runtime_model_requests SET status = ?, updated_at = ? WHERE request_id = ?",
                (normalized, now, request_id),
            )
            row = self._model_request_row(conn, request_id)
            if row is None:
                raise RuntimeError("model request disappeared after status update")
        return row

    def append_model_request(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        request: Mapping[str, Any],
        sequence: int | None = None,
    ) -> RuntimeWriteResult:
        """Persist a model request before any provider/model call is started."""

        conn = self._require_connection()
        self._session_exists(conn, session_id)
        request_value = _as_json_value(dict(request))
        if not isinstance(request_value, dict):
            raise AgentRuntimeRepositoryError("model request must be an object")
        _reject_secret_keys(request_value)
        request_id = str(request_value.get("request_id") or "").strip()
        request_operation_id = str(request_value.get("operation_id") or operation_id).strip()
        request_session_id = str(request_value.get("session_id") or session_id).strip()
        if (
            not request_id
            or not str(frame_id).strip()
            or request_operation_id != operation_id
            or request_session_id != session_id
        ):
            raise AgentRuntimeRepositoryError("model request correlation fields are invalid")
        journal_payload = {"request": request_value}
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type="model.requested",
            payload=journal_payload,
            sequence=sequence,
        )
        self._fail_after("journal")
        if not duplicate:
            model_request = self._write_model_request(
                session_id=session_id,
                operation_id=operation_id,
                journal_sequence=int(journal["sequence"]),
                request=request_value,
            )
            if model_request.get("request_id") != request_id:
                raise RuntimeIdentityConflict("model request idempotency identity conflict")
            self._fail_after("model_request")
        model_request = self._model_request_row(conn, request_id)
        if model_request is None:
            raise RuntimeIdentityConflict("model request journal has no model request fact")
        return RuntimeWriteResult(
            operation={
                "session_id": session_id,
                "operation_id": operation_id,
                "operation_type": "model.sample",
                "status": "accepted",
                "frame_id": frame_id,
            },
            journal=journal,
            duplicate=duplicate,
        )

    def append_model_event(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        request_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        status: str | None = None,
        sequence: int | None = None,
    ) -> RuntimeWriteResult:
        """Persist a model response fact and status transition in one transaction."""

        conn = self._require_connection()
        self._session_exists(conn, session_id)
        if event_type not in {"model.delta", "model.completion", "model.error"}:
            raise AgentRuntimeRepositoryError("unsupported model response event type")
        request = self._model_request_row(conn, request_id)
        if request is None:
            raise AgentRuntimeRepositoryError("model response has no request fact")
        if request["session_id"] != session_id or request["operation_id"] != operation_id:
            raise RuntimeIdentityConflict("model response correlation conflict")
        payload_value = _as_json_value(dict(payload))
        if not isinstance(payload_value, dict):
            raise AgentRuntimeRepositoryError("model response payload must be an object")
        _reject_secret_keys(payload_value)
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type=event_type,
            payload=payload_value,
            sequence=sequence,
            identity_payload={
                "request_id": request_id,
                "operation_id": operation_id,
                "event_type": event_type,
                "payload": payload_value,
                "status": status,
            },
        )
        self._fail_after("journal")
        if duplicate:
            return RuntimeWriteResult(
                operation={
                    "session_id": session_id,
                    "operation_id": operation_id,
                    "operation_type": "model.sample",
                    "status": request["status"],
                    "frame_id": frame_id,
                },
                journal=journal,
                duplicate=True,
            )
        if request["status"] != "requested":
            raise RuntimeIdentityConflict("model response cannot follow a terminal request")
        if status is not None:
            request = self._update_model_request_status(
                request_id=request_id,
                session_id=session_id,
                operation_id=operation_id,
                status=status,
            )
            self._fail_after("model_request_status")
        return RuntimeWriteResult(
            operation={
                "session_id": session_id,
                "operation_id": operation_id,
                "operation_type": "model.sample",
                "status": request["status"],
                "frame_id": frame_id,
            },
            journal=journal,
            duplicate=False,
        )

    def _write_queue(
        self,
        *,
        session_id: str,
        operation_id: str,
        journal_sequence: int,
        queue: Mapping[str, Any],
    ) -> dict[str, Any]:
        conn = self._require_connection()
        value = _as_json_value(dict(queue))
        if not isinstance(value, dict):
            raise AgentRuntimeRepositoryError("queue fact must be an object")
        _reject_secret_keys(value)
        queue_id = str(value.get("queue_entry_id") or "").strip()
        command_id = str(value.get("command_id") or queue_id).strip()
        kind = str(value.get("kind") or "").strip()
        text = str(value.get("text") or "")
        if not queue_id or not command_id or kind not in {"steering", "followup"} or not text:
            raise AgentRuntimeRepositoryError("queue fact has invalid identity or kind")
        idempotency_key = str(value.get("idempotency_key") or command_id)
        digest = payload_digest(value)
        existing = conn.execute(
            "SELECT * FROM agent_runtime_queue WHERE queue_entry_id = ?",
            (queue_id,),
        ).fetchone()
        if existing is not None:
            if (
                existing["session_id"] != session_id
                or existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(f"queue entry {queue_id} payload conflict")
            row = dict(existing)
            _decode_payload(row)
            return row
        existing = conn.execute(
            """
            SELECT * FROM agent_runtime_queue
            WHERE session_id = ? AND idempotency_key = ?
            """,
            (session_id, idempotency_key),
        ).fetchone()
        if existing is not None:
            if (
                existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(
                    f"queue idempotency key {idempotency_key} payload conflict"
                )
            row = dict(existing)
            _decode_payload(row)
            return row
        existing = conn.execute(
            """
            SELECT * FROM agent_runtime_queue
            WHERE session_id = ? AND command_id = ?
            """,
            (session_id, command_id),
        ).fetchone()
        if existing is not None:
            if (
                existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(f"queue command {command_id} payload conflict")
            row = dict(existing)
            _decode_payload(row)
            return row
        now = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_queue
                (queue_entry_id, session_id, operation_id, command_id,
                 idempotency_key, kind, text, state, accepted_sequence,
                 consumed_sequence, payload_json, payload_digest, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'accepted', ?, NULL, ?, ?, ?)
            """,
            (
                queue_id,
                session_id,
                operation_id,
                command_id,
                idempotency_key,
                kind,
                text,
                journal_sequence,
                canonical_json(value),
                digest,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_queue WHERE queue_entry_id = ?",
            (queue_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("queue insert did not produce a row")
        result = dict(row)
        _decode_payload(result)
        return result

    def _write_invocation(
        self,
        *,
        session_id: str,
        operation_id: str,
        journal_sequence: int,
        invocation: Mapping[str, Any],
    ) -> dict[str, Any]:
        conn = self._require_connection()
        value = _as_json_value(dict(invocation))
        if not isinstance(value, dict):
            raise AgentRuntimeRepositoryError("invocation fact must be an object")
        _reject_secret_keys(value)
        invocation_id = str(value.get("invocation_id") or "").strip()
        tool_call_id = str(value.get("tool_call_id") or "").strip()
        turn_id = str(value.get("turn_id") or "").strip()
        tool_name = str(value.get("canonical_tool_name") or "").strip()
        if not invocation_id or not tool_call_id or not turn_id or not tool_name:
            raise AgentRuntimeRepositoryError("invocation fact has incomplete identity")
        arguments = value.get("arguments", {})
        if not isinstance(arguments, dict):
            raise AgentRuntimeRepositoryError("invocation arguments must be an object")
        idempotency_key = str(value.get("idempotency_key") or invocation_id)
        status = str(value.get("status") or "requested")
        allowed_statuses = {
            "requested",
            "pending_approval",
            "running",
            "success",
            "error",
            "cancelled",
            "unknown",
        }
        if status not in allowed_statuses:
            raise AgentRuntimeRepositoryError(f"invalid invocation status: {status}")
        digest = payload_digest(value)
        existing = conn.execute(
            "SELECT * FROM agent_runtime_invocations WHERE invocation_id = ?",
            (invocation_id,),
        ).fetchone()
        if existing is not None:
            if (
                existing["session_id"] != session_id
                or existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(f"invocation {invocation_id} payload conflict")
            row = dict(existing)
            row["arguments"] = load_json(row.pop("arguments_json", None), {})
            _decode_payload(row)
            return row
        existing = conn.execute(
            """
            SELECT * FROM agent_runtime_invocations
            WHERE session_id = ? AND idempotency_key = ?
            """,
            (session_id, idempotency_key),
        ).fetchone()
        if existing is not None:
            if (
                existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(
                    f"invocation idempotency key {idempotency_key} payload conflict"
                )
            row = dict(existing)
            row["arguments"] = load_json(row.pop("arguments_json", None), {})
            _decode_payload(row)
            return row
        now = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_invocations
                (invocation_id, session_id, operation_id, turn_id, tool_call_id,
                 canonical_tool_name, arguments_json, idempotency_key, sequence,
                 attempt, status, recovery_class, retry_attempts,
                 max_retry_attempts, payload_json, payload_digest, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invocation_id,
                session_id,
                operation_id,
                turn_id,
                tool_call_id,
                tool_name,
                canonical_json(arguments),
                idempotency_key,
                int(value.get("sequence", journal_sequence)),
                max(1, int(value.get("attempt", 1))),
                status,
                value.get("recovery_class"),
                max(0, int(value.get("retry_attempts", 0))),
                max(0, int(value.get("max_retry_attempts", 1))),
                canonical_json(value),
                digest,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_invocations WHERE invocation_id = ?",
            (invocation_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("invocation insert did not produce a row")
        result = dict(row)
        result["arguments"] = load_json(result.pop("arguments_json", None), {})
        _decode_payload(result)
        return result

    def _write_invocation_result(
        self,
        *,
        session_id: str,
        operation_id: str,
        invocation_id: str,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Atomically attach one terminal result to an existing invocation fact."""

        conn = self._require_connection()
        row = conn.execute(
            "SELECT * FROM agent_runtime_invocations WHERE invocation_id = ?",
            (invocation_id,),
        ).fetchone()
        if row is None:
            raise AgentRuntimeRepositoryError("tool result has no invocation fact")
        if row["session_id"] != session_id or row["operation_id"] != operation_id:
            raise RuntimeIdentityConflict("tool result correlation conflict")
        result_value = _as_json_value(dict(result))
        if not isinstance(result_value, dict):
            raise AgentRuntimeRepositoryError("tool result must be an object")
        _reject_secret_keys(result_value)
        status = str(result_value.get("status") or "").strip()
        if status not in {"success", "error", "cancelled"}:
            raise AgentRuntimeRepositoryError("invalid tool result status")
        current_status = str(row["status"])
        if current_status in {"success", "error", "cancelled"}:
            current_payload = load_json(row["payload_json"], {})
            existing_result = current_payload.get("result") if isinstance(current_payload, dict) else None
            # Approval rejection commits the deny decision and cancelled state
            # before the canonical tool result is materialized.  A crash in
            # that narrow window must be repairable by attaching the same
            # cancelled result, while every conflicting terminal rewrite
            # remains fail-closed.
            if existing_result is None and current_status == status:
                pass
            elif existing_result != result_value:
                raise RuntimeIdentityConflict("invocation already has a different terminal result")
            else:
                data = dict(row)
                data["arguments"] = load_json(data.pop("arguments_json", None), {})
                _decode_payload(data)
                return data
        elif current_status not in {"requested", "pending_approval", "running", "unknown"}:
            raise RuntimeIdentityConflict(
                f"invocation {invocation_id} cannot transition from {current_status}"
            )
        current_payload = load_json(row["payload_json"], {})
        payload = dict(current_payload) if isinstance(current_payload, dict) else {}
        payload["result"] = result_value
        payload["status"] = status
        conn.execute(
            """
            UPDATE agent_runtime_invocations
            SET status = ?, payload_json = ?, updated_at = ?
            WHERE invocation_id = ?
            """,
            (status, canonical_json(payload), utc_now(), invocation_id),
        )
        updated = conn.execute(
            "SELECT * FROM agent_runtime_invocations WHERE invocation_id = ?",
            (invocation_id,),
        ).fetchone()
        if updated is None:
            raise RuntimeError("invocation disappeared after result update")
        data = dict(updated)
        data["arguments"] = load_json(data.pop("arguments_json", None), {})
        _decode_payload(data)
        return data

    def _write_approval(
        self,
        *,
        session_id: str,
        operation_id: str,
        approval: Mapping[str, Any],
    ) -> dict[str, Any]:
        conn = self._require_connection()
        value = _as_json_value(dict(approval))
        if not isinstance(value, dict):
            raise AgentRuntimeRepositoryError("approval fact must be an object")
        _reject_secret_keys(value)
        approval_id = str(value.get("approval_id") or "").strip()
        invocation_id = str(value.get("invocation_id") or "").strip()
        tool_call_id = str(value.get("tool_call_id") or "").strip()
        decision = str(value.get("decision") or "pending")
        if not approval_id or not invocation_id or not tool_call_id:
            raise AgentRuntimeRepositoryError("approval fact has incomplete identity")
        if decision not in {"pending", "approve", "reject"}:
            raise AgentRuntimeRepositoryError("invalid approval decision")
        invocation = conn.execute(
            "SELECT session_id FROM agent_runtime_invocations WHERE invocation_id = ?",
            (invocation_id,),
        ).fetchone()
        if invocation is None or invocation["session_id"] != session_id:
            raise AgentRuntimeRepositoryError(
                "approval invocation is not durably bound to this session"
            )
        digest = payload_digest(value)
        existing = conn.execute(
            "SELECT * FROM agent_runtime_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if existing is not None:
            if (
                existing["session_id"] != session_id
                or existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(f"approval {approval_id} payload conflict")
            row = dict(existing)
            _decode_payload(row)
            return row
        existing = conn.execute(
            """
            SELECT * FROM agent_runtime_approvals
            WHERE session_id = ? AND invocation_id = ?
            """,
            (session_id, invocation_id),
        ).fetchone()
        if existing is not None:
            if (
                existing["operation_id"] != operation_id
                or existing["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict(
                    f"approval invocation {invocation_id} payload conflict"
                )
            row = dict(existing)
            _decode_payload(row)
            return row
        now = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_approvals
                (approval_id, session_id, operation_id, invocation_id,
                 tool_call_id, decision, payload_json, payload_digest, created_at,
                 resolved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                session_id,
                operation_id,
                invocation_id,
                tool_call_id,
                decision,
                canonical_json(value),
                digest,
                now,
                now if decision != "pending" else None,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("approval insert did not produce a row")
        result = dict(row)
        _decode_payload(result)
        return result

    def _authoritative_projection_source(
        self,
        *,
        session_id: str,
        source: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Rebuild persistent public partitions from session-bound DB facts."""

        conn = self._require_connection()
        if set(source) - {"status", "pending_approval", "terminal"}:
            raise AgentRuntimeRepositoryError("Workbench projection source fields are not supported")
        session_status = self._session_status(session_id)
        supplied_status = source.get("status")
        projection_status = str(supplied_status or session_status)
        if (session_status == "waiting_approval") != (projection_status == "waiting_approval"):
            raise RuntimeIdentityConflict("Workbench approval status drifted from its session")
        pending_rows = conn.execute(
            """
            SELECT id, payload FROM agent_parts
            WHERE session_id = ? AND type = 'permission' AND status = 'pending'
            ORDER BY created_at ASC, id ASC
            """,
            (session_id,),
        ).fetchall()
        if len(pending_rows) > 1:
            raise RuntimeIdentityConflict("Workbench projection has ambiguous pending approvals")
        if session_status == "waiting_approval" and len(pending_rows) != 1:
            raise RuntimeIdentityConflict("waiting approval session lacks one authoritative permission part")
        if session_status != "waiting_approval" and pending_rows:
            raise RuntimeIdentityConflict("pending permission part drifted from its session status")

        pending_approval = None
        if pending_rows:
            part = pending_rows[0]
            part_payload = load_json(part["payload"], {})
            if not isinstance(part_payload, dict):
                raise RuntimeIdentityConflict("pending permission part payload is invalid")
            tool_name = sanitize_public_payload(part_payload.get("tool") or "tool")
            if (
                not isinstance(tool_name, str)
                or not tool_name
                or len(tool_name.encode("utf-8")) > 200
            ):
                tool_name = "tool"
            summary = sanitize_public_payload(
                part_payload.get("public_summary") or "Approval required"
            )
            if (
                not isinstance(summary, str)
                or not summary
                or len(summary.encode("utf-8")) > 10_000
            ):
                summary = "Approval required"
            pending_approval = {
                "part_id": str(part["id"]),
                "allowed_decisions": ["approve", "reject"],
                "tool": {"name": tool_name, "summary": summary},
            }
            supplied_pending = source.get("pending_approval")
            if supplied_pending is not None:
                try:
                    checked_supplied = normalize_workbench_projection(
                        {
                            "status": "waiting_approval",
                            "pending_approval": supplied_pending,
                        }
                    )["pending_approval"]
                except WorkbenchProjectionError as exc:
                    raise RuntimeIdentityConflict("Workbench pending approval input is invalid") from exc
                if checked_supplied != pending_approval:
                    raise RuntimeIdentityConflict("Workbench pending approval identity drifted")

        result: dict[str, Any] = {
            "status": projection_status,
            "pending_approval": pending_approval,
        }
        if "terminal" in source:
            result["terminal"] = source["terminal"]
        return result

    def _write_projection(
        self,
        *,
        session_id: str,
        sequence: int,
        state: Mapping[str, Any],
        public_event: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        conn = self._require_connection()
        try:
            authoritative_source = self._authoritative_projection_source(
                session_id=session_id,
                source=state,
            )
            value = normalize_workbench_projection(
                authoritative_source,
                sequence=sequence,
                timeline=self._timeline_window(
                    session_id=session_id,
                    sequence=sequence,
                    public_event=public_event,
                ),
            )
        except WorkbenchProjectionError as exc:
            raise AgentRuntimeRepositoryError("Workbench projection violates its public contract") from exc
        digest = state_digest(value)
        existing = conn.execute(
            "SELECT * FROM agent_runtime_workbench_projection WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if existing is not None:
            if int(existing["sequence"]) > sequence:
                raise RuntimeSequenceConflict("Workbench projection cannot move backwards")
            if int(existing["sequence"]) == sequence:
                if existing["state_digest"] != digest:
                    raise RuntimeIdentityConflict("Workbench projection sequence payload conflict")
                row = dict(existing)
                row["state"] = load_json(row.pop("state_json", None), {})
                return row
            conn.execute(
                """
                UPDATE agent_runtime_workbench_projection
                SET schema_version = ?, sequence = ?, state_json = ?, state_digest = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    WORKBENCH_PROJECTION_SCHEMA_VERSION,
                    sequence,
                    canonical_json(value),
                    digest,
                    utc_now(),
                    session_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO agent_runtime_workbench_projection
                    (session_id, schema_version, sequence, state_json, state_digest, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, WORKBENCH_PROJECTION_SCHEMA_VERSION, sequence, canonical_json(value), digest, utc_now()),
            )
        row = conn.execute(
            "SELECT * FROM agent_runtime_workbench_projection WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("projection write did not produce a row")
        result = dict(row)
        result["state"] = load_json(result.pop("state_json", None), {})
        return result

    def _timeline_window(
        self,
        *,
        session_id: str,
        sequence: int,
        public_event: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Build a bounded public timeline before the matching outbox row exists."""

        conn = self._require_connection()
        limit = MAX_WORKBENCH_TIMELINE_ITEMS + 1
        comparator = "<" if public_event is not None else "<="
        rows = conn.execute(
            f"""
            SELECT *
            FROM agent_runtime_public_outbox
            WHERE session_id = ? AND sequence {comparator} ?
            ORDER BY sequence DESC
            LIMIT ?
            """,
            (session_id, sequence, limit),
        ).fetchall()
        kept = list(reversed(rows))
        items: list[dict[str, Any]] = []
        for raw_row in kept:
            row = _decode_outbox(raw_row)
            items.append(
                {
                    "sequence": int(row["sequence"]),
                    "event_type": str(row["event_type"]),
                    "message": str(row["message"]),
                    "payload": row["payload"],
                    "payload_digest": str(row["payload_digest"]),
                    "projection_sequence": int(row["projection_sequence"]),
                }
            )
        if public_event is not None:
            prepared = prepare_public_event(public_event)
            items.append(
                {
                    "sequence": sequence,
                    "event_type": prepared["event_type"],
                    "message": prepared["message"],
                    "payload": prepared["payload"],
                    "payload_digest": public_event_payload_digest(**prepared),
                    "projection_sequence": sequence,
                }
            )
        try:
            return build_workbench_timeline(items, projection_sequence=sequence)
        except WorkbenchProjectionError as exc:
            raise AgentRuntimeRepositoryError("public timeline violates its bounded contract") from exc

    def _write_outbox(
        self,
        *,
        session_id: str,
        sequence: int,
        public_event: Mapping[str, Any],
    ) -> dict[str, Any]:
        conn = self._require_connection()
        prepared = prepare_public_event(public_event)
        event_type = str(prepared["event_type"])
        safe_message = str(prepared["message"])
        payload = prepared["payload"]
        event_digest = public_event_payload_digest(**prepared)
        projection = conn.execute(
            """
            SELECT state_digest FROM agent_runtime_workbench_projection
            WHERE session_id = ? AND sequence = ?
            """,
            (session_id, sequence),
        ).fetchone()
        if projection is None:
            raise AgentRuntimeRepositoryError(
                "public outbox requires a same-sequence Workbench projection"
            )
        projection_digest = str(projection["state_digest"])
        existing = conn.execute(
            "SELECT * FROM agent_runtime_public_outbox WHERE session_id = ? AND sequence = ?",
            (session_id, sequence),
        ).fetchone()
        if existing is not None:
            if existing["payload_digest"] != event_digest:
                raise RuntimeIdentityConflict("public outbox sequence payload conflict")
            return _decode_outbox(existing)
        now = utc_now()
        outbox_id = f"arpo_{uuid.uuid4().hex}"
        conn.execute(
            """
            INSERT INTO agent_runtime_public_outbox
                (id, session_id, sequence, event_type, message, payload_json,
                 payload_digest, projection_sequence, projection_digest, status, attempts,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
            """,
            (
                outbox_id,
                session_id,
                sequence,
                event_type,
                safe_message,
                canonical_json(payload),
                event_digest,
                sequence,
                projection_digest,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_public_outbox WHERE id = ?",
            (outbox_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("outbox insert did not produce a row")
        result = _decode_outbox(row)
        self._outbox_ids.append(outbox_id)
        return result

    def _existing_result(
        self,
        *,
        session_id: str,
        operation_id: str,
    ) -> RuntimeWriteResult:
        conn = self._require_connection()
        operation = self._operation_row(conn, session_id, operation_id)
        if operation is None:
            raise RuntimeError("existing runtime operation disappeared")
        journal_row = conn.execute(
            """
            SELECT journal_id, frame_id AS event_id, session_id, sequence,
                   frame_id, operation_id, event_type, payload_json,
                   payload_digest, occurred_at
            FROM agent_runtime_journal
            WHERE session_id = ? AND operation_id = ?
            ORDER BY sequence ASC LIMIT 1
            """,
            (session_id, operation_id),
        ).fetchone()
        if journal_row is None:
            raise RuntimeError("existing runtime operation has no journal fact")
        journal = dict(journal_row)
        _decode_payload(journal)
        outbox = self._outbox_for_sequence(conn, session_id, int(journal["sequence"]))
        return RuntimeWriteResult(
            operation=operation, journal=journal, outbox=outbox, duplicate=True
        )

    @staticmethod
    def _command_identity_payload(
        *,
        operation_type: str,
        payload: Mapping[str, Any],
        session_status: str | None,
        model_request: Mapping[str, Any] | None,
        queue: Mapping[str, Any] | None,
        invocation: Mapping[str, Any] | None,
        approval: Mapping[str, Any] | None,
        workbench_projection: Mapping[str, Any] | None,
        public_event: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "operation_type": operation_type,
            "payload": _as_json_value(dict(payload)),
            "session_status": session_status,
            "model_request": _as_json_value(dict(model_request)) if model_request else None,
            "queue": _as_json_value(dict(queue)) if queue else None,
            "invocation": _as_json_value(dict(invocation)) if invocation else None,
            "approval": _as_json_value(dict(approval)) if approval else None,
            "workbench_projection": _as_json_value(dict(workbench_projection))
            if workbench_projection
            else None,
            "public_event": sanitize_public_payload(public_event) if public_event else None,
        }

    def _find_existing_operation(
        self,
        *,
        session_id: str,
        operation_id: str,
        frame_id: str,
        idempotency_key: str,
        digest: str,
    ) -> dict[str, Any] | None:
        conn = self._require_connection()
        rows = conn.execute(
            """
            SELECT * FROM agent_runtime_operations
            WHERE session_id = ? AND
                  (operation_id = ? OR frame_id = ? OR idempotency_key = ?)
            """,
            (session_id, operation_id, frame_id, idempotency_key),
        ).fetchall()
        if not rows:
            return None
        for row in rows:
            if (
                row["operation_id"] != operation_id
                or row["frame_id"] != frame_id
                or row["idempotency_key"] != idempotency_key
                or row["payload_digest"] != digest
            ):
                raise RuntimeIdentityConflict("runtime operation identity or payload conflict")
        return self._operation_row(conn, session_id, operation_id)

    def enqueue_intervention(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        idempotency_key: str,
        operation_type: str,
        payload: Mapping[str, Any],
        queue: Mapping[str, Any],
        max_pending: int,
    ) -> RuntimeWriteResult:
        """Admit one steering/follow-up command in the same SQLite UoW.

        The duplicate check intentionally happens before the capacity check:
        retrying an already accepted entry must remain idempotent even when
        the queue is currently full.
        """

        conn = self._require_connection()
        self._session_exists(conn, session_id)
        queue_value = _as_json_value(dict(queue))
        if not isinstance(queue_value, dict):
            raise AgentRuntimeRepositoryError("intervention queue fact must be an object")
        queue_id = str(queue_value.get("queue_entry_id") or "").strip()
        command_id = str(queue_value.get("command_id") or "").strip()
        kind = str(queue_value.get("kind") or "").strip()
        text = str(queue_value.get("text") or "")
        key = str(queue_value.get("idempotency_key") or idempotency_key).strip()
        if not queue_id or not command_id or not key or kind not in {"steering", "followup"} or not text:
            raise AgentRuntimeRepositoryError("intervention queue identity is incomplete")
        queue_digest = payload_digest(queue_value)
        existing = conn.execute(
            """
            SELECT * FROM agent_runtime_queue
            WHERE queue_entry_id = ? OR (session_id = ? AND idempotency_key = ?)
               OR (session_id = ? AND command_id = ?)
            ORDER BY accepted_sequence ASC LIMIT 1
            """,
            (queue_id, session_id, key, session_id, command_id),
        ).fetchone()
        if existing is not None:
            if (
                existing["session_id"] != session_id
                or existing["operation_id"] != operation_id
                or existing["queue_entry_id"] != queue_id
                or existing["command_id"] != command_id
                or existing["idempotency_key"] != key
                or existing["kind"] != kind
                or existing["payload_digest"] != queue_digest
            ):
                raise RuntimeIdentityConflict("intervention idempotency identity conflict")
            result = self._existing_result(
                session_id=session_id,
                operation_id=str(existing["operation_id"]),
            )
            return result
        pending = conn.execute(
            "SELECT COUNT(*) AS count FROM agent_runtime_queue WHERE session_id = ? AND state = 'accepted'",
            (session_id,),
        ).fetchone()
        if int(pending["count"] or 0) >= int(max_pending):
            from .intervention import PiInterventionOverloaded

            raise PiInterventionOverloaded("Pi intervention queue is full")
        return self.accept_command(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            operation_type=operation_type,
            payload=payload,
            queue=queue_value,
        )

    def record_queue_transition(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        queue_entry_id: str,
        command_id: str,
        idempotency_key: str,
        kind: str,
        state: str,
        turn_id: str | None = None,
    ) -> RuntimeWriteResult:
        """Persist a worker queue acknowledgement exactly once."""

        if state not in {"accepted", "consumed", "cancelled"}:
            raise AgentRuntimeRepositoryError("invalid intervention queue state")
        conn = self._require_connection()
        self._session_exists(conn, session_id)
        row = conn.execute(
            "SELECT * FROM agent_runtime_queue WHERE queue_entry_id = ?",
            (queue_entry_id,),
        ).fetchone()
        if row is None or row["session_id"] != session_id:
            raise AgentRuntimeRepositoryError("intervention queue entry was not found")
        if (
            row["operation_id"] != operation_id
            or row["command_id"] != command_id
            or row["idempotency_key"] != idempotency_key
            or row["kind"] != kind
        ):
            raise RuntimeIdentityConflict("intervention queue correlation conflict")
        current = str(row["state"])
        if state == "consumed" and current == "cancelled":
            raise RuntimeIdentityConflict("cancelled intervention cannot be consumed")
        if state == "cancelled" and current == "consumed":
            raise RuntimeIdentityConflict("consumed intervention cannot be cancelled")
        if state == "accepted" and current in {"consumed", "cancelled"}:
            # A late worker acceptance is stale but harmless.  Return the
            # already durable terminal transition instead of resurrecting it.
            state = current

        payload_value = {
            "queue_entry_id": queue_entry_id,
            "command_id": command_id,
            "idempotency_key": idempotency_key,
            "kind": kind,
            "state": state,
        }
        if turn_id:
            payload_value["turn_id"] = turn_id
        event_type = f"queue.{state}"
        prior_rows = conn.execute(
            "SELECT * FROM agent_runtime_journal WHERE session_id = ? AND event_type = ? ORDER BY sequence ASC",
            (session_id, event_type),
        ).fetchall()
        for prior in prior_rows:
            prior_payload = load_json(prior["payload_json"], {})
            if isinstance(prior_payload, dict) and prior_payload.get("queue_entry_id") == queue_entry_id:
                if prior_payload != payload_value:
                    raise RuntimeIdentityConflict("intervention queue transition payload conflict")
                journal = self._journal_row_by_frame(conn, session_id, str(prior["frame_id"]))
                if journal is None:
                    raise RuntimeError("queue transition journal disappeared")
                operation = self._operation_row(conn, session_id, operation_id) or {
                    "session_id": session_id,
                    "operation_id": operation_id,
                }
                return RuntimeWriteResult(
                    operation=operation,
                    journal=journal,
                    outbox=self._outbox_for_sequence(conn, session_id, int(journal["sequence"])),
                    duplicate=True,
                )
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type=event_type,
            payload=payload_value,
            sequence=None,
        )
        self._fail_after("queue_transition")
        if not duplicate and state in {"consumed", "cancelled"}:
            consumed_sequence = int(journal["sequence"]) if state == "consumed" else None
            conn.execute(
                """
                UPDATE agent_runtime_queue
                SET state = ?, consumed_sequence = ?, consumed_at = ?
                WHERE queue_entry_id = ?
                """,
                (
                    state,
                    consumed_sequence,
                    utc_now() if state == "consumed" else None,
                    queue_entry_id,
                ),
            )
            self._fail_after("queue_state")
        operation = self._operation_row(conn, session_id, operation_id) or {
            "session_id": session_id,
            "operation_id": operation_id,
        }
        return RuntimeWriteResult(
            operation=operation,
            journal=journal,
            outbox=None,
            duplicate=duplicate,
        )

    def cancel_turn(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        idempotency_key: str,
        target_operation_id: str,
        target_turn_id: str,
        payload: Mapping[str, Any],
        public_event: Mapping[str, Any],
    ) -> RuntimeWriteResult:
        """Atomically make cancellation terminal and invalidate all resumable facts."""

        conn = self._require_connection()
        self._session_exists(conn, session_id)
        command = self.accept_command(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            operation_type="runtime.cancel",
            payload=payload,
        )
        applied = conn.execute(
            """
            SELECT * FROM agent_runtime_journal
            WHERE session_id = ? AND operation_id = ? AND event_type = 'runtime.cancellation.applied'
            ORDER BY sequence DESC LIMIT 1
            """,
            (session_id, operation_id),
        ).fetchone()
        if applied is not None:
            journal = self._journal_row_by_frame(conn, session_id, str(applied["frame_id"]))
            if journal is None:
                raise RuntimeError("cancellation journal disappeared")
            return RuntimeWriteResult(
                operation=command.operation,
                journal=journal,
                outbox=command.outbox,
                duplicate=True,
            )

        queue_ids: list[str] = []
        rows = conn.execute(
            "SELECT * FROM agent_runtime_queue WHERE session_id = ? AND state = 'accepted' ORDER BY accepted_sequence ASC",
            (session_id,),
        ).fetchall()
        for row in rows:
            queue_id = str(row["queue_entry_id"])
            queue_ids.append(queue_id)
            self.record_queue_transition(
                session_id=session_id,
                frame_id=f"{frame_id}:queue:{queue_id}",
                operation_id=str(row["operation_id"]),
                queue_entry_id=queue_id,
                command_id=str(row["command_id"]),
                idempotency_key=str(row["idempotency_key"]),
                kind=str(row["kind"]),
                state="cancelled",
                turn_id=target_turn_id,
            )
            conn.execute(
                "UPDATE agent_runtime_operations SET status = 'cancelled', updated_at = ? WHERE session_id = ? AND operation_id = ? AND status = 'accepted'",
                (utc_now(), session_id, str(row["operation_id"])),
            )

        invocation_ids: list[str] = []
        unknown_invocation_ids: list[str] = []
        invocation_rows = conn.execute(
            "SELECT * FROM agent_runtime_invocations WHERE session_id = ? AND turn_id = ? ORDER BY sequence ASC",
            (session_id, target_turn_id),
        ).fetchall()
        now = utc_now()
        for row in invocation_rows:
            current = str(row["status"])
            if current in {"success", "error", "cancelled", "unknown"}:
                continue
            invocation_id = str(row["invocation_id"])
            invocation_ids.append(invocation_id)
            next_status = "unknown" if current == "running" else "cancelled"
            recovery_class = "needs_manual_review" if next_status == "unknown" else None
            current_payload = load_json(row["payload_json"], {})
            next_payload = dict(current_payload) if isinstance(current_payload, dict) else {}
            cancel_value: Any = payload.get("cancel")
            model_dump = getattr(cancel_value, "model_dump", None)
            if callable(model_dump):
                cancel_value = model_dump(mode="json")
            cancel_value = cancel_value if isinstance(cancel_value, Mapping) else {}
            next_payload.update(
                {
                    "status": next_status,
                    "cancelled": True,
                    "cancellation_reason": str(cancel_value.get("reason") or "user"),
                }
            )
            if recovery_class:
                next_payload["recovery_class"] = recovery_class
                unknown_invocation_ids.append(invocation_id)
            conn.execute(
                """
                UPDATE agent_runtime_invocations
                SET status = ?, recovery_class = ?, payload_json = ?, updated_at = ?
                WHERE invocation_id = ? AND status NOT IN ('success', 'error', 'cancelled', 'unknown')
                """,
                (next_status, recovery_class, canonical_json(next_payload), now, invocation_id),
            )

        approval_ids: list[str] = []
        approval_rows = conn.execute(
            "SELECT * FROM agent_runtime_approvals WHERE session_id = ? AND decision = 'pending'",
            (session_id,),
        ).fetchall()
        for row in approval_rows:
            approval_id = str(row["approval_id"])
            approval_ids.append(approval_id)
            approval_payload = load_json(row["payload_json"], {})
            if not isinstance(approval_payload, dict):
                approval_payload = {}
            approval_payload.update({"decision": "reject", "invalidated": True, "invalidated_at": now})
            conn.execute(
                """
                UPDATE agent_runtime_approvals
                SET decision = 'reject', payload_json = ?, payload_digest = ?, resolved_at = ?
                WHERE approval_id = ? AND decision = 'pending'
                """,
                (canonical_json(approval_payload), payload_digest(approval_payload), now, approval_id),
            )

        part_ids: list[str] = []
        parts = conn.execute(
            "SELECT * FROM agent_parts WHERE session_id = ? AND status = 'pending' AND type = 'permission'",
            (session_id,),
        ).fetchall()
        for part in parts:
            part_payload = load_json(part["payload"], {})
            if not isinstance(part_payload, dict) or part_payload.get("runtime") != "pi":
                continue
            part_id = str(part["id"])
            part_ids.append(part_id)
            part_payload["decisions"] = [{"type": "reject", "reason": "turn_cancelled"}]
            part_payload["invalidated"] = True
            part_payload["invalidated_at"] = now
            conn.execute(
                "UPDATE agent_parts SET status = 'blocked', payload = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                (canonical_json(part_payload), now, part_id),
            )

        conn.execute(
            "UPDATE agent_runtime_operations SET status = 'cancelled', updated_at = ? WHERE session_id = ? AND operation_id = ? AND status = 'accepted'",
            (now, session_id, target_operation_id),
        )
        # A terminal projection may only be derived after its pending approval
        # part has been invalidated.  The invariant in
        # ``_authoritative_projection_source`` deliberately rejects the
        # intermediate combination (interrupted session + pending part), so
        # keep both transitions in this UnitOfWork before projecting or
        # publishing the cancellation.
        self._write_session_status(session_id, "interrupted")
        self._fail_after("session_status")
        sequence = int(command.journal["sequence"])
        self._write_projection(
            session_id=session_id,
            sequence=sequence,
            state={"status": "interrupted"},
            public_event=public_event,
        )
        self._fail_after("projection")
        outbox = self._write_outbox(
            session_id=session_id,
            sequence=sequence,
            public_event=public_event,
        )
        self._fail_after("outbox")
        cancellation_payload = {
            "status": "interrupted",
            "turn_id": target_turn_id,
            "target_operation_id": target_operation_id,
            "queue_entry_ids": queue_ids,
            "invocation_ids": invocation_ids,
            "unknown_invocation_ids": unknown_invocation_ids,
            "approval_ids": approval_ids,
            "permission_part_ids": part_ids,
        }
        applied_frame_id = f"{frame_id}:applied"
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=applied_frame_id,
            operation_id=operation_id,
            event_type="runtime.cancellation.applied",
            payload=cancellation_payload,
            sequence=None,
        )
        self._fail_after("cancellation_applied")
        return RuntimeWriteResult(
            operation=command.operation,
            journal=journal,
            outbox=outbox,
            duplicate=duplicate,
        )

    def accept_command(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        idempotency_key: str,
        operation_type: str,
        payload: Mapping[str, Any],
        sequence: int | None = None,
        session_status: str | None = None,
        model_request: Mapping[str, Any] | None = None,
        queue: Mapping[str, Any] | None = None,
        invocation: Mapping[str, Any] | None = None,
        approval: Mapping[str, Any] | None = None,
        workbench_projection: Mapping[str, Any] | None = None,
        public_event: Mapping[str, Any] | None = None,
        memory_snapshot: Mapping[str, Any] | None = None,
    ) -> RuntimeWriteResult:
        conn = self._require_connection()
        self._session_exists(conn, session_id)
        for name, value in (
            ("session_id", session_id),
            ("frame_id", frame_id),
            ("operation_id", operation_id),
            ("idempotency_key", idempotency_key),
            ("operation_type", operation_type),
        ):
            if not str(value).strip():
                raise AgentRuntimeRepositoryError(f"{name} is required")
        payload_value = _as_json_value(dict(payload))
        if not isinstance(payload_value, dict):
            raise AgentRuntimeRepositoryError("command payload must be an object")
        _reject_secret_keys(payload_value)
        memory_value = None
        if memory_snapshot is not None:
            from .memory_context import (
                memory_scope,
                memory_summary,
                validate_memory_snapshot,
            )

            memory_value = validate_memory_snapshot(_as_json_value(memory_snapshot))
            current_row = conn.execute(
                "SELECT metadata FROM agent_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            current_scope = memory_scope(
                {"id": session_id, "metadata": load_json(current_row["metadata"])}
            )
            if current_scope != (
                memory_value["sessionId"],
                memory_value["ownerId"],
                memory_value["workspaceId"],
            ):
                raise RuntimeIdentityConflict("memory admission scope changed")
            turn = payload_value.get("turn", {})
            markers = [
                item.get("__pi_runtime_adapter_facts__", {})
                for item in turn.get("tools", [])
            ]
            summary = next(
                (item.get("memory") for item in markers if "memory" in item), None
            )
            if (
                operation_type != "runtime.start_turn"
                or memory_value["sessionId"] != session_id
                or memory_value["turnId"] != turn.get("turn_id")
                or summary != memory_summary(memory_value)
            ):
                raise RuntimeIdentityConflict("memory admission correlation conflict")
        identity_payload = self._command_identity_payload(
            operation_type=operation_type,
            payload=payload_value,
            session_status=session_status,
            model_request=model_request,
            queue=queue,
            invocation=invocation,
            approval=approval,
            workbench_projection=workbench_projection,
            public_event=public_event,
        )
        identity_digest = payload_digest(identity_payload)
        existing = self._find_existing_operation(
            session_id=session_id,
            operation_id=operation_id,
            frame_id=frame_id,
            idempotency_key=idempotency_key,
            digest=identity_digest,
        )
        if existing is not None:
            if memory_value is not None:
                stored = conn.execute(
                    "SELECT digest, snapshot_json FROM agent_runtime_memory_snapshots WHERE session_id = ? AND turn_id = ?",
                    (session_id, memory_value["turnId"]),
                ).fetchone()
                if stored is None or stored["digest"] != memory_value["digest"]:
                    raise RuntimeIdentityConflict(
                        "memory admission correlation conflict"
                    )
                if (
                    validate_memory_snapshot(load_json(stored["snapshot_json"]))
                    != memory_value
                ):
                    raise RuntimeIdentityConflict("memory admission content conflict")
            result = self._existing_result(
                session_id=session_id, operation_id=operation_id
            )
            if sequence is not None and int(sequence) != int(
                result.journal["sequence"]
            ):
                raise RuntimeSequenceConflict(
                    f"operation {operation_id} is bound to sequence {result.journal['sequence']}"
                )
            return result

        now = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_operations
                (session_id, operation_id, frame_id, idempotency_key,
                 operation_type, payload_json, payload_digest, status,
                 result_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'accepted', '{}', ?, ?)
            """,
            (
                session_id,
                operation_id,
                frame_id,
                idempotency_key,
                operation_type,
                canonical_json(payload_value),
                identity_digest,
                now,
                now,
            ),
        )
        operation = self._operation_row(conn, session_id, operation_id)
        if operation is None:
            raise RuntimeError("operation insert did not produce a row")
        self._fail_after("operation")

        if memory_value is not None:
            conn.execute(
                "INSERT INTO agent_runtime_memory_snapshots (session_id, turn_id, snapshot_json, digest) VALUES (?, ?, ?, ?)",
                (
                    session_id,
                    memory_value["turnId"],
                    canonical_json(memory_value),
                    memory_value["digest"],
                ),
            )
            self._fail_after("memory_snapshot")

        journal_payload = {
            "operation_type": operation_type,
            "payload": payload_value,
        }
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type="runtime.command.accepted",
            payload=journal_payload,
            sequence=sequence,
        )
        if duplicate:
            raise RuntimeIdentityConflict("new operation unexpectedly reused a journal frame")
        self._fail_after("journal")

        journal_sequence = int(journal["sequence"])
        if model_request is not None:
            self._write_model_request(
                session_id=session_id,
                operation_id=operation_id,
                journal_sequence=journal_sequence,
                request=model_request,
            )
            self._fail_after("model_request")
        if session_status is not None:
            self._write_session_status(session_id, session_status)
            self._fail_after("session_status")
        if queue is not None:
            self._write_queue(
                session_id=session_id,
                operation_id=operation_id,
                journal_sequence=journal_sequence,
                queue=queue,
            )
            self._fail_after("queue")
        if invocation is not None:
            self._write_invocation(
                session_id=session_id,
                operation_id=operation_id,
                journal_sequence=journal_sequence,
                invocation=invocation,
            )
            self._fail_after("invocation")
        if approval is not None:
            self._write_approval(
                session_id=session_id,
                operation_id=operation_id,
                approval=approval,
            )
            self._fail_after("approval")

        projection_state = workbench_projection
        if projection_state is None and (public_event is not None or session_status is not None):
            projection_state = {"status": session_status or self._session_status(session_id)}
        if projection_state is not None:
            self._write_projection(
                session_id=session_id,
                sequence=journal_sequence,
                state=projection_state,
                public_event=public_event,
            )
            self._fail_after("projection")

        outbox = None
        if public_event is not None:
            outbox = self._write_outbox(
                session_id=session_id,
                sequence=journal_sequence,
                public_event=public_event,
            )
            self._fail_after("outbox")
        return RuntimeWriteResult(
            operation=operation, journal=journal, outbox=outbox, duplicate=False
        )

    def append_runtime_event(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        sequence: int | None = None,
        session_status: str | None = None,
        invocation: Mapping[str, Any] | None = None,
        approval: Mapping[str, Any] | None = None,
        queue: Mapping[str, Any] | None = None,
        workbench_projection: Mapping[str, Any] | None = None,
        public_event: Mapping[str, Any] | None = None,
    ) -> RuntimeWriteResult:
        conn = self._require_connection()
        self._session_exists(conn, session_id)
        event_identity = {
            "operation_id": operation_id,
            "event_type": event_type,
            "payload": _as_json_value(dict(payload or {})),
            "session_status": session_status,
            "invocation": _as_json_value(dict(invocation)) if invocation else None,
            "approval": _as_json_value(dict(approval)) if approval else None,
            "queue": _as_json_value(dict(queue)) if queue else None,
            "workbench_projection": _as_json_value(dict(workbench_projection))
            if workbench_projection
            else None,
            "public_event": sanitize_public_payload(public_event) if public_event else None,
        }
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type=event_type,
            payload=payload,
            sequence=sequence,
            identity_payload=event_identity,
        )
        self._fail_after("journal")
        if duplicate:
            operation = self._operation_row(conn, session_id, operation_id) or {
                "session_id": session_id,
                "operation_id": operation_id,
            }
            return RuntimeWriteResult(
                operation=operation,
                journal=journal,
                outbox=self._outbox_for_sequence(
                    conn,
                    session_id,
                    int(journal["sequence"]),
                ),
                duplicate=True,
            )
        journal_sequence = int(journal["sequence"])
        if session_status is not None:
            self._write_session_status(session_id, session_status)
            self._fail_after("session_status")
        if queue is not None:
            self._write_queue(
                session_id=session_id,
                operation_id=operation_id,
                journal_sequence=journal_sequence,
                queue=queue,
            )
            self._fail_after("queue")
        if invocation is not None:
            self._write_invocation(
                session_id=session_id,
                operation_id=operation_id,
                journal_sequence=journal_sequence,
                invocation=invocation,
            )
            self._fail_after("invocation")
        if approval is not None:
            self._write_approval(
                session_id=session_id,
                operation_id=operation_id,
                approval=approval,
            )
            self._fail_after("approval")
        projection_state = workbench_projection
        if projection_state is None and (public_event is not None or session_status is not None):
            projection_state = {"status": session_status or self._session_status(session_id)}
        if projection_state is not None:
            self._write_projection(
                session_id=session_id,
                sequence=journal_sequence,
                state=projection_state,
                public_event=public_event,
            )
            self._fail_after("projection")
        outbox = None
        if public_event is not None:
            outbox = self._write_outbox(
                session_id=session_id,
                sequence=journal_sequence,
                public_event=public_event,
            )
            self._fail_after("outbox")
        operation = self._operation_row(conn, session_id, operation_id) or {
            "session_id": session_id,
            "operation_id": operation_id,
        }
        return RuntimeWriteResult(
            operation=operation, journal=journal, outbox=outbox, duplicate=False
        )

    def record_pi_session_state(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        phase: str,
        native_event: str,
        state: Mapping[str, Any],
        state_digest: str,
    ) -> RuntimeWriteResult:
        """Persist one normalized Pi state and its recovery snapshot atomically.

        The journal event is the sole durable input.  The snapshot is folded
        from the same connection after the event append, so a duplicate frame
        is harmless and a failure in either write rolls back both facts.
        """

        if not phase or not native_event:
            raise AgentRuntimeRepositoryError("Pi session-state identity is incomplete")
        _verify_pi_session_state_digest(state, state_digest)
        prepared = _prepare_pi_session_state(state)
        if prepared.get("session_id") != session_id or prepared.get("operation_id") != operation_id:
            raise RuntimeIdentityConflict("Pi session-state correlation conflict")
        write = self.append_runtime_event(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type="runtime.pi.session_state",
            payload={
                "phase": phase,
                "native_event": native_event,
                "session_state": prepared,
            },
        )
        if write.duplicate:
            return write
        conn = self._require_connection()
        sequence = int(write.journal["sequence"])
        rows = conn.execute(
            """
            SELECT journal_id, frame_id AS event_id, session_id, sequence,
                   frame_id, operation_id, event_type, payload_json,
                   payload_digest, occurred_at
            FROM agent_runtime_journal
            WHERE session_id = ? AND sequence <= ?
            ORDER BY sequence ASC
            """,
            (session_id, sequence),
        ).fetchall()
        prefix: list[dict[str, Any]] = []
        for raw in rows:
            event = dict(raw)
            _decode_payload(event)
            prefix.append(event)
        folded = replay_events(prefix, session_id=session_id)
        snapshot_id = "pi-session-snapshot-" + hashlib.sha256(frame_id.encode("utf-8")).hexdigest()[:32]
        self.save_snapshot(
            session_id=session_id,
            snapshot_id=snapshot_id,
            sequence=sequence,
            state=folded,
        )
        self._fail_after("snapshot")
        return write

    def suspend_tool_approval(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        invocation_id: str,
        approval: Mapping[str, Any],
        title: str,
        content: str,
        public_event: Mapping[str, Any],
    ) -> tuple[RuntimeWriteResult, dict[str, Any]]:
        """Atomically suspend one durable invocation and create its UI part."""

        conn = self._require_connection()
        self._session_exists(conn, session_id)
        invocation = conn.execute(
            "SELECT * FROM agent_runtime_invocations WHERE invocation_id = ?",
            (invocation_id,),
        ).fetchone()
        if invocation is None or invocation["session_id"] != session_id:
            raise AgentRuntimeRepositoryError("approval suspension requires an owned invocation")
        if invocation["operation_id"] != operation_id:
            raise RuntimeIdentityConflict("approval suspension operation mismatch")
        existing_approval = conn.execute(
            "SELECT * FROM agent_runtime_approvals WHERE invocation_id = ?",
            (invocation_id,),
        ).fetchone()
        if existing_approval is not None:
            part_id = str(load_json(existing_approval["payload_json"], {}).get("part_id") or "")
            part = conn.execute("SELECT * FROM agent_parts WHERE id = ?", (part_id,)).fetchone()
            journal = conn.execute(
                "SELECT * FROM agent_runtime_journal WHERE frame_id = ?",
                (frame_id,),
            ).fetchone()
            if part is None or journal is None:
                raise RuntimeIdentityConflict("approval suspension is incomplete")
            part_value = dict(part)
            part_value["payload"] = load_json(part_value.pop("payload", None), {})
            journal_value = dict(journal)
            _decode_payload(journal_value)
            return (
                RuntimeWriteResult(
                    operation={"session_id": session_id, "operation_id": operation_id},
                    journal=journal_value,
                    outbox=self._outbox_for_sequence(conn, session_id, int(journal["sequence"])),
                    duplicate=True,
                ),
                part_value,
            )

        part_id = f"agp_{uuid.uuid4().hex}"
        approval_value = dict(_as_json_value(dict(approval)))
        approval_value["part_id"] = part_id
        raw_public_pending_approval = {
            "part_id": part_id,
            "allowed_decisions": ["approve", "reject"],
            "tool": {
                "name": str(approval_value.get("canonical_tool_name") or "tool"),
                "summary": str(public_event.get("message") or "Approval required"),
            },
        }
        public_event_value = prepare_public_event(
            {
                "event_type": "permission_asked",
                "message": str(public_event.get("message") or "Approval required"),
                "payload": {"pending_approval": raw_public_pending_approval},
            }
        )
        public_pending_approval = public_event_value["payload"].get("pending_approval")
        if not isinstance(public_pending_approval, dict):
            raise AgentRuntimeRepositoryError("public pending approval exceeded its event budget")
        event_payload = {
            "approval": approval_value,
            "invocation_id": invocation_id,
            "part_id": part_id,
        }
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type="invocation.pending_approval",
            payload=event_payload,
            sequence=None,
            identity_payload={
                "event_type": "invocation.pending_approval",
                "payload": event_payload,
                "public_event": sanitize_public_payload(public_event_value),
            },
        )
        if duplicate:
            raise RuntimeIdentityConflict("approval suspension duplicate has no approval fact")
        self._fail_after("journal")
        now = utc_now()
        current_payload = load_json(invocation["payload_json"], {})
        next_payload = dict(current_payload) if isinstance(current_payload, dict) else {}
        next_payload["status"] = "pending_approval"
        conn.execute(
            """
            UPDATE agent_runtime_invocations
            SET status = 'pending_approval', recovery_class = 'resume_pending_approval',
                payload_json = ?, updated_at = ?
            WHERE invocation_id = ? AND status = 'requested'
            """,
            (canonical_json(next_payload), now, invocation_id),
        )
        self._fail_after("invocation")
        self._write_approval(
            session_id=session_id,
            operation_id=operation_id,
            approval=approval_value,
        )
        self._fail_after("approval")
        part_payload = {
            "runtime": "pi",
            "official_hitl": True,
            "approval_id": approval_value["approval_id"],
            "invocation_id": invocation_id,
            "tool_call_id": approval_value["tool_call_id"],
            "tool": public_pending_approval["tool"]["name"],
            "public_summary": public_pending_approval["tool"]["summary"],
            "args": {},
            "allowed_decisions": ["approve", "reject"],
            "decisions": [],
        }
        conn.execute(
            """
            INSERT INTO agent_parts
                (id, session_id, type, status, title, content, payload, created_at, updated_at)
            VALUES (?, ?, 'permission', 'pending', ?, ?, ?, ?, ?)
            """,
            (part_id, session_id, title, content, canonical_json(part_payload), now, now),
        )
        self._fail_after("permission_part")
        self._write_session_status(session_id, "waiting_approval")
        self._fail_after("session_status")
        sequence = int(journal["sequence"])
        self._write_projection(
            session_id=session_id,
            sequence=sequence,
            state={"status": "waiting_approval", "pending_approval": public_pending_approval},
            public_event=public_event_value,
        )
        self._fail_after("projection")
        outbox = self._write_outbox(session_id=session_id, sequence=sequence, public_event=public_event_value)
        self._fail_after("outbox")
        part = conn.execute("SELECT * FROM agent_parts WHERE id = ?", (part_id,)).fetchone()
        if part is None:
            raise RuntimeError("approval part was not created")
        part_value = dict(part)
        part_value["payload"] = load_json(part_value.pop("payload", None), {})
        return (
            RuntimeWriteResult(
                operation={"session_id": session_id, "operation_id": operation_id},
                journal=journal,
                outbox=outbox,
                duplicate=False,
            ),
            part_value,
        )

    def resolve_tool_approval(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        approval_id: str,
        part_id: str,
        decision: str,
        resolution: Mapping[str, Any],
        public_event: Mapping[str, Any],
    ) -> RuntimeWriteResult:
        """Atomically resolve a Pi approval and make its invocation dispatchable."""

        if decision not in {"approve", "reject"}:
            raise AgentRuntimeRepositoryError("invalid approval resolution")
        conn = self._require_connection()
        approval = conn.execute(
            "SELECT * FROM agent_runtime_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if approval is None or approval["session_id"] != session_id:
            raise AgentRuntimeRepositoryError("approval was not found for this session")
        current = str(approval["decision"])
        if current == "pending":
            session_row = conn.execute(
                "SELECT status FROM agent_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            invocation_row = conn.execute(
                "SELECT status FROM agent_runtime_invocations WHERE invocation_id = ?",
                (approval["invocation_id"],),
            ).fetchone()
            if session_row is None or str(session_row["status"]) in {
                "completed",
                "failed",
                "needs_manual_review",
                "interrupted",
            }:
                raise RuntimeIdentityConflict("permission part is stale")
            if invocation_row is None or str(invocation_row["status"]) != "pending_approval":
                raise RuntimeIdentityConflict("permission part is stale")
        if current != "pending":
            if current != decision:
                raise RuntimeIdentityConflict("approval already has a different decision")
            result = self._existing_result(session_id=session_id, operation_id=operation_id)
            return RuntimeWriteResult(
                operation=result.operation,
                journal=result.journal,
                outbox=result.outbox,
                duplicate=True,
            )
        stored = load_json(approval["payload_json"], {})
        if str(stored.get("part_id") or "") != part_id:
            raise RuntimeIdentityConflict("approval part correlation mismatch")
        part = conn.execute("SELECT * FROM agent_parts WHERE id = ?", (part_id,)).fetchone()
        if part is None or part["session_id"] != session_id or part["status"] != "pending":
            raise RuntimeIdentityConflict("permission part is stale")
        resolution_value = dict(_as_json_value(dict(resolution)))
        now = utc_now()
        approval_payload = dict(stored) if isinstance(stored, dict) else {}
        approval_payload["decision"] = decision
        approval_payload["resolution"] = resolution_value
        conn.execute(
            """
            UPDATE agent_runtime_approvals
            SET decision = ?, payload_json = ?, payload_digest = ?, resolved_at = ?
            WHERE approval_id = ? AND decision = 'pending'
            """,
            (decision, canonical_json(approval_payload), payload_digest(approval_payload), now, approval_id),
        )
        self._fail_after("approval_resolution")
        invocation_status = "running" if decision == "approve" else "cancelled"
        conn.execute(
            """
            UPDATE agent_runtime_invocations
            SET status = ?, recovery_class = NULL, updated_at = ?
            WHERE invocation_id = ? AND status = 'pending_approval'
            """,
            (invocation_status, now, approval["invocation_id"]),
        )
        self._fail_after("invocation_resolution")
        part_payload = load_json(part["payload"], {})
        if not isinstance(part_payload, dict):
            part_payload = {}
        part_payload["decisions"] = [{"type": decision}]
        part_payload["decided_at"] = now
        conn.execute(
            """
            UPDATE agent_parts SET status = ?, payload = ?, updated_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            ("approved" if decision == "approve" else "blocked", canonical_json(part_payload), now, part_id),
        )
        self._fail_after("permission_part_resolution")
        command = self.accept_command(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            idempotency_key=str(resolution_value.get("idempotency_key") or frame_id),
            operation_type="runtime.resolve_approval",
            payload={"resolution": resolution_value},
            session_status="running",
            public_event=public_event,
        )
        return RuntimeWriteResult(
            operation=command.operation,
            journal=command.journal,
            outbox=command.outbox,
            duplicate=False,
        )

    def append_tool_result(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        result: Mapping[str, Any],
        sequence: int | None = None,
        public_event: Mapping[str, Any] | None = None,
    ) -> RuntimeWriteResult:
        """Commit ``invocation.result`` before a tool result can leave Python."""

        conn = self._require_connection()
        self._session_exists(conn, session_id)
        result_value = _as_json_value(dict(result))
        if not isinstance(result_value, dict):
            raise AgentRuntimeRepositoryError("tool result must be an object")
        _reject_secret_keys(result_value)
        invocation_id = str(result_value.get("invocation_id") or "").strip()
        if not invocation_id:
            raise AgentRuntimeRepositoryError("tool result requires invocation_id")
        journal, duplicate = self._append_journal(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type="invocation.result",
            payload={"result": result_value},
            sequence=sequence,
            identity_payload={
                "invocation_id": invocation_id,
                "operation_id": operation_id,
                "event_type": "invocation.result",
                "payload": {"result": result_value},
                "public_event": sanitize_public_payload(public_event) if public_event else None,
            },
        )
        self._fail_after("journal")
        if not duplicate:
            self._write_invocation_result(
                session_id=session_id,
                operation_id=operation_id,
                invocation_id=invocation_id,
                result=result_value,
            )
            self._fail_after("invocation_result")
        projection = None
        if public_event is not None:
            projection = {"status": self._session_status(session_id)}
            self._write_projection(
                session_id=session_id,
                sequence=int(journal["sequence"]),
                state=projection,
                public_event=public_event,
            )
            self._fail_after("projection")
        outbox = None
        if public_event is not None:
            outbox = self._write_outbox(
                session_id=session_id,
                sequence=int(journal["sequence"]),
                public_event=public_event,
            )
            self._fail_after("outbox")
        return RuntimeWriteResult(
            operation={
                "session_id": session_id,
                "operation_id": operation_id,
                "operation_type": "tool.invoke",
                "status": str(result_value.get("status") or "error"),
                "frame_id": frame_id,
            },
            journal=journal,
            outbox=outbox,
            duplicate=duplicate,
        )

    def record_mutation_intent(
        self,
        *,
        mutation_id: str,
        session_id: str,
        operation_id: str,
        invocation_id: str,
        workspace_id: str,
        relative_path: str,
        mutation_kind: str,
        before_existed: bool,
        before_sha256: str | None,
        backup_ref: str | None,
    ) -> dict[str, Any]:
        """Persist the write-ahead mutation fact before any tool dispatch."""

        conn = self._require_connection()
        self._session_exists(conn, session_id)
        if mutation_kind not in {"write", "edit", "delete"}:
            raise AgentRuntimeRepositoryError("invalid mutation kind")
        values = {
            "mutation_id": str(mutation_id),
            "session_id": str(session_id),
            "operation_id": str(operation_id),
            "invocation_id": str(invocation_id),
            "workspace_id": str(workspace_id),
            "relative_path": str(relative_path),
            "mutation_kind": mutation_kind,
            "before_existed": bool(before_existed),
            "before_sha256": before_sha256,
            "backup_ref": backup_ref,
        }
        if any(not values[key] for key in ("mutation_id", "operation_id", "invocation_id", "workspace_id", "relative_path")):
            raise AgentRuntimeRepositoryError("mutation intent identity is incomplete")
        existing = conn.execute(
            """
            SELECT * FROM agent_runtime_mutations
            WHERE mutation_id = ? OR (session_id = ? AND invocation_id = ? AND relative_path = ?)
            """,
            (mutation_id, session_id, invocation_id, relative_path),
        ).fetchone()
        if existing is not None:
            row = dict(existing)
            comparable = {
                key: bool(row[key]) if key == "before_existed" else row[key]
                for key in values
            }
            if comparable != values:
                raise RuntimeIdentityConflict("mutation intent identity conflict")
            return row
        now = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_mutations
                (mutation_id, session_id, operation_id, invocation_id, workspace_id,
                 relative_path, mutation_kind, status, before_existed,
                 before_sha256, backup_ref, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'intent', ?, ?, ?, ?, ?)
            """,
            (
                mutation_id,
                session_id,
                operation_id,
                invocation_id,
                workspace_id,
                relative_path,
                mutation_kind,
                int(before_existed),
                before_sha256,
                backup_ref,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_mutations WHERE mutation_id = ?",
            (mutation_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("mutation intent insert did not produce a row")
        return dict(row)

    def transition_mutation(
        self,
        *,
        mutation_id: str,
        session_id: str,
        status: str,
        after_existed: bool,
        after_sha256: str | None,
        reason_code: str | None,
    ) -> dict[str, Any]:
        """Apply one fail-closed mutation state transition."""

        conn = self._require_connection()
        row = conn.execute(
            "SELECT * FROM agent_runtime_mutations WHERE mutation_id = ? AND session_id = ?",
            (mutation_id, session_id),
        ).fetchone()
        if row is None:
            raise AgentRuntimeRepositoryError("mutation record was not found")
        current = str(row["status"])
        allowed = {
            "intent": {"applied", "no_change", "manual_review", "failed"},
            "applied": {"manual_review", "restored"},
            "manual_review": {"manual_review", "restored"},
            "no_change": set(),
            "failed": set(),
            "restored": set(),
        }
        if status == current:
            same = (
                bool(row["after_existed"]) == bool(after_existed)
                and row["after_sha256"] == after_sha256
                and row["reason_code"] == reason_code
            )
            if same:
                return dict(row)
            raise RuntimeIdentityConflict("mutation terminal fact conflict")
        if status not in allowed.get(current, set()):
            raise RuntimeIdentityConflict(f"invalid mutation transition {current} -> {status}")
        if after_existed and (not isinstance(after_sha256, str) or len(after_sha256) != 64):
            raise AgentRuntimeRepositoryError("existing mutation post-image requires a digest")
        if not after_existed and after_sha256 is not None:
            raise AgentRuntimeRepositoryError("absent mutation post-image cannot have a digest")
        now = utc_now()
        applied_at = now if status in {"applied", "no_change", "manual_review"} and row["applied_at"] is None else row["applied_at"]
        restored_at = now if status == "restored" else row["restored_at"]
        conn.execute(
            """
            UPDATE agent_runtime_mutations
            SET status = ?, after_existed = ?, after_sha256 = ?, reason_code = ?,
                updated_at = ?, applied_at = ?, restored_at = ?
            WHERE mutation_id = ? AND session_id = ?
            """,
            (
                status,
                int(after_existed),
                after_sha256,
                reason_code,
                now,
                applied_at,
                restored_at,
                mutation_id,
                session_id,
            ),
        )
        updated = conn.execute(
            "SELECT * FROM agent_runtime_mutations WHERE mutation_id = ?",
            (mutation_id,),
        ).fetchone()
        if updated is None:
            raise RuntimeError("mutation transition lost its row")
        return dict(updated)

    def bind_runtime(
        self,
        *,
        session_id: str,
        binding_id: str,
        runtime_version: str,
        instance_id: str,
        process_binding_id: str,
        capabilities: Mapping[str, Any] | None = None,
        bound_at: str | None = None,
    ) -> dict[str, Any]:
        conn = self._require_connection()
        self._session_exists(conn, session_id)
        value = {
            "binding_id": binding_id,
            "session_id": session_id,
            "runtime_name": "pi",
            "runtime_version": runtime_version,
            "instance_id": instance_id,
            "process_binding_id": process_binding_id,
            "protocol_version": "agent.pi.runtime.v1",
            "task_mode": "build",
            "capabilities": _as_json_value(dict(capabilities or {})),
            "bound_at": bound_at or utc_now(),
        }
        _reject_secret_keys(value)
        existing = conn.execute(
            "SELECT * FROM agent_runtime_bindings WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        digest = payload_digest(value)
        if existing is not None:
            existing_value = dict(existing)
            existing_value["capabilities"] = load_json(
                existing_value.pop("capabilities_json", None), {}
            )
            # Omitted time is not a new identity: same-worker subsequent
            # turns retain the original binding timestamp. Explicit times
            # and all worker/session fields still require an exact match.
            if bound_at is None:
                value["bound_at"] = existing_value["bound_at"]
                digest = payload_digest(value)
            if payload_digest(existing_value) != digest:
                raise RuntimeIdentityConflict(
                    "runtime binding is already bound to different identity"
                )
            return existing_value
        existing = conn.execute(
            "SELECT * FROM agent_runtime_bindings WHERE binding_id = ? OR process_binding_id = ?",
            (binding_id, process_binding_id),
        ).fetchone()
        if existing is not None:
            raise RuntimeIdentityConflict("runtime binding identity is already in use")
        conn.execute(
            """
            INSERT INTO agent_runtime_bindings
                (binding_id, session_id, runtime_name, runtime_version, instance_id,
                 process_binding_id, protocol_version, task_mode, capabilities_json, bound_at)
            VALUES (?, ?, 'pi', ?, ?, ?, 'agent.pi.runtime.v1', 'build', ?, ?)
            """,
            (
                binding_id,
                session_id,
                runtime_version,
                instance_id,
                process_binding_id,
                canonical_json(value["capabilities"]),
                value["bound_at"],
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_bindings WHERE binding_id = ?",
            (binding_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("runtime binding insert did not produce a row")
        result = dict(row)
        result["capabilities"] = load_json(result.pop("capabilities_json", None), {})
        return result

    def rebind_runtime(
        self,
        *,
        session_id: str,
        binding_id: str,
        runtime_version: str,
        instance_id: str,
        process_binding_id: str,
        capabilities: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Rotate only the supervised process identity for an existing Pi binding."""

        conn = self._require_connection()
        existing = conn.execute(
            "SELECT * FROM agent_runtime_bindings WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if existing is None or existing["binding_id"] != binding_id:
            raise AgentRuntimeRepositoryError("runtime binding cannot be rebound")
        conflict = conn.execute(
            """
            SELECT session_id FROM agent_runtime_bindings
            WHERE process_binding_id = ? AND session_id != ?
            """,
            (process_binding_id, session_id),
        ).fetchone()
        if conflict is not None:
            raise RuntimeIdentityConflict("runtime process binding is already in use")
        now = utc_now()
        conn.execute(
            """
            UPDATE agent_runtime_bindings
            SET runtime_version = ?, instance_id = ?, process_binding_id = ?,
                capabilities_json = ?, bound_at = ?
            WHERE session_id = ? AND binding_id = ?
            """,
            (
                runtime_version,
                instance_id,
                process_binding_id,
                canonical_json(dict(capabilities or {})),
                now,
                session_id,
                binding_id,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_bindings WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("runtime binding disappeared during rebind")
        result = dict(row)
        result["capabilities"] = load_json(result.pop("capabilities_json", None), {})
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
        conn = self._require_connection()
        self._session_exists(conn, session_id)
        sequence = int(sequence)
        if sequence < 0:
            raise RuntimeSnapshotConflict("snapshot sequence must be non-negative")
        value = _as_json_value(dict(state))
        if not isinstance(value, dict):
            raise RuntimeSnapshotConflict("snapshot state must be an object")
        _reject_secret_keys(value)
        if (
            schema_version != SNAPSHOT_SCHEMA_VERSION
            or value.get("schema_version") != SNAPSHOT_SCHEMA_VERSION
        ):
            raise RuntimeSnapshotConflict("snapshot schema version is unsupported")
        if value.get("session_id") != session_id or int(value.get("sequence", -2)) != sequence:
            raise RuntimeSnapshotConflict("snapshot session or sequence does not match state")
        rows = conn.execute(
            """
            SELECT journal_id, frame_id AS event_id, session_id, sequence,
                   frame_id, operation_id, event_type, payload_json,
                   payload_digest, occurred_at
            FROM agent_runtime_journal
            WHERE session_id = ? AND sequence <= ?
            ORDER BY sequence ASC
            """,
            (session_id, sequence),
        ).fetchall()
        journal_prefix: list[dict[str, Any]] = []
        for raw in rows:
            event = dict(raw)
            _decode_payload(event)
            journal_prefix.append(event)
        if len(journal_prefix) != sequence + 1:
            raise RuntimeSnapshotConflict(
                "snapshot sequence is not backed by a complete journal prefix"
            )
        authoritative_state = replay_events(journal_prefix, session_id=session_id)
        if state_digest(authoritative_state) != state_digest(value):
            raise RuntimeSnapshotConflict(
                "snapshot state does not match the authoritative journal prefix"
            )
        digest = state_digest(value)
        existing = conn.execute(
            "SELECT * FROM agent_runtime_snapshots WHERE snapshot_id = ? OR (session_id = ? AND sequence = ?)",
            (snapshot_id, session_id, sequence),
        ).fetchall()
        if existing:
            for row in existing:
                if row["state_digest"] != digest or row["snapshot_id"] != snapshot_id:
                    raise RuntimeSnapshotConflict("snapshot identity or sequence is already bound")
            row = dict(existing[0])
            row["state"] = load_json(row.pop("state_json", None), {})
            return row
        now = utc_now()
        conn.execute(
            """
            INSERT INTO agent_runtime_snapshots
                (snapshot_id, session_id, schema_version, sequence, state_json, state_digest, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (snapshot_id, session_id, schema_version, sequence, canonical_json(value), digest, now),
        )
        row = conn.execute(
            "SELECT * FROM agent_runtime_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("snapshot insert did not produce a row")
        result = dict(row)
        result["state"] = load_json(result.pop("state_json", None), {})
        return result

    def record_recovery_classification(
        self,
        *,
        session_id: str,
        frame_id: str,
        operation_id: str,
        classification_facts: Mapping[str, Any],
        sequence: int | None = None,
        public_event: Mapping[str, Any] | None = None,
    ) -> RuntimeWriteResult:
        facts = _as_json_value(dict(classification_facts))
        if not isinstance(facts, dict):
            raise AgentRuntimeRepositoryError("recovery facts must be an object")
        if not facts.get("classification"):
            raise AgentRuntimeRepositoryError("recovery facts require classification")
        return self.append_runtime_event(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            event_type="recovery.classified",
            payload=facts,
            sequence=sequence,
            public_event=public_event,
        )

    def classify_and_record_recovery(self, **kwargs: Any) -> RuntimeWriteResult:
        facts_kwargs = {
            key: kwargs.pop(key)
            for key in list(kwargs)
            if key
            in {
                "provider_stream_interrupted",
                "assistant_message_stored",
                "invocation_id",
                "invocation_kind",
                "invocation_outcome",
                "pending_approval",
                "steering_id",
                "steering_state",
            }
        }
        return self.record_recovery_classification(
            classification_facts=classify_recovery(**facts_kwargs),
            **kwargs,
        )


def _sanitize_public_message(message: str) -> str:
    value = sanitize_public_payload(message)
    return str(value).encode("utf-8")[:10_000].decode("utf-8", errors="ignore")


__all__ = ["AgentRuntimeUnitOfWork"]
