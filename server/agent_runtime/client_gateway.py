"""Public ``agent.client.v2`` connection and durable-command coordinator."""

from __future__ import annotations

import asyncio
import inspect
import secrets
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from agent_session.models import AgentPromptRequest, AgentSessionCreate

from .client_protocol import (
    CLIENT_SCHEMA_VERSION,
    ClientAckFrame,
    ClientCommandFrame,
    ClientHelloFrame,
    ServerBackpressureFrame,
    ServerEventsFrame,
    ServerReceiptFrame,
    ServerSnapshotFrame,
)
from .contracts import CancelReason
from .repository import (
    AgentRuntimeRepository,
    payload_digest,
    sanitize_public_payload,
    utc_now,
)
from .workbench_projection import (
    WORKBENCH_PROJECTION_SCHEMA_VERSION,
    normalize_workbench_projection,
)


class AgentClientGatewayError(RuntimeError):
    """Stable, non-sensitive gateway error."""


class AgentClientScopeError(AgentClientGatewayError):
    """A frame does not match the consumed ticket scope."""


class AgentClientStaleGeneration(AgentClientGatewayError):
    """A superseded public socket attempted to mutate or acknowledge state."""


class AgentClientResyncRequired(AgentClientGatewayError):
    """Incremental delivery is unsafe and an authoritative snapshot is required."""


class AgentClientSlowConsumer(AgentClientGatewayError):
    """The bounded unacknowledged delivery window is full."""


class AgentClientCommandRejected(AgentClientGatewayError):
    def __init__(self, error_code: str):
        super().__init__(error_code)
        self.error_code = error_code


class ClientCommandDispatcher(Protocol):
    async def dispatch(
        self,
        *,
        kind: str,
        data: Mapping[str, Any],
        command_id: str,
        idempotency_key: str,
        user_id: str,
        workspace_id: str,
        session_id: str | None,
        duplicate: bool,
    ) -> Mapping[str, Any]: ...


@dataclass
class AgentClientConnection:
    user_id: str
    workspace_id: str
    session_id: str | None
    intent: str
    generation: str
    acknowledged_sequence: int = -1
    last_sent_sequence: int = -1
    hello_received: bool = False
    delivery_ready: bool = False

    @property
    def binding_key(self) -> str:
        session = self.session_id or "creation-intent"
        return f"{self.user_id}:{self.workspace_id}:{session}"


