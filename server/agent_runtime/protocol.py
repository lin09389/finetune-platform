"""Wire protocol for ``agent.pi.runtime.v1`` and in-process runtime token authority.

Python is the sole issuer/verifier of process-scoped runtime tokens. Tokens must
never enter public frames, domain DTOs, snapshots, logs, or repr output.
"""

from __future__ import annotations

import json
import secrets
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)

from .contracts import (
    FORBIDDEN_SECRET_FIELD_NAMES,
    MAX_SAFE_WIRE_INTEGER,
    SCHEMA_VERSION,
    ApprovalResolutionRef,
    CancellationRequest,
    CanonicalToolInvocation,
    CanonicalToolResult,
    CompactionCommand,
    FollowUpCommand,
    FrozenJsonObject,
    Heartbeat,
    ModelCompletion,
    ModelError,
    ModelRequest,
    ModelStreamDelta,
    NavigateTreeCommand,
    NonEmptyId,
    NonNegativeSequence,
    PiSessionStateEvent,
    PlatformSessionState,
    ResultRef,
    RuntimeAcknowledgement,
    RuntimeDomainModel,
    RuntimeRestoreState,
    SnapshotCandidate,
    SteeringCommand,
    TurnRequest,
    UtcDateTime,
    thaw_json,
)

MAX_CONTROL_FRAME_BYTES: Final[int] = 1_048_576

# Protocol-owned DTO object keys that must carry an explicit contract_kind on the wire.
_WIRE_DTO_KEYS_REQUIRING_CONTRACT_KIND: Final[frozenset[str]] = frozenset(
    {
        "turn",
        "cancel",
        "steering",
        "followup",
        "navigate",
        "compact",
        "resolution",
        "delta",
        "completion",
        "error",
        "result",
        "ack",
        "request",
        "invocation",
        "snapshot",
        "session_state",
        "heartbeat",
    }
)

# Opaque JSON bags owned by tools/models — correlation must not recurse into them.
OPAQUE_CORRELATION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "arguments",
        "output",
        "messages",
        "tools",
        "usage",
        "assistant_message",
        "restore_state",
        "session_state",
    }
)


class ProtocolError(ValueError):
    """Fail-closed protocol boundary error without secret leakage."""


class FrameType(StrEnum):
    RUNTIME_START_TURN = "runtime.start_turn"
    RUNTIME_CANCEL = "runtime.cancel"
    RUNTIME_ENQUEUE_STEERING = "runtime.enqueue_steering"
    RUNTIME_ENQUEUE_FOLLOWUP = "runtime.enqueue_followup"
    RUNTIME_NAVIGATE_TREE = "runtime.navigate_tree"
    RUNTIME_COMPACT = "runtime.compact"
    RUNTIME_RESOLVE_APPROVAL = "runtime.resolve_approval"
    RUNTIME_RESTORE = "runtime.restore"
    RUNTIME_CLOSE_SESSION = "runtime.close_session"
    MODEL_GRANT = "model.grant"
    MODEL_DELTA = "model.delta"
    MODEL_COMPLETION = "model.completion"
    MODEL_ERROR = "model.error"
    TOOL_RESULT = "tool.result"
    TOOL_ERROR = "tool.error"
    RUNTIME_ACK = "runtime.ack"
    MODEL_SAMPLE = "model.sample"
    TOOL_INVOKE = "tool.invoke"
    RUNTIME_SNAPSHOT_CANDIDATE = "runtime.snapshot_candidate"
    RUNTIME_SESSION_STATE = "runtime.session_state"
    RUNTIME_HEARTBEAT = "runtime.heartbeat"
    TURN_STARTED = "turn.started"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    MESSAGE_STARTED = "message.started"
    MESSAGE_COMPLETED = "message.completed"
    ASSISTANT_TEXT_DELTA = "assistant.text.delta"
    ASSISTANT_MESSAGE_COMPLETED = "assistant.message.completed"
    TOOL_STARTED = "tool.started"
    TOOL_COMPLETED = "tool.completed"
    QUEUE_ACCEPTED = "queue.accepted"
    QUEUE_CONSUMED = "queue.consumed"


