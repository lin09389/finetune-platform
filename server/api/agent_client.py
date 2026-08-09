"""Authenticated REST ticket issuer and public ``agent.client.v2`` router."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections import defaultdict, deque
from contextlib import suppress
from typing import Annotated, Any, Literal

from agent_runtime.client_gateway import (
    AgentClientGateway,
    AgentClientResyncRequired,
    AgentClientScopeError,
    AgentClientSlowConsumer,
    AgentClientStaleGeneration,
    DefaultAgentClientDispatcher,
)
from agent_runtime.client_protocol import (
    CLIENT_SCHEMA_VERSION,
    ClientAckFrame,
    ClientCommandFrame,
    ClientHeartbeatFrame,
    ClientHelloFrame,
    ClientProtocolError,
    ClientResyncFrame,
    decode_client_frame,
    encode_client_frame,
)
from agent_runtime.repository import AgentClientTicketError, AgentRuntimeRepository
from agent_session.diagnostics import AgentFrontendDiagnosticsRepository
from agent_session.service import AgentSessionService
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from core.db_manager import run_sync
from security.jwt_auth import Role, TokenPayload

from .agent_sessions import get_agent_session_service, get_agent_session_user
from .workspace import _require_accessible_workspace

router = APIRouter(prefix="/agent-client", tags=["Agent Client"])

_TICKET_PREFIX = "ticket."
_WS_PATH = "/agent-client/ws"
_SEND_TIMEOUT_SECONDS = 5.0


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentClientTicketRequest(_StrictModel):
    intent: Literal["bind", "create"]
    workspace_id: Annotated[str, Field(min_length=1, max_length=200)]
    session_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None


class _SlidingWindowLimiter:
    def __init__(self, *, limit: int, window_seconds: float):
        self.limit = limit
        self.window_seconds = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def admit(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            attempts = self._attempts[key]
            while attempts and now - attempts[0] >= self.window_seconds:
                attempts.popleft()
            if len(attempts) >= self.limit:
                return False
            attempts.append(now)
            return True


_ticket_issue_limiter = _SlidingWindowLimiter(limit=10, window_seconds=60.0)
_connection_limiter = _SlidingWindowLimiter(limit=20, window_seconds=60.0)
_gateway: AgentClientGateway | None = None
_gateway_lock = threading.Lock()


def get_agent_client_gateway(
    service: AgentSessionService = Depends(get_agent_session_service),
) -> AgentClientGateway:
    global _gateway
    with _gateway_lock:
        if _gateway is None or _gateway.repository.db_path != service.repository.db_path:
            repository = AgentRuntimeRepository(service.repository.db_path)
            diagnostics = AgentFrontendDiagnosticsRepository(service.repository.db_path)
            _gateway = AgentClientGateway(
                repository,
                DefaultAgentClientDispatcher(service, diagnostics),
            )
        return _gateway


def _session_scope(session: Any) -> tuple[str | None, str | None, str, str]:
    value = session.model_dump(mode="python") if hasattr(session, "model_dump") else session
    value = value if isinstance(value, dict) else {}
    metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
    workspace = metadata.get("workspace") if isinstance(metadata.get("workspace"), dict) else {}
    owner = str(metadata.get("user_id") or "") or None
    workspace_id = str(value.get("workspace_id") or workspace.get("id") or "") or None
    agent_id = str(value.get("agent_id") or "")
    runtime = str(metadata.get("runtime_provider") or metadata.get("runtime") or "")
    task_mode = str(value.get("task_mode") or metadata.get("task_mode") or "build")
    return owner, workspace_id, agent_id, f"{runtime}:{task_mode}"


def _authorize_bound_session(
    service: AgentSessionService,
    *,
    session_id: str,
    workspace_id: str,
    user: TokenPayload,
) -> None:
    try:
        session = service.get_session(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Agent Session not found") from exc
    owner, bound_workspace, agent_id, runtime_mode = _session_scope(session)
    privileged = user.role in {Role.ADMIN, Role.SUPER_ADMIN}
    if not privileged and owner != user.user_id:
        raise HTTPException(status_code=403, detail="Agent Session access denied")
    if bound_workspace != workspace_id:
        raise HTTPException(status_code=403, detail="Agent Session Workspace mismatch")
    if agent_id != "build" or runtime_mode != "pi:build":
        raise HTTPException(status_code=409, detail="agent.client.v2 requires a Pi Build Session")


@router.post("/tickets")
async def issue_agent_client_ticket(
    request: AgentClientTicketRequest,
    service: AgentSessionService = Depends(get_agent_session_service),
    gateway: AgentClientGateway = Depends(get_agent_client_gateway),
    current_user: TokenPayload = Depends(get_agent_session_user),
) -> JSONResponse:
    if not _ticket_issue_limiter.admit(current_user.user_id):
        raise HTTPException(status_code=429, detail="Agent client ticket rate limit exceeded")
    if request.intent == "bind":
        if request.session_id is None:
            raise HTTPException(status_code=422, detail="Bind ticket requires session_id")
        _authorize_bound_session(
            service,
            session_id=request.session_id,
            workspace_id=request.workspace_id,
            user=current_user,
        )
    else:
        if request.session_id is not None:
            raise HTTPException(status_code=422, detail="Create ticket cannot include session_id")
        _require_accessible_workspace(request.workspace_id, current_user)
    issued = await run_sync(
        gateway.repository.issue_client_ticket,
        user_id=current_user.user_id,
        workspace_id=request.workspace_id,
        session_id=request.session_id,
        intent=request.intent,
    )
    # The opaque value exists only in this authenticated response and the
    # subsequent Sec-WebSocket-Protocol header. It is never logged or stored.
    return JSONResponse(
        {
            "schema_version": CLIENT_SCHEMA_VERSION,
            "protocol": CLIENT_SCHEMA_VERSION,
            "ticket": issued.reveal(),
            "generation": issued.generation,
            "expires_at": issued.expires_at,
            "websocket_path": _WS_PATH,
        },
        headers={"Cache-Control": "no-store"},
    )


def _ticket_from_subprotocol(websocket: WebSocket) -> str | None:
    offered = [item.strip() for item in websocket.headers.get("sec-websocket-protocol", "").split(",") if item.strip()]
    tickets = [item.removeprefix(_TICKET_PREFIX) for item in offered if item.startswith(_TICKET_PREFIX)]
    if offered.count(CLIENT_SCHEMA_VERSION) != 1 or len(tickets) != 1:
        return None
    ticket = tickets[0]
    return ticket if ticket and all(ch.isalnum() or ch in "-_" for ch in ticket) else None


async def _send(websocket: WebSocket, frame: Any, lock: asyncio.Lock | None = None) -> None:
    async def send() -> None:
        await asyncio.wait_for(
            websocket.send_bytes(encode_client_frame(frame)),
            timeout=_SEND_TIMEOUT_SECONDS,
        )

    if lock is None:
        await send()
    else:
        async with lock:
            await send()


async def _receive_frame(websocket: WebSocket) -> Any:
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    raw = message.get("bytes")
    if raw is None:
        text = message.get("text")
        raw = text.encode("utf-8") if isinstance(text, str) else b""
    return decode_client_frame(raw)


@router.websocket("/ws")
async def agent_client_websocket(
    websocket: WebSocket,
    gateway: AgentClientGateway = Depends(get_agent_client_gateway),
) -> None:
    ticket = _ticket_from_subprotocol(websocket)
    if ticket is None:
        await websocket.close(code=4401, reason="agent client authentication required")
        return
    attempt_key = hashlib.sha256(ticket.encode("ascii")).hexdigest()
    if not _connection_limiter.admit(attempt_key):
        await websocket.close(code=4429, reason="agent client connection rate limited")
        return
    try:
        ticket_scope = await run_sync(gateway.repository.consume_client_ticket, ticket)
    except AgentClientTicketError:
        await websocket.close(code=4401, reason="agent client authentication failed")
        return
    connection = gateway.connection_from_ticket(ticket_scope)
    send_lock = asyncio.Lock()
    pump_task: asyncio.Task[None] | None = None
    await websocket.accept(subprotocol=CLIENT_SCHEMA_VERSION)

    async def pump_events() -> None:
        while True:
            await asyncio.sleep(0.1)
            gateway.assert_current(connection)
            if not connection.delivery_ready:
                continue
            try:
                batch = gateway.event_batch(
                    connection,
                    after_sequence=connection.last_sent_sequence,
                )
                if batch is not None:
                    await _send(websocket, batch, send_lock)
            except AgentClientResyncRequired:
                await _send(websocket, gateway.snapshot(connection), send_lock)
            except AgentClientSlowConsumer:
                await _send(
                    websocket,
                    gateway.backpressure(connection, code="slow_consumer"),
                    send_lock,
                )
                await websocket.close(code=4413, reason="agent client resync required")
                return

    try:
        hello = await _receive_frame(websocket)
        if not isinstance(hello, ClientHelloFrame):
            raise AgentClientScopeError("client hello is required")
        gateway.accept_hello(connection, hello)
        await _send(websocket, gateway.snapshot(connection), send_lock)
        pump_task = asyncio.create_task(pump_events(), name=f"agent-client-outbox-{connection.generation}")
        while True:
            frame = await _receive_frame(websocket)
            if isinstance(frame, ClientHeartbeatFrame):
                gateway.validate_scope(connection, frame)
                continue
            if isinstance(frame, ClientAckFrame):
                try:
                    gateway.acknowledge(connection, frame)
                except AgentClientResyncRequired:
                    await _send(websocket, gateway.snapshot(connection), send_lock)
                continue
            if isinstance(frame, ClientResyncFrame):
                gateway.validate_scope(connection, frame)
                await _send(websocket, gateway.snapshot(connection), send_lock)
                continue
            if not isinstance(frame, ClientCommandFrame):
                raise AgentClientScopeError("server frame received from client")
            receipt = await gateway.process_command(connection, frame)
            await _send(websocket, receipt, send_lock)
            if frame.payload.kind == "session.create":
                await _send(websocket, gateway.snapshot(connection), send_lock)
    except WebSocketDisconnect:
        pass
    except AgentClientStaleGeneration:
        await websocket.close(code=4408, reason="stale client socket generation")
    except (AgentClientScopeError, ClientProtocolError):
        await websocket.close(code=4400, reason="invalid agent client frame")
    except (AgentClientSlowConsumer, asyncio.TimeoutError):
        with suppress(RuntimeError):
            await websocket.close(code=4413, reason="agent client resync required")
    except Exception:
        with suppress(RuntimeError):
            await websocket.close(code=1011, reason="agent client command unavailable")
    finally:
        if pump_task is not None:
            pump_task.cancel()
            with suppress(asyncio.CancelledError):
                await pump_task
        gateway.unregister(connection)


__all__ = ["get_agent_client_gateway", "router"]
