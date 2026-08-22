"""Live registry and bounded transport for the supervised Pi worker.

The registry is deliberately a connection/liveness index, not an authority
store.  Runtime facts still belong to the Task 2 SQLite journal; this module
only owns which authenticated process is currently connected and the bounded
bytes waiting at that connection.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from .contracts import RuntimeCapabilities, RuntimeIdentity, ToolExecutionMode
from .protocol import (
    FRAME_TYPES,
    FrameType,
    IssuedRuntimeToken,
    ProtocolError,
    RuntimeFrame,
    RuntimeTokenAuthority,
    decode_frame,
    encode_frame,
)
from .repository import AgentRuntimeRepository

PI_RUNTIME_VERSION: Final[str] = "0.83.0"
DEFAULT_HEARTBEAT_TIMEOUT: Final[float] = 15.0
DEFAULT_INBOUND_QUEUE_LIMIT: Final[int] = 64
DEFAULT_OUTBOUND_QUEUE_LIMIT: Final[int] = 64
MAX_QUEUE_LIMIT: Final[int] = 4096
WORKER_REPLACED_CLOSE_CODE: Final[int] = 4410

# Task 4 implements the Build turn host and the Python-owned tool bridge.  The
# set remains exported for compatibility with Task 3C callers, but is empty:
# unsupported future commands must fail through the direction/contract gates,
# never by silently falling back to another runtime.
UNIMPLEMENTED_FRAME_TYPES: Final[frozenset[FrameType]] = frozenset()
RUNTIME_COMMAND_TYPES: Final[frozenset[FrameType]] = frozenset(
    {
        FrameType.RUNTIME_START_TURN,
        FrameType.RUNTIME_CANCEL,
        FrameType.RUNTIME_ENQUEUE_STEERING,
        FrameType.RUNTIME_ENQUEUE_FOLLOWUP,
        FrameType.RUNTIME_NAVIGATE_TREE,
        FrameType.RUNTIME_COMPACT,
        FrameType.RUNTIME_RESOLVE_APPROVAL,
        FrameType.RUNTIME_RESTORE,
        FrameType.RUNTIME_CLOSE_SESSION,
    }
)
PYTHON_TO_PI_FRAME_TYPES: Final[frozenset[FrameType]] = frozenset(
    {
        *RUNTIME_COMMAND_TYPES,
        # Session-scoped provider credential push (Task 16F): not a journaled
        # runtime command, so it must never enter RUNTIME_COMMAND_TYPES.
        FrameType.MODEL_GRANT,
        FrameType.MODEL_DELTA,
        FrameType.MODEL_COMPLETION,
        FrameType.MODEL_ERROR,
        FrameType.TOOL_RESULT,
        FrameType.TOOL_ERROR,
        FrameType.RUNTIME_ACK,
    }
)
PI_TO_PYTHON_FRAME_TYPES: Final[frozenset[FrameType]] = frozenset(
    {
        FrameType.MODEL_SAMPLE,
        FrameType.TOOL_INVOKE,
        FrameType.RUNTIME_SNAPSHOT_CANDIDATE,
        FrameType.RUNTIME_SESSION_STATE,
        FrameType.RUNTIME_HEARTBEAT,
        FrameType.TURN_STARTED,
        FrameType.TURN_COMPLETED,
        FrameType.TURN_FAILED,
        FrameType.MESSAGE_STARTED,
        FrameType.MESSAGE_COMPLETED,
        # Coding-workbench assistant streaming facts (commit 678758e) are
        # Pi-to-Python journal events, mirroring worker.ts PI_TO_PYTHON_TYPES.
        FrameType.ASSISTANT_TEXT_DELTA,
        FrameType.ASSISTANT_MESSAGE_COMPLETED,
        FrameType.TOOL_STARTED,
        FrameType.TOOL_COMPLETED,
        FrameType.QUEUE_ACCEPTED,
        FrameType.QUEUE_CONSUMED,
    }
)
if (
    PYTHON_TO_PI_FRAME_TYPES & PI_TO_PYTHON_FRAME_TYPES
    or frozenset(FrameType) != PYTHON_TO_PI_FRAME_TYPES | PI_TO_PYTHON_FRAME_TYPES
):
    raise RuntimeError("agent.pi.runtime.v1 frame directions must be exhaustive and disjoint")


class WorkerRegistryError(RuntimeError):
    """Base class for safe, stable worker lifecycle errors."""

    code: str = "PI_WORKER_ERROR"
    retryable: bool = False

    def __init__(self, message: str) -> None:
        super().__init__(message)


class WorkerIdentityConflict(WorkerRegistryError):
    code = "PI_WORKER_IDENTITY_CONFLICT"


class WorkerTokenError(WorkerRegistryError):
    code = "PI_WORKER_AUTHENTICATION_FAILED"


class WorkerNotReadyError(WorkerRegistryError):
    code = "PI_RUNTIME_NOT_READY"


class WorkerProtocolError(WorkerRegistryError):
    code = "PI_WORKER_PROTOCOL_ERROR"


class JournalAuthorityError(WorkerRegistryError):
    code = "PI_RUNTIME_JOURNAL_REQUIRED"


class WorkerBackpressureError(WorkerRegistryError):
    code = "RUNTIME_BACKPRESSURE"
    retryable = True


def _bounded_limit(value: int, name: str) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not 1 <= result <= MAX_QUEUE_LIMIT:
        raise ValueError(f"{name} must be between 1 and {MAX_QUEUE_LIMIT}")
    return result


def _coerce_identity(value: RuntimeIdentity | Mapping[str, Any]) -> RuntimeIdentity:
    try:
        return value if isinstance(value, RuntimeIdentity) else RuntimeIdentity.model_validate(value)
    except Exception as exc:
        raise WorkerNotReadyError("invalid Pi runtime identity") from exc


def _coerce_capabilities(
    value: RuntimeCapabilities | Mapping[str, Any],
) -> RuntimeCapabilities:
    try:
        return value if isinstance(value, RuntimeCapabilities) else RuntimeCapabilities.model_validate(value)
    except Exception as exc:
        raise WorkerNotReadyError("invalid Pi runtime capabilities") from exc


def _identity_key(identity: RuntimeIdentity) -> tuple[str, str]:
    return (identity.instance_id, identity.process_binding_id)


def _capability_values_are_strict(capabilities: RuntimeCapabilities) -> None:
    if capabilities.protocol_version != "agent.pi.runtime.v1":
        raise WorkerNotReadyError("unsupported runtime protocol version")
    if capabilities.tool_execution != ToolExecutionMode.SEQUENTIAL:
        raise WorkerNotReadyError("Pi worker must negotiate sequential tool execution")
    for name in (
        "supports_steering",
        "supports_followup",
        "supports_approval_resume",
        "supports_snapshots",
    ):
        if not isinstance(getattr(capabilities, name), bool):
            raise WorkerNotReadyError(f"runtime capability {name} must be boolean")


def _validate_identity(identity: RuntimeIdentity) -> None:
    if identity.runtime_name != "pi":
        raise WorkerNotReadyError("unsupported runtime name")
    if identity.runtime_version != PI_RUNTIME_VERSION:
        raise WorkerNotReadyError(f"unsupported Pi runtime version; expected {PI_RUNTIME_VERSION}")
    if not identity.instance_id or not identity.process_binding_id:
        raise WorkerNotReadyError("runtime identity requires instance and process binding")


class BoundedFrameQueue:
    """Thread-safe bounded bytes queue with a stable retryable error."""

    def __init__(self, limit: int, *, direction: str) -> None:
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=_bounded_limit(limit, f"{direction}_queue_limit"))
        self.direction = direction

    def put(self, value: bytes) -> None:
        try:
            self._queue.put_nowait(value)
        except queue.Full as exc:
            raise WorkerBackpressureError(
                f"Pi worker {self.direction} queue is full; retry the operation"
            ) from exc

    def get(self, timeout: float | None = None) -> bytes:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(f"Pi worker {self.direction} queue is empty") from exc

    def qsize(self) -> int:
        return self._queue.qsize()


@dataclass
class WorkerConnection:
    """The transport state attached to one authenticated socket."""

    connection_id: str
    inbound: BoundedFrameQueue
    outbound: BoundedFrameQueue
    active: bool = True
    close_requested: bool = False
    close_code: int | None = None
    _close_reason: str | None = field(default=None, repr=False)

    def request_close(self, *, code: int, reason: str) -> None:
        self.close_requested = True
        self.close_code = int(code)
        self._close_reason = str(reason)[:200]
        self.active = False

    @property
    def close_reason(self) -> str | None:
        return self._close_reason

    def put_inbound(self, raw: bytes) -> None:
        self.inbound.put(raw)

    def put_outbound(self, raw: bytes) -> None:
        self.outbound.put(raw)

    def pop_inbound(self, timeout: float | None = None) -> bytes:
        return self.inbound.get(timeout)

    def pop_outbound(self, timeout: float | None = None) -> bytes:
        return self.outbound.get(timeout)


@dataclass
class RuntimeBootstrapGrant:
    """Private process bootstrap result; never serialized as a public DTO."""

    identity: RuntimeIdentity
    capabilities: RuntimeCapabilities
    token: IssuedRuntimeToken


@dataclass
class WorkerRegistration:
    identity: RuntimeIdentity
    capabilities: RuntimeCapabilities
    connection: WorkerConnection
    registered_at: float
    last_heartbeat_at: float
    schedulable: bool = True
    active: bool = True

    @property
    def connection_id(self) -> str:
        return self.connection.connection_id


class WorkerRegistry:
    """Authenticate, register, and supervise exactly one live worker per ID."""

    def __init__(
        self,
        *,
        token_authority: RuntimeTokenAuthority | None = None,
        repository: AgentRuntimeRepository | None = None,
        clock: Callable[[], float] = time.monotonic,
        heartbeat_timeout: float = DEFAULT_HEARTBEAT_TIMEOUT,
        inbound_queue_limit: int = DEFAULT_INBOUND_QUEUE_LIMIT,
        outbound_queue_limit: int = DEFAULT_OUTBOUND_QUEUE_LIMIT,
    ) -> None:
        if heartbeat_timeout <= 0:
            raise ValueError("heartbeat_timeout must be positive")
        self.token_authority = token_authority or RuntimeTokenAuthority()
        self.repository = repository
        self.clock = clock
        self.heartbeat_timeout = float(heartbeat_timeout)
        self.inbound_queue_limit = _bounded_limit(inbound_queue_limit, "inbound_queue_limit")
        self.outbound_queue_limit = _bounded_limit(outbound_queue_limit, "outbound_queue_limit")
        self._lock = threading.RLock()
        self._registrations: dict[str, WorkerRegistration] = {}
        self._grants: dict[tuple[str, str], RuntimeBootstrapGrant] = {}

    @staticmethod
    def validate_identity(identity: RuntimeIdentity | Mapping[str, Any]) -> RuntimeIdentity:
        value = _coerce_identity(identity)
        _validate_identity(value)
        return value

    @staticmethod
    def validate_capabilities(
        capabilities: RuntimeCapabilities | Mapping[str, Any],
    ) -> RuntimeCapabilities:
        value = _coerce_capabilities(capabilities)
        _capability_values_are_strict(value)
        return value

    def bootstrap(
        self,
        *,
        identity: RuntimeIdentity | Mapping[str, Any],
        capabilities: RuntimeCapabilities | Mapping[str, Any],
    ) -> RuntimeBootstrapGrant:
        """Issue/reuse a process-scoped token for a validated worker identity."""

        runtime = self.validate_identity(identity)
        negotiated = self.validate_capabilities(capabilities)
        key = _identity_key(runtime)
        with self._lock:
            existing = self._grants.get(key)
            if existing is not None:
                if existing.identity != runtime or existing.capabilities != negotiated:
                    raise WorkerIdentityConflict("runtime bootstrap identity conflict")
                return existing

            current = self._registrations.get(runtime.instance_id)
            if current is not None:
                self._deactivate_locked(current, revoke_token=True)
            for old_key, old_grant in list(self._grants.items()):
                if old_key[0] == runtime.instance_id:
                    self.token_authority.revoke(
                        runtime_instance_id=old_grant.identity.instance_id,
                        process_binding_id=old_grant.identity.process_binding_id,
                    )
                    self._grants.pop(old_key, None)

            issued = self.token_authority.issue(
                runtime_instance_id=runtime.instance_id,
                process_binding_id=runtime.process_binding_id,
            )
            grant = RuntimeBootstrapGrant(
                identity=runtime,
                capabilities=negotiated,
                token=issued,
            )
            self._grants[key] = grant
            return grant

    def verify_token(self, identity: RuntimeIdentity | Mapping[str, Any], token: str) -> None:
        runtime = self.validate_identity(identity)
        if not isinstance(token, str) or not token:
            raise WorkerTokenError("worker authentication failed")
        try:
            self.token_authority.verify(
                runtime_instance_id=runtime.instance_id,
                process_binding_id=runtime.process_binding_id,
                token=token,
            )
        except ProtocolError as exc:
            raise WorkerTokenError("worker authentication failed") from exc

    def register(
        self,
        *,
        identity: RuntimeIdentity | Mapping[str, Any],
        capabilities: RuntimeCapabilities | Mapping[str, Any],
        token: str,
        connection_id: str,
        close_callback: Callable[[WorkerConnection], Any] | None = None,
    ) -> WorkerRegistration:
        runtime = self.validate_identity(identity)
        negotiated = self.validate_capabilities(capabilities)
        if not str(connection_id).strip():
            raise WorkerIdentityConflict("connection identity is required")
        key = _identity_key(runtime)
        with self._lock:
            # Keep token verification and the single-live-connection decision
            # under one registry lock. Otherwise an old binding could verify
            # just before rotation and replace the newer binding afterward.
            self.verify_token(runtime, token)
            grant = self._grants.get(key)
            if grant is None:
                raise WorkerTokenError("worker bootstrap grant is missing")
            if grant.identity != runtime or grant.capabilities != negotiated:
                raise WorkerIdentityConflict("runtime capability negotiation conflict")

            current = self._registrations.get(runtime.instance_id)
            if current is not None and current.active:
                if current.identity.process_binding_id == runtime.process_binding_id:
                    raise WorkerIdentityConflict("runtime instance already has an active connection")
                self._deactivate_locked(current, revoke_token=True)

            now = self.clock()
            connection = WorkerConnection(
                connection_id=str(connection_id),
                inbound=BoundedFrameQueue(self.inbound_queue_limit, direction="inbound"),
                outbound=BoundedFrameQueue(self.outbound_queue_limit, direction="outbound"),
            )
            if close_callback is not None:
                # The callback is intentionally invoked only on a replacement;
                # it receives the opaque connection object, never a token.
                connection.close_callback = close_callback
            registration = WorkerRegistration(
                identity=runtime,
                capabilities=negotiated,
                connection=connection,
                registered_at=now,
                last_heartbeat_at=now,
            )
            self._registrations[runtime.instance_id] = registration
            return registration

    def get(self, runtime_instance_id: str) -> WorkerRegistration | None:
        with self._lock:
            return self._registrations.get(str(runtime_instance_id))

    def readiness(self) -> dict[str, object]:
        """Return non-secret readiness facts for the Electron health probe."""

        self.cleanup_stale()
        with self._lock:
            active = [
                registration
                for registration in self._registrations.values()
                if registration.active
            ]
            schedulable = [registration for registration in active if registration.schedulable]
            return {
                "ready": bool(schedulable),
                "active_workers": len(active),
                "schedulable_workers": len(schedulable),
                "protocol_version": "agent.pi.runtime.v1",
                "runtime_name": "pi",
                "tool_execution": "sequential",
            }

    def require(self, runtime_instance_id: str) -> WorkerRegistration:
        self.cleanup_stale()
        registration = self.get(runtime_instance_id)
        if registration is None or not registration.active or not registration.schedulable:
            raise WorkerNotReadyError("Pi worker is not schedulable")
        return registration

    def require_any(self) -> WorkerRegistration:
        """Select the sole live worker, failing closed on ambiguity."""

        self.cleanup_stale()
        with self._lock:
            candidates = [
                registration
                for registration in self._registrations.values()
                if registration.active and registration.schedulable
            ]
        if len(candidates) != 1:
            raise WorkerNotReadyError("Pi runtime requires exactly one schedulable worker")
        return candidates[0]

    def disconnect(self, runtime_instance_id: str, connection_id: str) -> bool:
        with self._lock:
            registration = self._registrations.get(str(runtime_instance_id))
            if registration is None or registration.connection_id != connection_id:
                return False
            registration.active = False
            registration.schedulable = False
            registration.connection.active = False
            self._registrations.pop(str(runtime_instance_id), None)
            return True

    def record_heartbeat(
        self,
        runtime_instance_id: str,
        *,
        sequence: int | None = None,
        process_binding_id: str | None = None,
    ) -> WorkerRegistration:
        del sequence  # Ordering belongs to the SQLite journal, not liveness.
        with self._lock:
            registration = self.require(runtime_instance_id)
            if (
                process_binding_id is not None
                and process_binding_id != registration.identity.process_binding_id
            ):
                raise WorkerIdentityConflict("heartbeat process binding conflict")
            registration.last_heartbeat_at = self.clock()
            registration.schedulable = True
            return registration

    def cleanup_stale(self) -> tuple[str, ...]:
        now = self.clock()
        stale: list[str] = []
        with self._lock:
            for instance_id, registration in list(self._registrations.items()):
                if now - registration.last_heartbeat_at <= self.heartbeat_timeout:
                    continue
                stale.append(instance_id)
                registration.schedulable = False
                # A stale socket is removed from the live index, but the
                # process binding grant survives so a network reconnect from
                # that same process can recover. A new process binding is the
                # explicit token-rotation boundary.
                self._deactivate_locked(registration, revoke_token=False)
        return tuple(stale)

    def enqueue_inbound(
        self,
        runtime_instance_id: str,
        raw: bytes | bytearray | memoryview,
        *,
        connection_id: str | None = None,
        deliver_to_application: bool = True,
    ) -> RuntimeFrame:
        try:
            frame = decode_frame(raw)
        except ProtocolError:
            raise
        self.reject_unimplemented_type(frame.type)
        if frame.type not in PI_TO_PYTHON_FRAME_TYPES:
            raise WorkerProtocolError("runtime frame direction is invalid")
        encoded = encode_frame(frame)
        # Decode after encoding as a defense against transport adapters that
        # accidentally bypass the strict codec at either side.
        decoded = decode_frame(encoded)
        self.cleanup_stale()
        with self._lock:
            registration = self._registrations.get(str(runtime_instance_id))
            if registration is None or not registration.active or not registration.schedulable:
                raise WorkerNotReadyError("Pi worker is not schedulable")
            if connection_id is not None and registration.connection_id != connection_id:
                raise WorkerIdentityConflict("worker connection was replaced")
            if frame.type is FrameType.RUNTIME_HEARTBEAT:
                heartbeat = decoded.payload.heartbeat
                if heartbeat.runtime_instance_id != registration.identity.instance_id:
                    raise WorkerProtocolError("heartbeat runtime identity conflict")
                registration.last_heartbeat_at = self.clock()
                registration.schedulable = True
                # Liveness heartbeats are consumed by the registry itself; they
                # must not fill the application event queue while no turn
                # executor is present in Task 3B.
                return decoded
            if deliver_to_application:
                registration.connection.put_inbound(encoded)
        return decoded

    def enqueue_outbound(self, runtime_instance_id: str, frame: RuntimeFrame) -> RuntimeFrame:
        self.reject_unimplemented_type(frame.type)
        if frame.type not in PYTHON_TO_PI_FRAME_TYPES:
            raise WorkerProtocolError("runtime frame direction is invalid")
        if frame.type in RUNTIME_COMMAND_TYPES:
            self._require_journal_fact(frame)
        encoded = encode_frame(frame)
        decoded = decode_frame(encoded)
        self.cleanup_stale()
        with self._lock:
            registration = self._registrations.get(str(runtime_instance_id))
            if registration is None or not registration.active or not registration.schedulable:
                raise WorkerNotReadyError("Pi worker is not schedulable")
            registration.connection.put_outbound(encoded)
        return decoded

    def send_command(self, runtime_instance_id: str, frame: RuntimeFrame) -> RuntimeFrame:
        if frame.type not in RUNTIME_COMMAND_TYPES:
            raise WorkerProtocolError("outbound transport command has an invalid frame type")
        self.reject_unimplemented_type(frame.type)
        self._require_journal_fact(frame)
        return self.enqueue_outbound(runtime_instance_id, frame)

    def pop_outbound(self, runtime_instance_id: str, timeout: float | None = None) -> bytes:
        return self.require(runtime_instance_id).connection.pop_outbound(timeout)

    def pop_inbound(self, runtime_instance_id: str, timeout: float | None = None) -> bytes:
        return self.require(runtime_instance_id).connection.pop_inbound(timeout)

    @staticmethod
    def reject_unimplemented_type(frame_type: FrameType | str) -> None:
        try:
            normalized = frame_type if isinstance(frame_type, FrameType) else FrameType(frame_type)
        except ValueError as exc:
            raise WorkerProtocolError("unknown runtime frame type") from exc
        if normalized in UNIMPLEMENTED_FRAME_TYPES:
            raise WorkerNotReadyError("runtime frame is not implemented")

    def _require_journal_fact(self, frame: RuntimeFrame) -> None:
        repository = self.repository
        if repository is None:
            raise JournalAuthorityError("runtime command requires the Task 2 SQLite journal")
        journal = repository.get_journal_event(frame.session_id, frame.frame_id)
        if (
            journal is None
            or journal.get("session_id") != frame.session_id
            or journal.get("frame_id") != frame.frame_id
            or journal.get("operation_id") != frame.operation_id
            or journal.get("event_type") != "runtime.command.accepted"
        ):
            raise JournalAuthorityError("runtime command is missing its committed journal fact")
        payload = journal.get("payload")
        if not isinstance(payload, Mapping) or payload.get("operation_type") != frame.type.value:
            raise JournalAuthorityError("runtime command journal fact has the wrong operation type")
        operation = repository.get_operation(frame.session_id, frame.operation_id)
        if (
            operation is None
            or operation.get("frame_id") != frame.frame_id
            or operation.get("operation_type") != frame.type.value
            or operation.get("status") != "accepted"
        ):
            raise JournalAuthorityError("runtime command operation is not durably accepted")

    def _deactivate_locked(self, registration: WorkerRegistration, *, revoke_token: bool) -> None:
        registration.active = False
        registration.schedulable = False
        registration.connection.request_close(
            code=WORKER_REPLACED_CLOSE_CODE,
            reason="worker connection replaced",
        )
        callback = getattr(registration.connection, "close_callback", None)
        if callback is not None:
            try:
                result = callback(registration.connection)
                if asyncio.iscoroutine(result):
                    try:
                        asyncio.get_running_loop().create_task(result)
                    except RuntimeError:
                        result.close()
            except Exception:
                # A stale socket is already unschedulable; cleanup must not
                # make a replacement fail because a close callback misbehaved.
                pass
        if self._registrations.get(registration.identity.instance_id) is registration:
            self._registrations.pop(registration.identity.instance_id, None)
        if revoke_token:
            self.token_authority.revoke(
                runtime_instance_id=registration.identity.instance_id,
                process_binding_id=registration.identity.process_binding_id,
            )
            self._grants.pop(_identity_key(registration.identity), None)

    def shutdown(self) -> None:
        with self._lock:
            for registration in list(self._registrations.values()):
                self._deactivate_locked(registration, revoke_token=True)
            self._registrations.clear()
            for grant in list(self._grants.values()):
                self.token_authority.revoke(
                    runtime_instance_id=grant.identity.instance_id,
                    process_binding_id=grant.identity.process_binding_id,
                )
            self._grants.clear()


__all__ = [
    "DEFAULT_HEARTBEAT_TIMEOUT",
    "DEFAULT_INBOUND_QUEUE_LIMIT",
    "DEFAULT_OUTBOUND_QUEUE_LIMIT",
    "FRAME_TYPES",
    "JournalAuthorityError",
    "MAX_QUEUE_LIMIT",
    "PI_RUNTIME_VERSION",
    "PI_TO_PYTHON_FRAME_TYPES",
    "PYTHON_TO_PI_FRAME_TYPES",
    "RUNTIME_COMMAND_TYPES",
    "UNIMPLEMENTED_FRAME_TYPES",
    "WorkerBackpressureError",
    "WorkerConnection",
    "WorkerIdentityConflict",
    "WorkerNotReadyError",
    "WorkerProtocolError",
    "WorkerRegistry",
    "WorkerRegistryError",
    "WorkerRegistration",
    "WorkerTokenError",
    "RuntimeBootstrapGrant",
]