FRAME_TYPES: Final[frozenset[str]] = frozenset(item.value for item in FrameType)


class _FrameBase(RuntimeDomainModel):
    schema_version: Literal["agent.pi.runtime.v1"] = SCHEMA_VERSION
    frame_id: NonEmptyId
    correlation_id: NonEmptyId
    session_id: NonEmptyId
    operation_id: NonEmptyId
    sequence: NonNegativeSequence
    sent_at: UtcDateTime


class StartTurnPayload(RuntimeDomainModel):
    turn: TurnRequest


class CancelPayload(RuntimeDomainModel):
    cancel: CancellationRequest


class EnqueueSteeringPayload(RuntimeDomainModel):
    steering: SteeringCommand


class EnqueueFollowupPayload(RuntimeDomainModel):
    followup: FollowUpCommand


class NavigateTreePayload(RuntimeDomainModel):
    navigate: NavigateTreeCommand


class CompactPayload(RuntimeDomainModel):
    compact: CompactionCommand


class ResolveApprovalPayload(RuntimeDomainModel):
    resolution: ApprovalResolutionRef


class RestorePayload(RuntimeDomainModel):
    restore_sequence: NonNegativeSequence
    snapshot_ref: ResultRef | None = None
    pending_invocation_id: NonEmptyId | None = None
    restore_state: RuntimeRestoreState | None = None
    session_state: PlatformSessionState | None = None
    source_operation_id: NonEmptyId | None = None
    # Private Python -> Worker adapter facts.  This field is intentionally
    # attached only to the authenticated restore frame; the recovery
    # coordinator persists a safe payload without resource roots.
    adapter_facts: FrozenJsonObject | None = None

    @field_serializer("adapter_facts")
    def serialize_adapter_facts(self, value: FrozenJsonObject | None) -> Any:
        return thaw_json(value) if value is not None else None

    @model_validator(mode="after")
    def validate_restore_correlation(self) -> RestorePayload:
        if self.restore_state is not None:
            invocation_id = self.restore_state.pending_invocation.invocation_id
            if self.pending_invocation_id != invocation_id:
                raise ValueError("restore pending invocation correlation mismatch")
        if self.session_state is not None:
            if not self.session_state.session_id or not self.session_state.operation_id:
                raise ValueError("restore session-state correlation is incomplete")
            if self.source_operation_id is not None and self.source_operation_id != self.session_state.operation_id:
                raise ValueError("restore source operation correlation mismatch")
        return self


class CloseSessionPayload(RuntimeDomainModel):
    reason: Annotated[str, Field(min_length=1, max_length=200)]


class ModelDeltaPayload(RuntimeDomainModel):
    delta: ModelStreamDelta


class ModelCompletionPayload(RuntimeDomainModel):
    completion: ModelCompletion


class ModelErrorPayload(RuntimeDomainModel):
    error: ModelError


class ToolResultPayload(RuntimeDomainModel):
    result: CanonicalToolResult


class ToolErrorPayload(RuntimeDomainModel):
    result: CanonicalToolResult

    @model_validator(mode="after")
    def require_error_status(self) -> ToolErrorPayload:
        if self.result.status == "success":
            raise ValueError("tool.error frames require a non-success result")
        return self


class RuntimeAckPayload(RuntimeDomainModel):
    ack: RuntimeAcknowledgement


class ModelSamplePayload(RuntimeDomainModel):
    request: ModelRequest


class ToolInvokePayload(RuntimeDomainModel):
    invocation: CanonicalToolInvocation


class SnapshotCandidatePayload(RuntimeDomainModel):
    snapshot: SnapshotCandidate


class SessionStatePayload(RuntimeDomainModel):
    session_state: PiSessionStateEvent


