"""Authenticated REST ticket issuer and public ``agent.client.v2`` router."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections import deque
from contextlib import suppress
from pathlib import Path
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
from agent_runtime.workspace_git import (
    WorkspaceGitApprovalRequired,
    WorkspaceGitError,
    WorkspaceGitService,
)
from agent_session.diagnostics import AgentFrontendDiagnosticsRepository
from agent_session.service import AgentSessionService
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from core.config import settings
from core.db_manager import run_sync
from security.jwt_auth import Role, TokenPayload
from security.runtime_policy import is_production_environment

from .agent_sessions import get_agent_session_service, get_agent_session_user
from .workspace import _require_accessible_workspace

router = APIRouter(prefix="/agent-client", tags=["Agent Client"])

_TICKET_PREFIX = "ticket."
_WS_PATH = "/agent-client/ws"
_SEND_TIMEOUT_SECONDS = 5.0
_HELLO_TIMEOUT_SECONDS = 10.0
_IDLE_TIMEOUT_SECONDS = 45.0


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentClientTicketRequest(_StrictModel):
    intent: Literal["bind", "create"]
    workspace_id: Annotated[str, Field(min_length=1, max_length=200)]
    session_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None


class AgentClientGitActionRequest(_StrictModel):
    action: Literal[
        "stage", "unstage", "branch_create", "branch_switch", "branch_delete",
        "commit", "discard", "recovery_restore",
    ]
    paths: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(default_factory=list, max_length=500)
    branch: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    message: Annotated[str, Field(min_length=1, max_length=500)] | None = None
    recovery_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    approval_part_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None


class AgentClientGitApprovalDecision(_StrictModel):
    approved: bool


class _SlidingWindowLimiter:
    def __init__(self, *, limit: int, window_seconds: float, max_keys: int = 4096):
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max(1, int(max_keys))
        self._attempts: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def admit(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            for stale_key in tuple(self._attempts):
                attempts = self._attempts[stale_key]
                while attempts and now - attempts[0] >= self.window_seconds:
                    attempts.popleft()
                if not attempts:
                    self._attempts.pop(stale_key, None)
            if key not in self._attempts and len(self._attempts) >= self.max_keys:
                oldest = min(self._attempts, key=lambda item: self._attempts[item][-1])
                self._attempts.pop(oldest, None)
            attempts = self._attempts.setdefault(key, deque())
            while attempts and now - attempts[0] >= self.window_seconds:
                attempts.popleft()
            if len(attempts) >= self.limit:
                return False
            attempts.append(now)
            return True

    @property
    def key_count(self) -> int:
        with self._lock:
            return len(self._attempts)


_ticket_issue_limiter = _SlidingWindowLimiter(limit=10, window_seconds=60.0)
_connection_limiter = _SlidingWindowLimiter(limit=20, window_seconds=60.0)
_gateway: AgentClientGateway | None = None
_gateway_lock = threading.Lock()


def _trusted_origins() -> frozenset[str]:
    raw = settings.allowed_origins
    values = raw if isinstance(raw, list) else [raw]
    trusted = {str(value).rstrip("/") for value in values if value and value != "*"}
    trusted.add("app://renderer")
    if not is_production_environment(settings):
        trusted.update({"http://127.0.0.1:5173", "http://localhost:5173"})
    return frozenset(trusted)


def _require_trusted_origin(origin: str | None) -> str:
    normalized = str(origin or "").strip().rstrip("/")
    if not normalized or normalized not in _trusted_origins():
        raise HTTPException(status_code=403, detail="Agent client Origin is not trusted")
    return normalized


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


def _git_context(
    service: AgentSessionService,
    *,
    session_id: str,
    user: TokenPayload,
) -> tuple[Any, WorkspaceGitService]:
    try:
        session = service.get_session(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Agent Session not found") from exc
    _owner, workspace_id, _agent_id, _runtime_mode = _session_scope(session)
    if not workspace_id:
        raise HTTPException(status_code=409, detail="Agent Session Workspace is unavailable")
    _authorize_bound_session(
        service,
        session_id=session_id,
        workspace_id=workspace_id,
        user=user,
    )
    value = session.model_dump(mode="python") if hasattr(session, "model_dump") else session
    value = value if isinstance(value, dict) else {}
    metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
    workspace = metadata.get("workspace") if isinstance(metadata.get("workspace"), dict) else {}
    project_path = str(value.get("project_path") or workspace.get("path") or "").strip()
    if not project_path:
        raise HTTPException(status_code=409, detail="Agent Session repository is unavailable")
    recovery_root = Path(service.repository.db_path).resolve().parent / "agent-git-recovery" / session_id
    try:
        git = WorkspaceGitService(project_path, recovery_root=recovery_root)
    except WorkspaceGitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return session, git


def _canonical_git_action(request: AgentClientGitActionRequest, git: WorkspaceGitService) -> dict[str, Any]:
    value: dict[str, Any] = {"action": request.action}
    if request.action in {"stage", "unstage", "discard"}:
        value["paths"] = list(git.normalize_paths(request.paths))
    elif request.paths:
        raise HTTPException(status_code=422, detail="Git action does not accept paths")
    if request.action in {"branch_create", "branch_switch", "branch_delete"}:
        if not request.branch:
            raise HTTPException(status_code=422, detail="Git action requires branch")
        value["branch"] = request.branch.strip()
    elif request.branch is not None:
        raise HTTPException(status_code=422, detail="Git action does not accept branch")
    if request.action == "commit":
        if not request.message:
            raise HTTPException(status_code=422, detail="Git commit requires message")
        value["message"] = request.message.strip()
    elif request.message is not None:
        raise HTTPException(status_code=422, detail="Git action does not accept message")
    if request.action == "recovery_restore":
        if not request.recovery_id:
            raise HTTPException(status_code=422, detail="Git restore requires recovery_id")
        value["recovery_id"] = request.recovery_id
    elif request.recovery_id is not None:
        raise HTTPException(status_code=422, detail="Git action does not accept recovery_id")
    return value


def _git_action_digest(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _pending_git_actions(service: AgentSessionService, session_id: str) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for part in service.repository.list_parts(session_id):
        payload = part.get("payload") if isinstance(part.get("payload"), dict) else {}
        if payload.get("kind") != "workspace.git.approval.v1" or part.get("status") not in {"pending", "approved"}:
            continue
        pending.append(
            {
                "part_id": str(part["id"]),
                "status": str(part["status"]),
                "action": str(payload.get("request", {}).get("action") or ""),
                "summary": str(payload.get("public_summary") or "Git action requires approval"),
                "request": payload.get("request") if isinstance(payload.get("request"), dict) else {},
            }
        )
    return pending


def _request_git_approval(
    service: AgentSessionService,
    *,
    session_id: str,
    action: dict[str, Any],
    fingerprint: str,
) -> dict[str, Any]:
    digest = _git_action_digest(action)
    for part in service.repository.list_parts(session_id):
        payload = part.get("payload") if isinstance(part.get("payload"), dict) else {}
        if (
            payload.get("kind") == "workspace.git.approval.v1"
            and payload.get("action_digest") == digest
            and payload.get("git_fingerprint") == fingerprint
            and part.get("status") in {"pending", "approved"}
        ):
            return part
    label = action["action"].replace("_", " ")
    return service.repository.add_part(
        session_id,
        "summary",
        status="pending",
        title="Git approval",
        content=f"Approve Git {label}",
        payload={
            "kind": "workspace.git.approval.v1",
            "action_digest": digest,
            "git_fingerprint": fingerprint,
            "request": action,
            "tool": f"workspace.git.{action['action']}",
            "public_summary": f"Git {label} requires approval",
        },
    )


def _execute_git_action(git: WorkspaceGitService, action: dict[str, Any], *, approved: bool) -> dict[str, Any]:
    kind = action["action"]
    if kind == "stage":
        return {"snapshot": git.stage(action["paths"])}
    if kind == "unstage":
        return {"snapshot": git.unstage(action["paths"])}
    if kind == "branch_create":
        return {"snapshot": git.create_branch(action["branch"])}
    if kind == "branch_switch":
        return {"snapshot": git.switch_branch(action["branch"], approved=approved)}
    if kind == "branch_delete":
        return git.delete_branch(action["branch"], approved=approved)
    if kind == "commit":
        return {"snapshot": git.commit(action["message"], approved=approved)}
    if kind == "discard":
        return git.discard(action["paths"], approved=approved)
    if kind == "recovery_restore":
        return git.restore_recovery(action["recovery_id"], approved=approved)
    raise WorkspaceGitError("Git action is unavailable")


@router.post("/tickets")
async def issue_agent_client_ticket(
    request: Request,
    ticket_request: AgentClientTicketRequest,
    service: AgentSessionService = Depends(get_agent_session_service),
    gateway: AgentClientGateway = Depends(get_agent_client_gateway),
    current_user: TokenPayload = Depends(get_agent_session_user),
) -> JSONResponse:
    _require_trusted_origin(request.headers.get("origin"))
    if not _ticket_issue_limiter.admit(current_user.user_id):
        raise HTTPException(status_code=429, detail="Agent client ticket rate limit exceeded")
    if ticket_request.intent == "bind":
        if ticket_request.session_id is None:
            raise HTTPException(status_code=422, detail="Bind ticket requires session_id")
        await run_sync(
            _authorize_bound_session,
            service,
            session_id=ticket_request.session_id,
            workspace_id=ticket_request.workspace_id,
            user=current_user,
        )
    else:
        if ticket_request.session_id is not None:
            raise HTTPException(status_code=422, detail="Create ticket cannot include session_id")
        await run_sync(_require_accessible_workspace, ticket_request.workspace_id, current_user)
    issued = await run_sync(
        gateway.repository.issue_client_ticket,
        user_id=current_user.user_id,
        workspace_id=ticket_request.workspace_id,
        session_id=ticket_request.session_id,
        intent=ticket_request.intent,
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


@router.get("/sessions/{session_id}/timeline")
async def get_agent_client_timeline(
    session_id: str,
    before_sequence: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    service: AgentSessionService = Depends(get_agent_session_service),
    gateway: AgentClientGateway = Depends(get_agent_client_gateway),
    current_user: TokenPayload = Depends(get_agent_session_user),
) -> JSONResponse:
    """Return backwards history from the canonical public outbox only."""

    try:
        session = await run_sync(service.get_session, session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Agent Session not found") from exc
    _owner, workspace_id, _agent_id, _runtime_mode = _session_scope(session)
    if not workspace_id:
        raise HTTPException(status_code=409, detail="Agent Session Workspace is unavailable")
    await run_sync(
        _authorize_bound_session,
        service,
        session_id=session_id,
        workspace_id=workspace_id,
        user=current_user,
    )
    page = await run_sync(
        gateway.repository.list_public_timeline_before,
        session_id,
        before_sequence=before_sequence,
        limit=limit,
    )
    return JSONResponse(page, headers={"Cache-Control": "no-store"})


@router.get("/sessions/{session_id}/git")
async def get_agent_client_git_snapshot(
    session_id: str,
    path: str | None = None,
    service: AgentSessionService = Depends(get_agent_session_service),
    current_user: TokenPayload = Depends(get_agent_session_user),
) -> JSONResponse:
    """Read bounded Git truth from the authorized Session Workspace."""

    try:
        _session, git = await run_sync(_git_context, service, session_id=session_id, user=current_user)
        snapshot = await run_sync(git.snapshot, diff_path=path)
        snapshot["pending_actions"] = await run_sync(_pending_git_actions, service, session_id)
    except WorkspaceGitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})


@router.post("/sessions/{session_id}/git/actions")
async def run_agent_client_git_action(
    session_id: str,
    request: AgentClientGitActionRequest,
    service: AgentSessionService = Depends(get_agent_session_service),
    current_user: TokenPayload = Depends(get_agent_session_user),
) -> JSONResponse:
    """Run one typed Workspace Git action or create its persisted approval."""

    _session, git = await run_sync(_git_context, service, session_id=session_id, user=current_user)
    try:
        action = _canonical_git_action(request, git)
        snapshot = await run_sync(git.snapshot)
    except WorkspaceGitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    destructive = action["action"] in {"branch_delete", "commit", "discard", "recovery_restore"}

    if request.approval_part_id:
        part = await run_sync(service.repository.get_part, request.approval_part_id)
        payload = part.get("payload") if isinstance(part, dict) and isinstance(part.get("payload"), dict) else {}
        if (
            not isinstance(part, dict)
            or part.get("session_id") != session_id
            or part.get("type") != "summary"
            or part.get("status") != "approved"
            or payload.get("kind") != "workspace.git.approval.v1"
            or payload.get("action_digest") != _git_action_digest(action)
            or payload.get("request") != action
            or payload.get("git_fingerprint") != snapshot["fingerprint"]
        ):
            raise HTTPException(status_code=409, detail="Git approval is stale or unavailable")
        claimed = await run_sync(
            service.repository.update_part_if_status,
            request.approval_part_id,
            "approved",
            status="running",
        )
        if claimed is None:
            raise HTTPException(status_code=409, detail="Git approval was already consumed")
        try:
            result = await run_sync(_execute_git_action, git, action, approved=True)
        except WorkspaceGitError as exc:
            await run_sync(service.repository.update_part, request.approval_part_id, status="approved")
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await run_sync(
            service.repository.update_part,
            request.approval_part_id,
            status="executed",
            payload={**payload, "result": {key: value for key, value in result.items() if key != "snapshot"}},
        )
        return JSONResponse({"state": "executed", **result}, headers={"Cache-Control": "no-store"})

    if destructive:
        part = await run_sync(
            _request_git_approval,
            service,
            session_id=session_id,
            action=action,
            fingerprint=snapshot["fingerprint"],
        )
        return JSONResponse(
            {"state": "approval_required", "part_id": part["id"], "action": action["action"]},
            status_code=202,
            headers={"Cache-Control": "no-store"},
        )

    try:
        result = await run_sync(_execute_git_action, git, action, approved=False)
    except WorkspaceGitApprovalRequired:
        part = await run_sync(
            _request_git_approval,
            service,
            session_id=session_id,
            action=action,
            fingerprint=snapshot["fingerprint"],
        )
        return JSONResponse(
            {"state": "approval_required", "part_id": part["id"], "action": action["action"]},
            status_code=202,
            headers={"Cache-Control": "no-store"},
        )
    except WorkspaceGitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse({"state": "executed", **result}, headers={"Cache-Control": "no-store"})


@router.post("/sessions/{session_id}/git/actions/{part_id}/resolve")
async def resolve_agent_client_git_action(
    session_id: str,
    part_id: str,
    decision: AgentClientGitApprovalDecision,
    service: AgentSessionService = Depends(get_agent_session_service),
    current_user: TokenPayload = Depends(get_agent_session_user),
) -> JSONResponse:
    await run_sync(_git_context, service, session_id=session_id, user=current_user)
    part = await run_sync(service.repository.get_part, part_id)
    payload = part.get("payload") if isinstance(part, dict) and isinstance(part.get("payload"), dict) else {}
    if (
        not isinstance(part, dict)
        or part.get("session_id") != session_id
        or part.get("type") != "summary"
        or part.get("status") != "pending"
        or payload.get("kind") != "workspace.git.approval.v1"
    ):
        raise HTTPException(status_code=409, detail="Git approval is unavailable")
    status = "approved" if decision.approved else "failed"
    updated = await run_sync(
        service.repository.update_part_if_status,
        part_id,
        "pending",
        status=status,
        payload={**payload, "decision": "approved" if decision.approved else "rejected"},
    )
    if updated is None:
        raise HTTPException(status_code=409, detail="Git approval was already resolved")
    return JSONResponse({"state": status, "part_id": part_id}, headers={"Cache-Control": "no-store"})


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
    try:
        origin = _require_trusted_origin(websocket.headers.get("origin"))
    except HTTPException:
        await websocket.close(code=4403, reason="agent client Origin is not trusted")
        return
    client_host = websocket.client.host if websocket.client is not None else "unknown"
    attempt_key = f"{client_host}|{origin}"
    if not _connection_limiter.admit(attempt_key):
        await websocket.close(code=4429, reason="agent client connection rate limited")
        return
    ticket = _ticket_from_subprotocol(websocket)
    if ticket is None:
        await websocket.close(code=4401, reason="agent client authentication required")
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
                batch = await run_sync(
                    gateway.event_batch,
                    connection,
                    after_sequence=connection.last_sent_sequence,
                )
                if batch is not None:
                    await _send(websocket, batch, send_lock)
            except AgentClientResyncRequired:
                await _send(websocket, await run_sync(gateway.snapshot, connection), send_lock)
            except AgentClientSlowConsumer:
                await _send(
                    websocket,
                    gateway.backpressure(connection, code="slow_consumer"),
                    send_lock,
                )
                await websocket.close(code=4413, reason="agent client resync required")
                return

    try:
        hello = await asyncio.wait_for(
            _receive_frame(websocket),
            timeout=_HELLO_TIMEOUT_SECONDS,
        )
        if not isinstance(hello, ClientHelloFrame):
            raise AgentClientScopeError("client hello is required")
        await run_sync(gateway.accept_hello, connection, hello)
        await _send(websocket, await run_sync(gateway.snapshot, connection), send_lock)
        pump_task = asyncio.create_task(pump_events(), name=f"agent-client-outbox-{connection.generation}")
        while True:
            frame = await asyncio.wait_for(
                _receive_frame(websocket),
                timeout=_IDLE_TIMEOUT_SECONDS,
            )
            if isinstance(frame, ClientHeartbeatFrame):
                gateway.validate_scope(connection, frame)
                continue
            if isinstance(frame, ClientAckFrame):
                try:
                    await run_sync(gateway.acknowledge, connection, frame)
                except AgentClientResyncRequired:
                    await _send(
                        websocket,
                        await run_sync(gateway.snapshot, connection),
                        send_lock,
                    )
                continue
            if isinstance(frame, ClientResyncFrame):
                gateway.validate_scope(connection, frame)
                await _send(websocket, await run_sync(gateway.snapshot, connection), send_lock)
                continue
            if not isinstance(frame, ClientCommandFrame):
                raise AgentClientScopeError("server frame received from client")
            receipt = await gateway.process_command(connection, frame)
            await _send(websocket, receipt, send_lock)
            if frame.payload.kind == "session.create":
                await _send(websocket, await run_sync(gateway.snapshot, connection), send_lock)
    except WebSocketDisconnect:
        pass
    except AgentClientStaleGeneration:
        await websocket.close(code=4408, reason="stale client socket generation")
    except (AgentClientScopeError, ClientProtocolError):
        await websocket.close(code=4400, reason="invalid agent client frame")
    except asyncio.TimeoutError:
        with suppress(RuntimeError):
            await websocket.close(code=4408, reason="agent client heartbeat timed out")
    except AgentClientSlowConsumer:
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
