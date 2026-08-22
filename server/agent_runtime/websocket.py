"""Loopback-only bootstrap and internal WebSocket for the Pi worker.

The bootstrap and handshake DTOs are intentionally separate from the frozen
``agent.pi.runtime.v1`` frame union.  The only value that contains a process
token is the private bootstrap response; the token is never accepted anywhere
except the WebSocket ``Authorization`` header.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import secrets
import uuid
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, Final, Literal

from fastapi import APIRouter, FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.websockets import WebSocketDisconnect

from core.config import settings

from .contracts import RuntimeCapabilities, RuntimeIdentity
from .pi_provider import (
    PiRuntimeProvider,
    PiRuntimeSelectionError,
    set_default_pi_runtime_provider,
)
from .protocol import (
    MAX_CONTROL_FRAME_BYTES,
    FrameType,
    ProtocolError,
    RuntimeFrame,
    decode_frame,
)
from .repository import AgentRuntimeRepository
from .worker_registry import (
    PI_RUNTIME_VERSION,
    WorkerBackpressureError,
    WorkerIdentityConflict,
    WorkerNotReadyError,
    WorkerProtocolError,
    WorkerRegistry,
    WorkerTokenError,
)

logger = logging.getLogger(__name__)

BOOTSTRAP_PATH: Final[str] = "/internal/agent-runtime/bootstrap"
STATUS_PATH: Final[str] = "/internal/agent-runtime/status"
WEBSOCKET_PATH_TEMPLATE: Final[
    str
] = "/internal/agent-runtime/ws/{runtime_instance_id}/{process_binding_id}"
HANDSHAKE_SCHEMA_VERSION: Final[str] = "agent.pi.runtime.handshake.v1"
BOOTSTRAP_SCHEMA_VERSION: Final[str] = "agent.pi.runtime.bootstrap.v1"

CLOSE_AUTHENTICATION_FAILED: Final[int] = 4401
CLOSE_LOOPBACK_REQUIRED: Final[int] = 4403
CLOSE_PROTOCOL_ERROR: Final[int] = 4406
CLOSE_NOT_READY: Final[int] = 4408
CLOSE_TOO_LARGE: Final[int] = 4409
CLOSE_IDENTITY_CONFLICT: Final[int] = 4410
CLOSE_BACKPRESSURE: Final[int] = 4429

_CLOSE_REASONS: Final[dict[int, str]] = {
    CLOSE_AUTHENTICATION_FAILED: "runtime authentication failed",
    CLOSE_LOOPBACK_REQUIRED: "loopback connection required",
    CLOSE_PROTOCOL_ERROR: "runtime protocol rejected",
    CLOSE_NOT_READY: "runtime operation is not ready",
    CLOSE_TOO_LARGE: "runtime frame is too large",
    CLOSE_IDENTITY_CONFLICT: "runtime identity is already connected",
    CLOSE_BACKPRESSURE: "runtime transport is backpressured",
}
_BOOTSTRAP_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "runtime_name",
        "runtime_version",
        "runtime_instance_id",
        "process_binding_id",
        "protocol_version",
        "capabilities",
    }
)
_HANDSHAKE_FIELDS: Final[frozenset[str]] = frozenset(
    {"type", "schema_version", "runtime", "capabilities"}
)
_IDENTITY_FIELDS: Final[frozenset[str]] = frozenset(
    {"runtime_name", "runtime_version", "instance_id", "process_binding_id"}
)
_CAPABILITY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "protocol_version",
        "tool_execution",
        "supports_steering",
        "supports_followup",
        "supports_approval_resume",
        "supports_snapshots",
    }
)
_LIFECYCLE_TYPES: Final[frozenset[FrameType]] = frozenset(
    {
        FrameType.TURN_STARTED,
        FrameType.TURN_COMPLETED,
        FrameType.TURN_FAILED,
        FrameType.MESSAGE_STARTED,
        FrameType.MESSAGE_COMPLETED,
        FrameType.TOOL_STARTED,
        FrameType.TOOL_COMPLETED,
        FrameType.QUEUE_ACCEPTED,
        FrameType.QUEUE_CONSUMED,
    }
)
_FORBIDDEN_HANDSHAKE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "bearer",
        "credential",
        "password",
        "provider_secret",
        "runtime_token",
        "secret",
        "token",
    }
)


class _StrictDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


def _exact_keys(value: object, expected: frozenset[str], *, label: str) -> None:
    if not isinstance(value, Mapping) or set(value) != set(expected):
        raise ValueError(f"{label} contains unknown or missing fields")


def _reject_secret_keys(value: object) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if str(key).lower().replace("-", "_") in _FORBIDDEN_HANDSHAKE_KEYS:
                raise ValueError("secret-bearing handshake fields are forbidden")
            _reject_secret_keys(nested)
    elif isinstance(value, list):
        for nested in value:
            _reject_secret_keys(nested)


class RuntimeBootstrapRequest(_StrictDTO):
    schema_version: Literal[BOOTSTRAP_SCHEMA_VERSION]
    runtime_name: Literal["pi"]
    runtime_version: str = Field(min_length=1, max_length=100)
    runtime_instance_id: str = Field(min_length=1, max_length=200)
    process_binding_id: str = Field(min_length=1, max_length=200)
    protocol_version: Literal["agent.pi.runtime.v1"]
    capabilities: RuntimeCapabilities

    @model_validator(mode="before")
    @classmethod
    def require_exact_wire_shape(cls, value: Any) -> Any:
        _reject_secret_keys(value)
        _exact_keys(value, _BOOTSTRAP_FIELDS, label="bootstrap")
        if isinstance(value, Mapping):
            _exact_keys(
                value.get("capabilities"), _CAPABILITY_FIELDS, label="capabilities"
            )
        return value

    @model_validator(mode="after")
    def require_supported_runtime(self) -> RuntimeBootstrapRequest:
        if self.runtime_version != PI_RUNTIME_VERSION:
            raise ValueError("unsupported Pi runtime version")
        if self.capabilities.tool_execution != "sequential":
            raise ValueError("Pi worker must use sequential tool execution")
        return self


class RuntimeHandshake(_StrictDTO):
    type: Literal["runtime.handshake"]
    schema_version: Literal[HANDSHAKE_SCHEMA_VERSION]
    runtime: RuntimeIdentity
    capabilities: RuntimeCapabilities

    @model_validator(mode="before")
    @classmethod
    def require_exact_wire_shape(cls, value: Any) -> Any:
        _reject_secret_keys(value)
        _exact_keys(value, _HANDSHAKE_FIELDS, label="handshake")
        if isinstance(value, Mapping):
            _exact_keys(
                value.get("runtime"), _IDENTITY_FIELDS, label="runtime identity"
            )
            _exact_keys(
                value.get("capabilities"), _CAPABILITY_FIELDS, label="capabilities"
            )
        return value


class RuntimeBootstrapResponse(_StrictDTO):
    """Private response consumed by Electron main, never included in OpenAPI."""

    schema_version: Literal[BOOTSTRAP_SCHEMA_VERSION]
    runtime_instance_id: str
    process_binding_id: str
    protocol_version: Literal["agent.pi.runtime.v1"]
    websocket_url: str
    websocket_path: str
    session_host: Literal["coding-agent"]
    token: str = Field(repr=False, min_length=32)


class RuntimeHandshakeAccepted(_StrictDTO):
    type: Literal["runtime.handshake.accepted"]
    schema_version: Literal[HANDSHAKE_SCHEMA_VERSION]
    runtime_instance_id: str
    process_binding_id: str
    protocol_version: Literal["agent.pi.runtime.v1"]
    capabilities: RuntimeCapabilities


def _configured_internal_key(explicit: str | None) -> str:
    return str(
        explicit
        or os.environ.get("INTERNAL_SERVICE_API_KEY")
        or os.environ.get("INFERENCE_INTERNAL_API_KEY")
        or getattr(settings, "inference_internal_api_key", "")
        or ""
    ).strip()


def _loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host in {"localhost", "testclient"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _bearer_matches(value: str | None, expected_key: str) -> bool:
    expected = f"Bearer {expected_key}" if expected_key else ""
    return bool(expected and value and secrets.compare_digest(value, expected))


def _bearer_token(value: str | None) -> str | None:
    if not value or not value.startswith("Bearer "):
        return None
    token = value[7:]
    return token if token else None


def _reject_response(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": message})


async def _close(websocket: WebSocket, code: int) -> None:
    with suppress(Exception):
        await websocket.close(
            code=code, reason=_CLOSE_REASONS.get(code, "runtime connection rejected")
        )


def _websocket_url(request: Request, path: str) -> str:
    port = request.url.port
    if port is None:
        port = 443 if request.url.scheme == "https" else 80
    scheme = "wss" if request.url.scheme == "https" else "ws"
    return f"{scheme}://127.0.0.1:{port}{path}"


def _as_frame_bytes(message: Mapping[str, Any]) -> bytes:
    if message.get("type") == "websocket.receive":
        if message.get("bytes") is not None:
            return bytes(message["bytes"])
        if message.get("text") is not None:
            return str(message["text"]).encode("utf-8")
    raise ProtocolError("runtime WebSocket message must be text or binary")


async def _outbound_pump(
    websocket: WebSocket,
    registration: Any,
    registry: WorkerRegistry,
) -> None:
    while True:
        registry.cleanup_stale()
        connection = registration.connection
        if connection.close_requested:
            await _close(websocket, connection.close_code or CLOSE_NOT_READY)
            return
        try:
            raw = await asyncio.to_thread(connection.pop_outbound, 0.25)
        except TimeoutError:
            continue
        await websocket.send_bytes(raw)


def register_runtime_routes(
    app: FastAPI,
    *,
    registry: WorkerRegistry | None = None,
    internal_service_key: str | None = None,
    runtime_provider: PiRuntimeProvider | None = None,
) -> WorkerRegistry:
    """Install private runtime routes and return the app-owned live registry."""

    live_registry = registry or WorkerRegistry(
        repository=AgentRuntimeRepository(auto_migrate=False),
    )
    runtime_repository = live_registry.repository or AgentRuntimeRepository(
        auto_migrate=False
    )
    live_registry.repository = runtime_repository
    outbox_consumer_id = f"pi-runtime-{uuid.uuid4().hex}"

    def _broadcast_committed(session_id: str) -> int:
        # Resolve the product event service lazily so route registration does
        # not construct a second AgentSessionService.  Only the event service
        # drains already-committed rows; it never receives worker callbacks.
        try:
            from api.agent_sessions import get_agent_session_service

            service = get_agent_session_service()
            return service.event_service.drain_committed_runtime_outbox(
                runtime_repository,
                consumer_id=outbox_consumer_id,
                session_id=session_id,
            )
        except Exception:
            return 0

    live_runtime_provider = runtime_provider or PiRuntimeProvider(
        registry=live_registry,
        repository=runtime_repository,
        event_broadcast=_broadcast_committed,
    )
    set_default_pi_runtime_provider(live_runtime_provider)
    expected_key = _configured_internal_key(internal_service_key)
    router = APIRouter()

    @router.post(BOOTSTRAP_PATH, include_in_schema=False)
    async def runtime_bootstrap(request: Request) -> JSONResponse:
        client_host = request.client.host if request.client else None
        if not _loopback_host(client_host):
            return _reject_response(403, "loopback connection required")
        if not _bearer_matches(request.headers.get("authorization"), expected_key):
            return _reject_response(401, "internal authentication required")
        try:
            body = await request.body()
            parsed = json.loads(body.decode("utf-8"))
            payload = RuntimeBootstrapRequest.model_validate(parsed)
            session_host = live_runtime_provider.bootstrap_session_host()
            grant = live_registry.bootstrap(
                identity=RuntimeIdentity(
                    runtime_name=payload.runtime_name,
                    runtime_version=payload.runtime_version,
                    instance_id=payload.runtime_instance_id,
                    process_binding_id=payload.process_binding_id,
                ),
                capabilities=payload.capabilities,
            )
        except WorkerIdentityConflict:
            return _reject_response(409, "runtime bootstrap identity conflict")
        except (
            PiRuntimeSelectionError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValidationError,
            ValueError,
            WorkerNotReadyError,
        ) as exc:
            del exc
            return _reject_response(400, "invalid runtime bootstrap request")
        path = WEBSOCKET_PATH_TEMPLATE.format(
            runtime_instance_id=grant.identity.instance_id,
            process_binding_id=grant.identity.process_binding_id,
        )
        response = RuntimeBootstrapResponse(
            schema_version=BOOTSTRAP_SCHEMA_VERSION,
            runtime_instance_id=grant.identity.instance_id,
            process_binding_id=grant.identity.process_binding_id,
            protocol_version="agent.pi.runtime.v1",
            websocket_url=_websocket_url(request, path),
            websocket_path=path,
            session_host=session_host,
            token=grant.token.reveal(),
        )
        return JSONResponse(
            response.model_dump(mode="json"),
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @router.get(STATUS_PATH, include_in_schema=False)
    async def runtime_status(request: Request) -> JSONResponse:
        client_host = request.client.host if request.client else None
        if not _loopback_host(client_host):
            return _reject_response(403, "loopback connection required")
        if not _bearer_matches(request.headers.get("authorization"), expected_key):
            return _reject_response(401, "internal authentication required")
        return JSONResponse(live_registry.readiness())

    @router.websocket(WEBSOCKET_PATH_TEMPLATE, name="pi_runtime_websocket")
    async def runtime_websocket(
        websocket: WebSocket,
        runtime_instance_id: str,
        process_binding_id: str,
    ) -> None:
        client_host = websocket.client.host if websocket.client else None
        if not _loopback_host(client_host):
            await _close(websocket, CLOSE_LOOPBACK_REQUIRED)
            return
        # No query string is part of the private transport contract. Rejecting
        # all query parameters prevents a caller from placing a runtime token
        # under an alternate key that access logs could retain.
        if websocket.query_params:
            await _close(websocket, CLOSE_AUTHENTICATION_FAILED)
            return
        token = _bearer_token(websocket.headers.get("authorization"))
        if token is None:
            await _close(websocket, CLOSE_AUTHENTICATION_FAILED)
            return
        try:
            live_registry.verify_token(
                RuntimeIdentity(
                    runtime_name="pi",
                    runtime_version=PI_RUNTIME_VERSION,
                    instance_id=runtime_instance_id,
                    process_binding_id=process_binding_id,
                ),
                token,
            )
        except WorkerTokenError:
            await _close(websocket, CLOSE_AUTHENTICATION_FAILED)
            return

        await websocket.accept()
        registration = None
        runtime_tasks: set[asyncio.Task[None]] = set()
        runtime_frame_lock = asyncio.Lock()
        try:
            try:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    return
                raw_handshake = _as_frame_bytes(message)
            except WebSocketDisconnect:
                return
            except ProtocolError:
                await _close(websocket, CLOSE_PROTOCOL_ERROR)
                return
            if len(raw_handshake) > MAX_CONTROL_FRAME_BYTES:
                await _close(websocket, CLOSE_TOO_LARGE)
                return
            try:
                handshake = RuntimeHandshake.model_validate(
                    json.loads(raw_handshake.decode("utf-8"))
                )
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                ValidationError,
                ValueError,
            ):
                await _close(websocket, CLOSE_PROTOCOL_ERROR)
                return
            if (
                handshake.runtime.instance_id != runtime_instance_id
                or handshake.runtime.process_binding_id != process_binding_id
            ):
                await _close(websocket, CLOSE_PROTOCOL_ERROR)
                return
            try:
                registration = live_registry.register(
                    identity=handshake.runtime,
                    capabilities=handshake.capabilities,
                    token=token,
                    connection_id=uuid.uuid4().hex,
                )
            except WorkerIdentityConflict:
                await _close(websocket, CLOSE_IDENTITY_CONFLICT)
                return
            except WorkerTokenError:
                await _close(websocket, CLOSE_AUTHENTICATION_FAILED)
                return
            except WorkerNotReadyError:
                await _close(websocket, CLOSE_NOT_READY)
                return

            accepted = RuntimeHandshakeAccepted(
                type="runtime.handshake.accepted",
                schema_version=HANDSHAKE_SCHEMA_VERSION,
                runtime_instance_id=runtime_instance_id,
                process_binding_id=process_binding_id,
                protocol_version="agent.pi.runtime.v1",
                capabilities=handshake.capabilities,
            )
            await websocket.send_json(accepted.model_dump(mode="json"))
            # Startup recovery owns the first post-handshake command.  It
            # claims any deterministic restore in SQLite before this socket
            # can receive queued steering/follow-up delivery.
            try:
                await live_runtime_provider.recover_for_worker(runtime_instance_id)
            except Exception:  # noqa: BLE001 - private transport fails closed
                await _close(websocket, CLOSE_NOT_READY)
                return
            await live_runtime_provider.replay_pending_interventions(
                runtime_instance_id
            )
            outbound_task = asyncio.create_task(
                _outbound_pump(websocket, registration, live_registry)
            )
            try:
                while True:
                    message = await websocket.receive()
                    if message.get("type") == "websocket.disconnect":
                        break
                    try:
                        raw = _as_frame_bytes(message)
                        if len(raw) > MAX_CONTROL_FRAME_BYTES:
                            await _close(websocket, CLOSE_TOO_LARGE)
                            break
                        incoming = decode_frame(raw)
                        if incoming.type is FrameType.MODEL_SAMPLE:
                            # The Python-authoritative model broker was the
                            # only model.sample owner and has been removed
                            # (Phase B3): coding-agent hosts run native model
                            # providers from session grants. A frame with no
                            # production owner fails closed instead of being
                            # executed or silently ignored.
                            logger.warning(
                                "runtime frame rejected: model.sample has no production owner "
                                "(runtime_instance_id=%s, frame_id=%s)",
                                runtime_instance_id,
                                getattr(incoming, "frame_id", "?"),
                            )
                            await _close(websocket, CLOSE_PROTOCOL_ERROR)
                            break
                        live_registry.enqueue_inbound(
                            runtime_instance_id,
                            raw,
                            connection_id=registration.connection_id,
                            deliver_to_application=incoming.type
                            not in {FrameType.TOOL_INVOKE, *(_LIFECYCLE_TYPES)},
                        )
                        if (
                            incoming.type is FrameType.TOOL_INVOKE
                            or incoming.type in _LIFECYCLE_TYPES
                        ):

                            async def _handle_runtime_frame(
                                frame: RuntimeFrame = incoming,
                            ) -> None:
                                async with runtime_frame_lock:
                                    await live_runtime_provider.handle_frame(
                                        frame,
                                        runtime_instance_id=runtime_instance_id,
                                    )

                            task = asyncio.create_task(_handle_runtime_frame())
                            runtime_tasks.add(task)

                            def _finish_runtime_task(
                                done_task: asyncio.Task[None],
                            ) -> None:
                                runtime_tasks.discard(done_task)
                                with suppress(asyncio.CancelledError, Exception):
                                    done_task.result()

                            task.add_done_callback(_finish_runtime_task)
                    except WorkerBackpressureError:
                        await _close(websocket, CLOSE_BACKPRESSURE)
                        break
                    except WorkerNotReadyError:
                        await _close(websocket, CLOSE_NOT_READY)
                        break
                    except WorkerIdentityConflict:
                        await _close(websocket, CLOSE_IDENTITY_CONFLICT)
                        break
                    except (ProtocolError, WorkerProtocolError):
                        await _close(websocket, CLOSE_PROTOCOL_ERROR)
                        break
            finally:
                outbound_task.cancel()
                with suppress(asyncio.CancelledError):
                    await outbound_task
                for task in runtime_tasks:
                    task.cancel()
                if runtime_tasks:
                    await asyncio.gather(*runtime_tasks, return_exceptions=True)
                await live_runtime_provider.handle_worker_disconnect(
                    runtime_instance_id
                )
        except WebSocketDisconnect:
            pass
        finally:
            if registration is not None:
                live_registry.disconnect(
                    runtime_instance_id, registration.connection_id
                )

    app.include_router(router)
    app.state.pi_worker_registry = live_registry
    app.state.pi_runtime_provider = live_runtime_provider
    app.state.pi_runtime_bootstrap_path = BOOTSTRAP_PATH
    app.state.pi_runtime_websocket_path_template = WEBSOCKET_PATH_TEMPLATE
    return live_registry


__all__ = [
    "BOOTSTRAP_PATH",
    "BOOTSTRAP_SCHEMA_VERSION",
    "CLOSE_AUTHENTICATION_FAILED",
    "CLOSE_BACKPRESSURE",
    "CLOSE_IDENTITY_CONFLICT",
    "CLOSE_LOOPBACK_REQUIRED",
    "CLOSE_NOT_READY",
    "CLOSE_PROTOCOL_ERROR",
    "CLOSE_TOO_LARGE",
    "HANDSHAKE_SCHEMA_VERSION",
    "RuntimeBootstrapRequest",
    "RuntimeBootstrapResponse",
    "RuntimeHandshake",
    "RuntimeHandshakeAccepted",
    "STATUS_PATH",
    "WEBSOCKET_PATH_TEMPLATE",
    "register_runtime_routes",
]