def _coerce_input_modalities(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(value)
    return value


class ModelGrantData(BaseModel):
    """Python-issued provider credential for the native Pi model runtime.

    The single narrow exemption to the secret-free runtime contract
    (Task 16F): this is the only DTO on the transport allowed to carry an
    ``api_key``, so it is a plain BaseModel rather than a RuntimeDomainModel
    (whose validator rejects credential keys on every other payload). The
    grant is never journaled, never replayed from the outbox, and never
    surfaces in public frames or diagnostics.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        str_strip_whitespace=False,
    )

    session_id: NonEmptyId
    provider_id: NonEmptyId
    model_id: NonEmptyId
    api: Literal["openai-completions", "anthropic-messages"]
    # Optional: a provider id known to the worker's builtin catalog falls
    # back to its canonical endpoint; custom providers must send one.
    # The field is nullable but still required on the wire so Python matches
    # the TypeScript exact-key guard (builtin providers use an explicit null).
    base_url: Annotated[str | None, Field(min_length=8, max_length=2048)]
    api_key: Annotated[str, Field(min_length=1, max_length=4096)]
    name: NonEmptyId
    reasoning: bool
    input: Annotated[
        tuple[Literal["text", "image"], ...],
        BeforeValidator(_coerce_input_modalities),
        Field(min_length=1),
    ]
    context_window: Annotated[int, Field(ge=1, le=MAX_SAFE_WIRE_INTEGER)]
    max_tokens: Annotated[int, Field(ge=1, le=MAX_SAFE_WIRE_INTEGER)]

    @field_validator("base_url")
    @classmethod
    def require_http_base_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("model grant base_url must be an http(s) URL")
        return value

    @model_validator(mode="after")
    def require_consistent_token_budget(self) -> ModelGrantData:
        if self.max_tokens > self.context_window:
            raise ValueError("model grant max_tokens must fit within context_window")
        return self


class ModelGrantPayload(BaseModel):
    """Single-field envelope so the credential sits in exactly one position."""

    model_config = ModelGrantData.model_config

    grant: ModelGrantData


class HeartbeatPayload(RuntimeDomainModel):
    heartbeat: Heartbeat


class LifecyclePayload(RuntimeDomainModel):
    turn_id: NonEmptyId | None = None
    message_id: NonEmptyId | None = None
    tool_call_id: NonEmptyId | None = None
    queue_entry_id: NonEmptyId | None = None
    command_id: NonEmptyId | None = None
    idempotency_key: NonEmptyId | None = None
    kind: Literal["steering", "followup"] | None = None
    state: Literal["accepted", "consumed", "cancelled"] | None = None
    detail: Annotated[str, Field(max_length=10_000)] | None = None
    final_message_id: NonEmptyId | None = None

    @model_validator(mode="after")
    def require_one_lifecycle_id(self) -> LifecyclePayload:
        if not any((self.turn_id, self.message_id, self.tool_call_id, self.queue_entry_id)):
            raise ValueError("lifecycle payload requires turn_id, message_id, tool_call_id, or queue_entry_id")
        return self


class StartTurnFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_START_TURN] = FrameType.RUNTIME_START_TURN
    payload: StartTurnPayload


class CancelFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_CANCEL] = FrameType.RUNTIME_CANCEL
    payload: CancelPayload


class EnqueueSteeringFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_ENQUEUE_STEERING] = FrameType.RUNTIME_ENQUEUE_STEERING
    payload: EnqueueSteeringPayload


class EnqueueFollowupFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_ENQUEUE_FOLLOWUP] = FrameType.RUNTIME_ENQUEUE_FOLLOWUP
    payload: EnqueueFollowupPayload


class NavigateTreeFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_NAVIGATE_TREE] = FrameType.RUNTIME_NAVIGATE_TREE
    payload: NavigateTreePayload


class CompactFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_COMPACT] = FrameType.RUNTIME_COMPACT
    payload: CompactPayload


class ResolveApprovalFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_RESOLVE_APPROVAL] = FrameType.RUNTIME_RESOLVE_APPROVAL
    payload: ResolveApprovalPayload


class RestoreFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_RESTORE] = FrameType.RUNTIME_RESTORE
    payload: RestorePayload

    @model_validator(mode="after")
    def validate_restore_session(self) -> RestoreFrame:
        state = self.payload.restore_state
        if state is not None and state.pending_invocation.session_id != self.session_id:
            raise ValueError("restore session correlation mismatch")
        session_state = self.payload.session_state
        if session_state is not None and session_state.session_id != self.session_id:
            raise ValueError("restore session-state correlation mismatch")
        if session_state is not None and session_state.operation_id != self.operation_id:
            source_operation_id = self.payload.source_operation_id
            if source_operation_id is None or source_operation_id != session_state.operation_id:
                raise ValueError("restore session-state operation correlation mismatch")
        return self


class CloseSessionFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_CLOSE_SESSION] = FrameType.RUNTIME_CLOSE_SESSION
    payload: CloseSessionPayload


class ModelGrantFrame(_FrameBase):
    type: Literal[FrameType.MODEL_GRANT] = FrameType.MODEL_GRANT
    payload: ModelGrantPayload


class ModelDeltaFrame(_FrameBase):
    type: Literal[FrameType.MODEL_DELTA] = FrameType.MODEL_DELTA
    payload: ModelDeltaPayload


class ModelCompletionFrame(_FrameBase):
    type: Literal[FrameType.MODEL_COMPLETION] = FrameType.MODEL_COMPLETION
    payload: ModelCompletionPayload


class ModelErrorFrame(_FrameBase):
    type: Literal[FrameType.MODEL_ERROR] = FrameType.MODEL_ERROR
    payload: ModelErrorPayload


class ToolResultFrame(_FrameBase):
    type: Literal[FrameType.TOOL_RESULT] = FrameType.TOOL_RESULT
    payload: ToolResultPayload


class ToolErrorFrame(_FrameBase):
    type: Literal[FrameType.TOOL_ERROR] = FrameType.TOOL_ERROR
    payload: ToolErrorPayload


class RuntimeAckFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_ACK] = FrameType.RUNTIME_ACK
    payload: RuntimeAckPayload


class ModelSampleFrame(_FrameBase):
    type: Literal[FrameType.MODEL_SAMPLE] = FrameType.MODEL_SAMPLE
    payload: ModelSamplePayload


class ToolInvokeFrame(_FrameBase):
    type: Literal[FrameType.TOOL_INVOKE] = FrameType.TOOL_INVOKE
    payload: ToolInvokePayload


class SnapshotCandidateFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_SNAPSHOT_CANDIDATE] = FrameType.RUNTIME_SNAPSHOT_CANDIDATE
    payload: SnapshotCandidatePayload


class SessionStateFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_SESSION_STATE] = FrameType.RUNTIME_SESSION_STATE
    payload: SessionStatePayload

    @model_validator(mode="after")
    def validate_session_state_correlation(self) -> SessionStateFrame:
        state = self.payload.session_state
        if state.session_id != self.session_id or state.operation_id != self.operation_id:
            raise ValueError("session-state correlation mismatch")
        return self


class HeartbeatFrame(_FrameBase):
    type: Literal[FrameType.RUNTIME_HEARTBEAT] = FrameType.RUNTIME_HEARTBEAT
    payload: HeartbeatPayload


class TurnStartedFrame(_FrameBase):
    type: Literal[FrameType.TURN_STARTED] = FrameType.TURN_STARTED
    payload: LifecyclePayload


class TurnCompletedFrame(_FrameBase):
    type: Literal[FrameType.TURN_COMPLETED] = FrameType.TURN_COMPLETED
    payload: LifecyclePayload


class TurnFailedFrame(_FrameBase):
    type: Literal[FrameType.TURN_FAILED] = FrameType.TURN_FAILED
    payload: LifecyclePayload


class MessageStartedFrame(_FrameBase):
    type: Literal[FrameType.MESSAGE_STARTED] = FrameType.MESSAGE_STARTED
    payload: LifecyclePayload


class MessageCompletedFrame(_FrameBase):
    type: Literal[FrameType.MESSAGE_COMPLETED] = FrameType.MESSAGE_COMPLETED
    payload: LifecyclePayload


class AssistantTextDeltaPayload(RuntimeDomainModel):
    turn_id: NonEmptyId
    message_id: NonEmptyId
    chunk_index: NonNegativeSequence
    text: Annotated[str, Field(min_length=1, max_length=10_000)]


class AssistantMessageCompletedPayload(RuntimeDomainModel):
    turn_id: NonEmptyId
    message_id: NonEmptyId
    chunk_count: NonNegativeSequence


class AssistantTextDeltaFrame(_FrameBase):
    type: Literal[FrameType.ASSISTANT_TEXT_DELTA] = FrameType.ASSISTANT_TEXT_DELTA
    payload: AssistantTextDeltaPayload


class AssistantMessageCompletedFrame(_FrameBase):
    type: Literal[FrameType.ASSISTANT_MESSAGE_COMPLETED] = FrameType.ASSISTANT_MESSAGE_COMPLETED
    payload: AssistantMessageCompletedPayload


class ToolStartedFrame(_FrameBase):
    type: Literal[FrameType.TOOL_STARTED] = FrameType.TOOL_STARTED
    payload: LifecyclePayload


class ToolCompletedFrame(_FrameBase):
    type: Literal[FrameType.TOOL_COMPLETED] = FrameType.TOOL_COMPLETED
    payload: LifecyclePayload


class QueueAcceptedFrame(_FrameBase):
    type: Literal[FrameType.QUEUE_ACCEPTED] = FrameType.QUEUE_ACCEPTED
    payload: LifecyclePayload


class QueueConsumedFrame(_FrameBase):
    type: Literal[FrameType.QUEUE_CONSUMED] = FrameType.QUEUE_CONSUMED
    payload: LifecyclePayload


RuntimeFrame = Annotated[
    StartTurnFrame
    | CancelFrame
    | EnqueueSteeringFrame
    | EnqueueFollowupFrame
    | NavigateTreeFrame
    | CompactFrame
    | ResolveApprovalFrame
    | RestoreFrame
    | CloseSessionFrame
    | ModelGrantFrame
    | ModelDeltaFrame
    | ModelCompletionFrame
    | ModelErrorFrame
    | ToolResultFrame
    | ToolErrorFrame
    | RuntimeAckFrame
    | ModelSampleFrame
    | ToolInvokeFrame
    | SnapshotCandidateFrame
    | SessionStateFrame
    | HeartbeatFrame
    | TurnStartedFrame
    | TurnCompletedFrame
    | TurnFailedFrame
    | MessageStartedFrame
    | MessageCompletedFrame
    | AssistantTextDeltaFrame
    | AssistantMessageCompletedFrame
    | ToolStartedFrame
    | ToolCompletedFrame
    | QueueAcceptedFrame
    | QueueConsumedFrame,
    Field(discriminator="type"),
]

_FRAME_ADAPTER: Final[TypeAdapter[RuntimeFrame]] = TypeAdapter(RuntimeFrame)


def _normalize_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _normalize_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_json(item) for item in value]
    return value


def encode_frame(frame: RuntimeFrame) -> bytes:
    """Encode a validated frame to deterministic UTF-8 JSON bytes."""

    assert_envelope_correlation(frame)
    payload = _normalize_json(json.loads(frame.model_dump_json()))
    if frame.type is FrameType.MODEL_GRANT:
        # The grant is the single narrow exemption to the secret-free wire
        # invariant; the shape check keeps its credential in exactly one field.
        _assert_model_grant_payload_shape(payload.get("payload"))
    else:
        _assert_no_forbidden_secret_fields(payload)
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    raw = text.encode("utf-8")
    if len(raw) > MAX_CONTROL_FRAME_BYTES:
        raise ProtocolError("encoded control frame exceeds 1 MiB")
    return raw


def decode_frame(raw: bytes | bytearray | memoryview) -> RuntimeFrame:
    """Decode a control frame. Size is checked before JSON parsing."""

    if not isinstance(raw, bytes | bytearray | memoryview):
        raise ProtocolError("frame must be bytes")
    data = bytes(raw)
    if len(data) > MAX_CONTROL_FRAME_BYTES:
        raise ProtocolError("control frame exceeds 1 MiB before JSON decode")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("control frame is not valid UTF-8") from exc
    try:
        parsed = json.loads(text, parse_constant=_reject_nonstandard_json_constant)
    except json.JSONDecodeError as exc:
        raise ProtocolError("control frame is not valid JSON") from exc
    except ProtocolError:
        raise
    if not isinstance(parsed, dict):
        raise ProtocolError("control frame must be a JSON object")
    schema_version = parsed.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise ProtocolError(f"unknown schema_version: {schema_version!r}")
    frame_type = parsed.get("type")
    if not isinstance(frame_type, str) or frame_type not in FRAME_TYPES:
        raise ProtocolError(f"unknown frame type: {frame_type!r}")
    assert_wire_required_fields(parsed)
    try:
        frame = _FRAME_ADAPTER.validate_python(parsed)
    except ValidationError as exc:
        raise ProtocolError(_safe_validation_message(exc)) from exc
    assert_envelope_correlation(frame)
    return frame


def _reject_nonstandard_json_constant(value: str) -> None:
    raise ProtocolError(f"non-standard JSON constant rejected: {value}")


def _safe_validation_message(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(item) for item in error.get("loc", ()))
        msg = str(error.get("msg", "invalid"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "invalid frame"


def _assert_no_forbidden_secret_fields(value: Any, *, path: str = "$") -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in FORBIDDEN_SECRET_FIELD_NAMES:
                raise ProtocolError(f"secret-bearing field {key!r} is forbidden at {path}")
            _assert_no_forbidden_secret_fields(nested, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _assert_no_forbidden_secret_fields(nested, path=f"{path}[{index}]")


_MODEL_GRANT_SHAPE_KEYS: Final[frozenset[str]] = frozenset(ModelGrantData.model_fields)


def _assert_model_grant_payload_shape(payload: Any) -> None:
    """Encode-time guard: the credential key appears in exactly one position."""

    if not isinstance(payload, dict) or set(payload) != {"grant"}:
        raise ProtocolError("model.grant payload must contain exactly the grant object")
    grant = payload["grant"]
    if not isinstance(grant, dict) or set(grant) != _MODEL_GRANT_SHAPE_KEYS:
        raise ProtocolError("model.grant payload shape is invalid")


def assert_wire_required_fields(parsed: dict[str, Any]) -> None:
    """Reject wire frames that omit fields TS treats as required (no Python defaults)."""

    payload = parsed.get("payload")
    if not isinstance(payload, dict):
        raise ProtocolError("payload must be an object")
    if parsed.get("type") == FrameType.RUNTIME_CLOSE_SESSION.value and "reason" not in payload:
        raise ProtocolError("payload.reason is required")
    for key in _WIRE_DTO_KEYS_REQUIRING_CONTRACT_KIND:
        nested = payload.get(key)
        if isinstance(nested, dict) and "contract_kind" not in nested:
            raise ProtocolError(f"payload.{key}.contract_kind is required")


def assert_envelope_correlation(frame: RuntimeFrame) -> None:
    """Ensure protocol-owned session/operation IDs match the envelope (fail closed)."""

    payload = frame.payload.model_dump(mode="python")
    _correlate_ids(
        payload,
        session_id=frame.session_id,
        operation_id=frame.operation_id,
        path="payload",
    )


def _correlate_ids(value: Any, *, session_id: str, operation_id: str, path: str) -> None:
    if isinstance(value, dict):
        nested_session = value.get("session_id")
        if nested_session is not None and nested_session != session_id:
            raise ProtocolError(f"{path}.session_id does not match envelope.session_id")
        nested_operation = value.get("operation_id")
        if nested_operation is not None and nested_operation != operation_id:
            raise ProtocolError(f"{path}.operation_id does not match envelope.operation_id")
        for key, nested in value.items():
            if key in OPAQUE_CORRELATION_KEYS:
                continue
            _correlate_ids(nested, session_id=session_id, operation_id=operation_id, path=f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for index, nested in enumerate(value):
            _correlate_ids(nested, session_id=session_id, operation_id=operation_id, path=f"{path}[{index}]")


class IssuedRuntimeToken:
    """Opaque in-memory token handle. Value is never part of public protocol DTOs."""

    __slots__ = ("_value", "runtime_instance_id", "process_binding_id")

    def __init__(self, *, runtime_instance_id: str, process_binding_id: str, value: str) -> None:
        self.runtime_instance_id = runtime_instance_id
        self.process_binding_id = process_binding_id
        self._value = value

    def reveal(self) -> str:
        """Return the raw token for process-local handoff only."""

        return self._value

    def __repr__(self) -> str:
        return (
            "IssuedRuntimeToken("
            f"runtime_instance_id={self.runtime_instance_id!r}, "
            f"process_binding_id={self.process_binding_id!r}, "
            "value=<redacted>)"
        )

    def __str__(self) -> str:
        return self.__repr__()


class RuntimeTokenAuthority:
    """Process-local issuer/verifier for runtime worker tokens."""

    __slots__ = ("_tokens",)

    def __init__(self) -> None:
        self._tokens: dict[tuple[str, str], str] = {}

    def issue(self, *, runtime_instance_id: str, process_binding_id: str) -> IssuedRuntimeToken:
        if not runtime_instance_id or not process_binding_id:
            raise ProtocolError("runtime instance and process binding are required")
        value = secrets.token_urlsafe(32)
        self._tokens[(runtime_instance_id, process_binding_id)] = value
        return IssuedRuntimeToken(
            runtime_instance_id=runtime_instance_id,
            process_binding_id=process_binding_id,
            value=value,
        )

    def verify(
        self,
        *,
        runtime_instance_id: str,
        process_binding_id: str,
        token: str | IssuedRuntimeToken,
    ) -> None:
        expected = self._tokens.get((runtime_instance_id, process_binding_id))
        provided = token.reveal() if isinstance(token, IssuedRuntimeToken) else token
        if expected is None or not secrets.compare_digest(expected, provided):
            raise ProtocolError("invalid runtime token for binding")

    def revoke(self, *, runtime_instance_id: str, process_binding_id: str) -> None:
        self._tokens.pop((runtime_instance_id, process_binding_id), None)

    def rotate(self, *, runtime_instance_id: str, process_binding_id: str) -> IssuedRuntimeToken:
        self.revoke(runtime_instance_id=runtime_instance_id, process_binding_id=process_binding_id)
        return self.issue(runtime_instance_id=runtime_instance_id, process_binding_id=process_binding_id)

    def __repr__(self) -> str:
        return f"RuntimeTokenAuthority(bindings={len(self._tokens)})"


def public_frame_field_names() -> frozenset[str]:
    """Envelope field names that may appear on the public wire."""

    return frozenset(
        {
            "schema_version",
            "frame_id",
            "correlation_id",
            "session_id",
            "operation_id",
            "sequence",
            "type",
            "sent_at",
            "payload",
        }
    )
