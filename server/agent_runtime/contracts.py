"""Provider-neutral, transport-neutral Agent Runtime domain contracts.

These DTOs describe the platform's runtime control-plane facts. They must not
import DeepAgents, LangGraph, FastAPI, Electron, or concrete model clients, and
they never carry provider secrets, runtime tokens, or executable callables.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic.functional_validators import BeforeValidator

SCHEMA_VERSION: Final[Literal["agent.pi.runtime.v1"]] = "agent.pi.runtime.v1"
MAX_INLINE_TEXT_BYTES: Final[int] = 65_536
TOOL_EXECUTION_MODE: Final[Literal["sequential"]] = "sequential"

_SECRET_FIELD_NAMES: Final[frozenset[str]] = frozenset(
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


def require_utc_timestamp(value: datetime) -> datetime:
    """Reject naive and non-UTC timestamps; return the UTC value unchanged."""

    if not isinstance(value, datetime):
        raise ValueError("timestamp must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be UTC")
    return value.astimezone(UTC)


def _parse_utc_timestamp(value: object) -> datetime:
    """Parse JSON/ISO timestamps while still rejecting naive and non-UTC values."""

    if isinstance(value, datetime):
        return require_utc_timestamp(value)
    if isinstance(value, str):
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("timestamp must be timezone-aware UTC") from exc
        return require_utc_timestamp(parsed)
    raise ValueError("timestamp must be timezone-aware UTC")


def _coerce_str_enum(enum_cls: type[StrEnum]):
    def _coerce(value: object) -> StrEnum:
        if isinstance(value, enum_cls):
            return value
        if isinstance(value, str):
            try:
                return enum_cls(value)
            except ValueError as exc:
                raise ValueError(f"invalid {enum_cls.__name__}: {value!r}") from exc
        raise ValueError(f"invalid {enum_cls.__name__}")

    return _coerce


def _coerce_tuple(value: object) -> tuple:
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    raise ValueError("expected a list or tuple")


def _freeze_json(value: JsonValue) -> JsonValue:
    if isinstance(value, Mapping):
        _reject_secret_keys(value)
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})  # type: ignore[return-value]
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)  # type: ignore[return-value]
    return value


def freeze_json_object(value: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    if not isinstance(value, Mapping):
        raise ValueError("expected a JSON object")
    return _freeze_json(dict(value))  # type: ignore[return-value]


def thaw_json(value: object) -> JsonValue:
    if isinstance(value, Mapping):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [thaw_json(item) for item in value]
    return value  # type: ignore[return-value]


def _prepare_json_object(value: object) -> dict[str, JsonValue]:
    if not isinstance(value, Mapping):
        raise ValueError("expected a JSON object")
    prepared = thaw_json(value)
    if not isinstance(prepared, dict):
        raise ValueError("expected a JSON object")
    return prepared


def jsonable(value: object) -> JsonValue:
    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(
            (jsonable(item) for item in value),
            key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
    return value  # type: ignore[return-value]


def _reject_secret_keys(value: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in value:
        normalized = str(key).lower().replace("-", "_")
        if normalized in _SECRET_FIELD_NAMES or any(part in normalized for part in ("api_key", "token", "secret", "password", "credential")):
            raise ValueError(f"secret-bearing field {key!r} is forbidden on runtime contracts")
    return value


FrozenJsonObject = Annotated[
    Mapping[str, JsonValue],
    BeforeValidator(_prepare_json_object),
    AfterValidator(freeze_json_object),
]


class RuntimeDomainModel(BaseModel):
    """Strict, frozen base for all runtime domain DTOs."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        str_strip_whitespace=False,
    )

    @model_validator(mode="before")
    @classmethod
    def reject_secret_keys(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            _reject_secret_keys(value)
        return value


UtcDateTime = Annotated[datetime, BeforeValidator(_parse_utc_timestamp)]
NonEmptyId = Annotated[str, Field(min_length=1, max_length=200)]
NonNegativeSequence = Annotated[int, Field(ge=0)]
PositiveAttempt = Annotated[int, Field(ge=1)]
JsonObjectTuple = Annotated[tuple[FrozenJsonObject, ...], BeforeValidator(_coerce_tuple)]


class ContractKind(StrEnum):
    """Top-level semantic role of a domain object."""

    COMMAND = "command"
    REQUEST = "request"
    EVENT = "event"
    ACKNOWLEDGEMENT = "acknowledgement"
    RESULT = "result"
    BINDING = "binding"
    REFERENCE = "reference"


class ToolExecutionMode(StrEnum):
    SEQUENTIAL = "sequential"


class TaskMode(StrEnum):
    BUILD = "build"


class ModelDeltaKind(StrEnum):
    TEXT = "text"
    TOOL_CALL_START = "tool_call_start"
    TOOL_CALL_DELTA = "tool_call_delta"
    TOOL_CALL_END = "tool_call_end"
    USAGE = "usage"


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class CancelReason(StrEnum):
    USER = "user"
    SYSTEM = "system"
    TIMEOUT = "timeout"
    SUPERSEDED = "superseded"


class ResultArtifactKind(StrEnum):
    TOOL_OUTPUT = "tool_output"
    MODEL_OUTPUT = "model_output"
    SNAPSHOT = "snapshot"


ResultArtifactKindValue = Annotated[ResultArtifactKind, BeforeValidator(_coerce_str_enum(ResultArtifactKind))]
ModelDeltaKindValue = Annotated[ModelDeltaKind, BeforeValidator(_coerce_str_enum(ModelDeltaKind))]
ApprovalDecisionValue = Annotated[ApprovalDecision, BeforeValidator(_coerce_str_enum(ApprovalDecision))]
CancelReasonValue = Annotated[CancelReason, BeforeValidator(_coerce_str_enum(CancelReason))]
TaskModeValue = Annotated[TaskMode, BeforeValidator(_coerce_str_enum(TaskMode))]
ToolExecutionModeValue = Annotated[ToolExecutionMode, BeforeValidator(_coerce_str_enum(ToolExecutionMode))]
ContractKindValue = Annotated[ContractKind, BeforeValidator(_coerce_str_enum(ContractKind))]


class ResultRef(RuntimeDomainModel):
    """Workspace-scoped opaque reference to a large result payload."""

    ref_id: NonEmptyId
    artifact_kind: ResultArtifactKindValue
    byte_length: int = Field(ge=0)
    content_type: Annotated[str, Field(min_length=1, max_length=200)]
    digest_sha256: Annotated[str, Field(min_length=64, max_length=64)] | None = None

    @field_validator("digest_sha256")
    @classmethod
    def validate_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(ch not in "0123456789abcdef" for ch in value):
            raise ValueError("digest_sha256 must be lowercase hex")
        return value


class RuntimeCapabilities(RuntimeDomainModel):
    protocol_version: Literal["agent.pi.runtime.v1"] = SCHEMA_VERSION
    tool_execution: Literal["sequential"] = TOOL_EXECUTION_MODE
    supports_steering: bool = True
    supports_followup: bool = True
    supports_approval_resume: bool = True
    supports_snapshots: bool = True


class RuntimeIdentity(RuntimeDomainModel):
    runtime_name: Literal["pi"] = "pi"
    runtime_version: Annotated[str, Field(min_length=1, max_length=100)]
    instance_id: NonEmptyId
    process_binding_id: NonEmptyId


class RuntimeBinding(RuntimeDomainModel):
    """Session-to-runtime binding. Negotiated capabilities only; never a permission source."""

    contract_kind: Literal[ContractKind.BINDING] = ContractKind.BINDING
    schema_version: Literal["agent.pi.runtime.v1"] = SCHEMA_VERSION
    binding_id: NonEmptyId
    session_id: NonEmptyId
    runtime: RuntimeIdentity
    task_mode: Literal[TaskMode.BUILD] = TaskMode.BUILD
    protocol_version: Literal["agent.pi.runtime.v1"] = SCHEMA_VERSION
    negotiated_capabilities: RuntimeCapabilities
    bound_at: UtcDateTime

    @model_validator(mode="after")
    def enforce_build_only_sequential(self) -> RuntimeBinding:
        if self.task_mode != TaskMode.BUILD:
            raise ValueError("runtime binding is build-only")
        if self.negotiated_capabilities.tool_execution != ToolExecutionMode.SEQUENTIAL:
            raise ValueError("tool execution mode must be sequential")
        if self.negotiated_capabilities.protocol_version != SCHEMA_VERSION:
            raise ValueError("protocol version mismatch")
        return self


class SequentialToolExecutionContract(RuntimeDomainModel):
    mode: Literal["sequential"] = TOOL_EXECUTION_MODE
    max_in_flight: Literal[1] = 1
    preserve_call_order: Literal[True] = True


class TurnRequest(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    operation_id: NonEmptyId
    turn_id: NonEmptyId
    session_id: NonEmptyId
    prompt_text: Annotated[str, Field(min_length=1, max_length=MAX_INLINE_TEXT_BYTES)]
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    attempt: PositiveAttempt = 1
    requested_at: UtcDateTime


class ModelRequest(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.REQUEST] = ContractKind.REQUEST
    request_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    turn_id: NonEmptyId
    model_ref: NonEmptyId
    messages: JsonObjectTuple
    tools: JsonObjectTuple = ()
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    attempt: PositiveAttempt = 1
    requested_at: UtcDateTime

    @field_serializer("messages", "tools")
    def serialize_frozen_tuples(self, value: tuple[FrozenJsonObject, ...]) -> list[JsonValue]:
        return [thaw_json(item) for item in value]


class ModelStreamDelta(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.EVENT] = ContractKind.EVENT
    request_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    sequence: NonNegativeSequence
    kind: ModelDeltaKindValue
    text: Annotated[str, Field(max_length=MAX_INLINE_TEXT_BYTES)] | None = None
    tool_call_id: NonEmptyId | None = None
    canonical_tool_name: NonEmptyId | None = None
    arguments_text: Annotated[str, Field(max_length=MAX_INLINE_TEXT_BYTES)] | None = None
    usage: FrozenJsonObject | None = None
    occurred_at: UtcDateTime

    @field_serializer("usage")
    def serialize_usage(self, value: FrozenJsonObject | None) -> JsonValue:
        return thaw_json(value) if value is not None else None

    @model_validator(mode="after")
    def validate_delta_shape(self) -> ModelStreamDelta:
        if self.kind is ModelDeltaKind.TEXT and self.text is None:
            raise ValueError("text deltas require text")
        if (
            self.kind in {ModelDeltaKind.TOOL_CALL_START, ModelDeltaKind.TOOL_CALL_DELTA, ModelDeltaKind.TOOL_CALL_END}
            and self.tool_call_id is None
        ):
            raise ValueError("tool-call deltas require tool_call_id")
        if self.kind is ModelDeltaKind.USAGE and self.usage is None:
            raise ValueError("usage deltas require usage")
        return self


class ModelCompletion(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.RESULT] = ContractKind.RESULT
    request_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    stop_reason: Annotated[str, Field(min_length=1, max_length=100)]
    assistant_message: FrozenJsonObject
    usage: FrozenJsonObject | None = None
    result_ref: ResultRef | None = None
    completed_at: UtcDateTime

    @field_serializer("assistant_message", "usage")
    def serialize_json_fields(self, value: FrozenJsonObject | None) -> JsonValue:
        return thaw_json(value) if value is not None else None


class ModelError(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.RESULT] = ContractKind.RESULT
    request_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    code: NonEmptyId
    message: Annotated[str, Field(min_length=1, max_length=10_000)]
    retryable: bool = False
    occurred_at: UtcDateTime


class CanonicalToolInvocation(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.REQUEST] = ContractKind.REQUEST
    invocation_id: NonEmptyId
    tool_call_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    turn_id: NonEmptyId
    canonical_tool_name: NonEmptyId
    arguments: FrozenJsonObject = Field(default_factory=dict)
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    attempt: PositiveAttempt = 1
    requested_at: UtcDateTime

    @field_serializer("arguments")
    def serialize_arguments(self, value: FrozenJsonObject) -> JsonValue:
        return thaw_json(value)


class CanonicalToolResult(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.RESULT] = ContractKind.RESULT
    invocation_id: NonEmptyId
    tool_call_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    status: Literal["success", "error", "cancelled"]
    inline_text: Annotated[str, Field(max_length=MAX_INLINE_TEXT_BYTES)] | None = None
    output: FrozenJsonObject | None = None
    result_ref: ResultRef | None = None
    error_code: NonEmptyId | None = None
    error_message: Annotated[str, Field(max_length=10_000)] | None = None
    completed_at: UtcDateTime

    @field_serializer("output")
    def serialize_output(self, value: FrozenJsonObject | None) -> JsonValue:
        return thaw_json(value) if value is not None else None

    @model_validator(mode="after")
    def validate_result_shape(self) -> CanonicalToolResult:
        if self.status == "success":
            if self.error_code is not None or self.error_message is not None:
                raise ValueError("successful tool results cannot include error fields")
            if self.inline_text is None and self.output is None and self.result_ref is None:
                raise ValueError("successful tool results require inline_text, output, or result_ref")
        else:
            if self.error_code is None or self.error_message is None:
                raise ValueError("non-successful tool results require error_code and error_message")
        if self.inline_text is not None and len(self.inline_text.encode("utf-8")) > MAX_INLINE_TEXT_BYTES:
            raise ValueError("inline_text exceeds MAX_INLINE_TEXT_BYTES")
        return self


class ApprovalSuspensionRef(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.REFERENCE] = ContractKind.REFERENCE
    approval_id: NonEmptyId
    invocation_id: NonEmptyId
    tool_call_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    reason: Annotated[str, Field(min_length=1, max_length=10_000)]
    suspended_at: UtcDateTime


class ApprovalResolutionRef(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    approval_id: NonEmptyId
    invocation_id: NonEmptyId
    tool_call_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    decision: ApprovalDecisionValue
    idempotency_key: NonEmptyId
    resolved_at: UtcDateTime


class SteeringCommand(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    command_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    text: Annotated[str, Field(min_length=1, max_length=MAX_INLINE_TEXT_BYTES)]
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    queued_at: UtcDateTime


class FollowUpCommand(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    command_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    text: Annotated[str, Field(min_length=1, max_length=MAX_INLINE_TEXT_BYTES)]
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    queued_at: UtcDateTime


class CancellationRequest(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    operation_id: NonEmptyId
    session_id: NonEmptyId
    target_operation_id: NonEmptyId
    reason: CancelReasonValue
    idempotency_key: NonEmptyId
    requested_at: UtcDateTime


class SnapshotCandidate(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.REQUEST] = ContractKind.REQUEST
    snapshot_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    sequence: NonNegativeSequence
    state_digest: Annotated[str, Field(min_length=64, max_length=64)]
    result_ref: ResultRef | None = None
    created_at: UtcDateTime

    @field_validator("state_digest")
    @classmethod
    def validate_state_digest(cls, value: str) -> str:
        if any(ch not in "0123456789abcdef" for ch in value):
            raise ValueError("state_digest must be lowercase hex")
        return value


class Heartbeat(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.EVENT] = ContractKind.EVENT
    runtime_instance_id: NonEmptyId
    session_id: NonEmptyId | None = None
    sequence: NonNegativeSequence
    sent_at: UtcDateTime


class RuntimeAcknowledgement(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.ACKNOWLEDGEMENT] = ContractKind.ACKNOWLEDGEMENT
    operation_id: NonEmptyId
    session_id: NonEmptyId
    accepted: bool
    ack_for_type: Annotated[str, Field(min_length=1, max_length=100)]
    detail: Annotated[str, Field(max_length=10_000)] | None = None
    acknowledged_at: UtcDateTime


DOMAIN_MODEL_TYPES: Final[tuple[type[RuntimeDomainModel], ...]] = (
    ResultRef,
    RuntimeCapabilities,
    RuntimeIdentity,
    RuntimeBinding,
    SequentialToolExecutionContract,
    TurnRequest,
    ModelRequest,
    ModelStreamDelta,
    ModelCompletion,
    ModelError,
    CanonicalToolInvocation,
    CanonicalToolResult,
    ApprovalSuspensionRef,
    ApprovalResolutionRef,
    SteeringCommand,
    FollowUpCommand,
    CancellationRequest,
    SnapshotCandidate,
    Heartbeat,
    RuntimeAcknowledgement,
)