def _public_result(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    if isinstance(value, Mapping):
        safe = sanitize_public_payload(value)
        return dict(safe) if isinstance(safe, Mapping) else {}
    return {"status": "accepted"}


def _session_metadata(session: Any) -> dict[str, Any]:
    value = session.model_dump(mode="python") if hasattr(session, "model_dump") else session
    if not isinstance(value, Mapping):
        return {}
    metadata = value.get("metadata")
    return dict(metadata) if isinstance(metadata, Mapping) else {}


def _session_value(session: Any, key: str) -> Any:
    if hasattr(session, key):
        return getattr(session, key)
    return session.get(key) if isinstance(session, Mapping) else None


class DefaultAgentClientDispatcher:
    """Thin adapter over existing Session/Pi/diagnostics domain services."""

    def __init__(self, session_service: Any, diagnostics_repository: Any | None = None):
        self.session_service = session_service
        self.diagnostics_repository = diagnostics_repository

    def _provider(self) -> Any:
        provider = getattr(self.session_service, "pi_runtime_provider", None)
        if provider is None:
            raise AgentClientCommandRejected("pi_runtime_unavailable")
        return provider

    async def _call(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if inspect.iscoroutinefunction(function):
            return await function(*args, **kwargs)
        value = await asyncio.to_thread(function, *args, **kwargs)
        return await value if inspect.isawaitable(value) else value

    async def dispatch(
        self,
        *,
        kind: str,
        data: Mapping[str, Any],
        command_id: str,
        idempotency_key: str,
        user_id: str,
        workspace_id: str,
        session_id: str | None,
        duplicate: bool,
    ) -> Mapping[str, Any]:
        if kind == "session.create":
            create_data = dict(data)
            create_data.update(
                agent_id="build",
                task_mode="build",
                workspace_id=workspace_id,
                metadata={
                    "runtime_provider": "pi",
                    "task_mode": "build",
                    "agent_client_command_id": command_id,
                },
            )
            request = AgentSessionCreate(**create_data)
            return _public_result(
                await self._call(
                    self.session_service.create_session,
                    request,
                    user_id,
                    client_command_id=command_id,
                )
            )
        if session_id is None:
            raise AgentClientCommandRejected("session_not_bound")
        if kind == "session.bind":
            return _public_result(await self._call(self.session_service.get_session, session_id))
        if kind == "prompt":
            request = AgentPromptRequest(
                **dict(data),
                command_id=command_id,
                idempotency_key=idempotency_key,
            )
            return _public_result(await self.session_service.start_prompt_detached(session_id, request))
        if kind == "approval":
            part = await self._call(self.session_service.repository.get_part, str(data["part_id"]))
            if not isinstance(part, Mapping) or str(part.get("session_id") or "") != session_id:
                raise AgentClientCommandRejected("approval_scope_mismatch")
            provider = self._provider()
            return _public_result(
                await self._call(provider.resolve_approval, str(data["part_id"]), approved=bool(data["approved"]))
            )
        if kind == "steering":
            return _public_result(
                await self._call(
                    self._provider().enqueue_steering,
                    session_id,
                    str(data["text"]),
                    idempotency_key=idempotency_key,
                )
            )
        if kind == "follow_up":
            return _public_result(
                await self._call(
                    self._provider().enqueue_followup,
                    session_id,
                    str(data["text"]),
                    idempotency_key=idempotency_key,
                )
            )
        if kind == "cancel":
            reason = CancelReason(str(data.get("reason") or CancelReason.USER.value))
            return _public_result(
                await self._call(self._provider().cancel_turn, session_id, reason=reason)
            )
        if kind in {"branch", "compaction"}:
            provider = self._provider()
            method_names = (
                ("navigate_tree", "branch_session") if kind == "branch" else ("compact_session", "compact")
            )
            method = next((getattr(provider, name, None) for name in method_names if callable(getattr(provider, name, None))), None)
            if method is None:
                # The boundary remains fail-closed if the app-owned Pi provider
                # does not expose the already-hosted native operation.
                raise AgentClientCommandRejected(f"{kind}_service_unavailable")
            if kind == "branch":
                result = await self._call(
                    method,
                    session_id,
                    str(data["target_id"]),
                    summarize=bool(data.get("summarize", False)),
                    custom_instructions=data.get("custom_instructions"),
                    idempotency_key=idempotency_key,
                )
            else:
                result = await self._call(
                    method,
                    session_id,
                    custom_instructions=data.get("custom_instructions"),
                    idempotency_key=idempotency_key,
                )
            return _public_result(result)
        if kind == "diagnostics":
            if self.diagnostics_repository is None:
                raise AgentClientCommandRejected("diagnostics_unavailable")
            for report in data["reports"]:
                if str(report.get("sessionId") or "") != session_id:
                    raise AgentClientCommandRejected("diagnostics_scope_mismatch")
                await self._call(self.diagnostics_repository.upsert, dict(report), user_id)
            return {"accepted": len(data["reports"])}
        raise AgentClientCommandRejected("unknown_command")


class AgentClientGateway:
    """Own public connection generations, receipts, delivery, and resync."""

    def __init__(
        self,
        repository: AgentRuntimeRepository,
        dispatcher: ClientCommandDispatcher,
        *,
        max_unacknowledged: int = 64,
        max_batch_events: int = 64,
        failure_injector: Callable[[str], None] | None = None,
    ) -> None:
        self.repository = repository
        self.dispatcher = dispatcher
        self.max_unacknowledged = max(1, min(int(max_unacknowledged), 1024))
        self.max_batch_events = max(1, min(int(max_batch_events), 128))
        self.failure_injector = failure_injector
        self._active_generations: dict[str, str] = {}
        self._generation_lock = threading.Lock()

    def connection_from_ticket(self, ticket_scope: Mapping[str, Any]) -> AgentClientConnection:
        connection = AgentClientConnection(
            user_id=str(ticket_scope["user_id"]),
            workspace_id=str(ticket_scope["workspace_id"]),
            session_id=str(ticket_scope["session_id"]) if ticket_scope.get("session_id") else None,
            intent=str(ticket_scope["intent"]),
            generation=str(ticket_scope["generation"]),
        )
        self.register(connection)
        return connection

    def register(self, connection: AgentClientConnection) -> None:
        with self._generation_lock:
            self._active_generations[connection.binding_key] = connection.generation

    def unregister(self, connection: AgentClientConnection) -> None:
        with self._generation_lock:
            if self._active_generations.get(connection.binding_key) == connection.generation:
                self._active_generations.pop(connection.binding_key, None)

    def assert_current(self, connection: AgentClientConnection) -> None:
        with self._generation_lock:
            current = self._active_generations.get(connection.binding_key)
        if current != connection.generation:
            raise AgentClientStaleGeneration("stale client socket generation")

    def validate_scope(self, connection: AgentClientConnection, frame: Any) -> None:
        self.assert_current(connection)
        if frame.generation != connection.generation or frame.workspace_id != connection.workspace_id:
            raise AgentClientScopeError("client frame scope mismatch")
        if frame.session_id != connection.session_id:
            raise AgentClientScopeError("client frame session mismatch")

    def accept_hello(self, connection: AgentClientConnection, frame: ClientHelloFrame) -> None:
        self.validate_scope(connection, frame)
        if connection.hello_received:
            raise AgentClientScopeError("client hello was already accepted")
        connection.hello_received = True
        if frame.payload.last_sequence is not None and connection.session_id is not None:
            expected = self.repository.projection_digest_at(
                connection.session_id,
                frame.payload.last_sequence,
            )
            if expected is not None and expected == frame.payload.projection_digest:
                connection.acknowledged_sequence = frame.payload.last_sequence

    def snapshot(self, connection: AgentClientConnection) -> ServerSnapshotFrame:
        self.assert_current(connection)
        projection = None
        if connection.session_id is not None:
            projection = self.repository.get_workbench_projection(connection.session_id)
            if (
                projection is not None
                and projection.get("schema_version") != WORKBENCH_PROJECTION_SCHEMA_VERSION
            ):
                projection = self.repository.upgrade_legacy_workbench_projection(connection.session_id)
        state = (
            dict(projection.get("state") or {})
            if projection
            else normalize_workbench_projection({"status": "idle"}, sequence=-1)
        )
        sequence = int(projection.get("sequence") or 0) if projection else -1
        digest = str(projection.get("state_digest") or payload_digest(state)) if projection else payload_digest(state)
        connection.last_sent_sequence = sequence
        connection.delivery_ready = connection.session_id is not None
        # A full snapshot is the authoritative incremental-delivery baseline.
        # The connection must never replay rows at or before this sequence,
        # including legacy rows that predate per-sequence projection digests.
        connection.acknowledged_sequence = sequence
        connection.last_sent_sequence = sequence
        return ServerSnapshotFrame(
            schema_version=CLIENT_SCHEMA_VERSION,
            type="server.snapshot",
            frame_id=f"client-snapshot-{secrets.token_hex(16)}",
            generation=connection.generation,
            session_id=connection.session_id,
            workspace_id=connection.workspace_id,
            sent_at=utc_now(),
            payload={
                "sequence": sequence,
                "projection_schema_version": WORKBENCH_PROJECTION_SCHEMA_VERSION,
                "state": state,
                "state_digest": digest,
            },
        )

    def event_batch(
        self,
        connection: AgentClientConnection,
        *,
        after_sequence: int,
    ) -> ServerEventsFrame | None:
        self.assert_current(connection)
        if connection.session_id is None:
            return None
        projection = self.repository.get_workbench_projection(connection.session_id)
        if projection is None:
            return None
        rows = self.repository.list_public_outbox(
            connection.session_id,
            after_sequence=after_sequence,
            limit=self.max_batch_events,
        )
        if not rows:
            return None
        expected = after_sequence + 1
        contiguous: list[dict[str, Any]] = []
        for row in rows:
            sequence = int(row["sequence"])
            if sequence != expected:
                raise AgentClientResyncRequired("public event sequence gap")
            contiguous.append(row)
            expected += 1
        if contiguous[-1]["sequence"] - connection.acknowledged_sequence > self.max_unacknowledged:
            raise AgentClientSlowConsumer("public client acknowledgement window is full")
        batch_digest = contiguous[-1].get("projection_digest")
        if not isinstance(batch_digest, str) or not batch_digest:
            raise AgentClientResyncRequired("public event projection digest is unavailable")
        events = [
            {
                "sequence": int(row["sequence"]),
                "event_type": str(row["event_type"]),
                "message": str(row["message"]),
                "payload": dict(row.get("payload") or {}),
                "payload_digest": str(row["payload_digest"]),
                "projection_sequence": int(row["projection_sequence"]),
            }
            for row in contiguous
        ]
        connection.last_sent_sequence = int(contiguous[-1]["sequence"])
        return ServerEventsFrame(
            schema_version=CLIENT_SCHEMA_VERSION,
            type="server.events",
            frame_id=f"client-events-{secrets.token_hex(16)}",
            generation=connection.generation,
            session_id=connection.session_id,
            workspace_id=connection.workspace_id,
            sent_at=utc_now(),
            payload={
                "from_sequence": int(contiguous[0]["sequence"]),
                "to_sequence": int(contiguous[-1]["sequence"]),
                "projection_digest": batch_digest,
                "events": events,
            },
        )

    def acknowledge(self, connection: AgentClientConnection, frame: ClientAckFrame) -> None:
        self.validate_scope(connection, frame)
        if frame.payload.through_sequence < connection.acknowledged_sequence:
            return
        if frame.payload.through_sequence > connection.last_sent_sequence:
            raise AgentClientResyncRequired("client acknowledgement cursor is invalid")
        if connection.session_id is not None:
            expected = self.repository.projection_digest_at(
                connection.session_id,
                frame.payload.through_sequence,
            )
            if expected is None or expected != frame.payload.projection_digest:
                raise AgentClientResyncRequired("client projection digest mismatch")
        connection.acknowledged_sequence = frame.payload.through_sequence

    async def process_command(
        self,
        connection: AgentClientConnection,
        frame: ClientCommandFrame,
    ) -> ServerReceiptFrame:
        self.validate_scope(connection, frame)
        command = frame.payload
        begun = await asyncio.to_thread(
            self.repository.begin_client_command,
            command_id=command.command_id,
            idempotency_key=command.idempotency_key,
            command_kind=command.kind,
            user_id=connection.user_id,
            workspace_id=connection.workspace_id,
            session_id=connection.session_id,
            payload=command.data,
        )
        if begun["state"] in {"completed", "failed"}:
            return self._receipt_frame(connection, begun, duplicate=True)
        try:
            recovered = None
            if command.kind == "session.create" and bool(begun["duplicate"]):
                recovered = await asyncio.to_thread(
                    self.repository.get_session_created_by_client_command,
                    command.command_id,
                    user_id=connection.user_id,
                    workspace_id=connection.workspace_id,
                )
            result = recovered or await self.dispatcher.dispatch(
                kind=command.kind,
                data=command.data,
                command_id=command.command_id,
                idempotency_key=command.idempotency_key,
                user_id=connection.user_id,
                workspace_id=connection.workspace_id,
                session_id=connection.session_id,
                duplicate=bool(begun["duplicate"]),
            )
            result = _public_result(result)
            if command.kind == "session.create":
                session_id = str(result.get("id") or result.get("session_id") or "")
                if not session_id:
                    raise AgentClientCommandRejected("session_create_result_invalid")
                if recovered is None and self.failure_injector is not None:
                    self.failure_injector("after_session_create")
                old_key = connection.binding_key
                connection.session_id = session_id
                with self._generation_lock:
                    if self._active_generations.get(old_key) == connection.generation:
                        self._active_generations.pop(old_key, None)
                    self._active_generations[connection.binding_key] = connection.generation
                await asyncio.to_thread(
                    self.repository.bind_client_command_session,
                    command.command_id,
                    session_id,
                )
            if self.failure_injector is not None:
                self.failure_injector("after_domain_commit")
            completed = await asyncio.to_thread(
                self.repository.complete_client_command,
                command.command_id,
                receipt=result,
            )
            return self._receipt_frame(connection, completed, duplicate=bool(begun["duplicate"]))
        except AgentClientCommandRejected as exc:
            failed = await asyncio.to_thread(
                self.repository.fail_client_command,
                command.command_id,
                error_code=exc.error_code,
            )
            return self._receipt_frame(connection, failed, duplicate=bool(begun["duplicate"]))

    def _receipt_frame(
        self,
        connection: AgentClientConnection,
        row: Mapping[str, Any],
        *,
        duplicate: bool,
    ) -> ServerReceiptFrame:
        state = "completed" if row["state"] == "completed" else "failed"
        return ServerReceiptFrame(
            schema_version=CLIENT_SCHEMA_VERSION,
            type="server.receipt",
            frame_id=f"client-receipt-{secrets.token_hex(16)}",
            generation=connection.generation,
            session_id=connection.session_id,
            workspace_id=connection.workspace_id,
            sent_at=utc_now(),
            payload={
                "command_id": row["command_id"],
                "idempotency_key": row["idempotency_key"],
                "kind": row["command_kind"],
                "state": state,
                "duplicate": duplicate,
                "result": dict(row.get("receipt") or {}),
                "error_code": row.get("error_code"),
            },
        )

    def backpressure(self, connection: AgentClientConnection, *, code: str) -> ServerBackpressureFrame:
        return ServerBackpressureFrame(
            schema_version=CLIENT_SCHEMA_VERSION,
            type="server.backpressure",
            frame_id=f"client-backpressure-{secrets.token_hex(16)}",
            generation=connection.generation,
            session_id=connection.session_id,
            workspace_id=connection.workspace_id,
            sent_at=utc_now(),
            payload={
                "code": code,
                "acknowledged_sequence": max(0, connection.acknowledged_sequence),
                "max_unacknowledged": self.max_unacknowledged,
                "retryable": True,
            },
        )


async def maybe_await(value: Awaitable[Any] | Any) -> Any:
    return await value if inspect.isawaitable(value) else value


__all__ = [
    "AgentClientCommandRejected",
    "AgentClientConnection",
    "AgentClientGateway",
    "AgentClientGatewayError",
    "AgentClientResyncRequired",
    "AgentClientScopeError",
    "AgentClientSlowConsumer",
    "AgentClientStaleGeneration",
    "DefaultAgentClientDispatcher",
]
