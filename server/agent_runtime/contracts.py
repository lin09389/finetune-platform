"""Provider-neutral, transport-neutral Agent Runtime domain contracts.

These DTOs describe the platform's runtime control-plane facts. They must not
import DeepAgents, LangGraph, FastAPI, Electron, or concrete model clients, and
they never carry provider secrets, runtime tokens, or executable callables.

Secret boundaries are schema-driven: only exact forbidden credential field names
are rejected. Ordinary text (including documented Authorization examples) and
usage counters such as ``completion_tokens`` are allowed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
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
# Match ECMAScript Number.MAX_SAFE_INTEGER so Python/TS wire integers cannot drift.
MAX_SAFE_WIRE_INTEGER: Final[int] = 9_007_199_254_740_991
TOOL_EXECUTION_MODE: Final[Literal["sequential"]] = "sequential"
# Phase D cross-language golden: model-facing native tool names and the
# Gateway canonical names they map to. Mirrors NATIVE_TOOL_GATEWAY_NAMES in
# electron/pi-runtime/native-tool-definitions.ts (pinned by
# server/tests/test_pi_native_tool_name_ownership.py and
# scripts/check_pi_sdk_architecture.py). Read-only data for restore-state
# validation; the production mapping owner stays the Node adapter.
NATIVE_MODEL_FACING_TOOL_NAMES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "read": "workspace.read_file",
        "ls": "workspace.ls",
        "find": "workspace.glob",
        "write": "workspace.write_file",
        "edit": "workspace.edit_file",
        "bash": "workspace.execute",
    }
)
_RFC3339_UTC_TIMESTAMP_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})T"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<fraction>\d{1,6}))?(?:Z|\+00:00)$"
)

# Exact credential field names only. Do not substring-match "token"/"secret".
FORBIDDEN_SECRET_FIELD_NAMES: Final[frozenset[str]] = frozenset(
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
    """Parse the frozen RFC3339 UTC wire subset with calendar validation."""

    if isinstance(value, datetime):
        return require_utc_timestamp(value)
    if isinstance(value, str):
        if _RFC3339_UTC_TIMESTAMP_RE.fullmatch(value) is None:
            raise ValueError("timestamp must be RFC3339 UTC with Z or +00:00")
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                "timestamp must be a valid RFC3339 calendar timestamp"
            ) from exc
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


def utf8_byte_length(value: str) -> int:
    return len(value.encode("utf-8"))


def _limit_utf8_bytes(max_bytes: int, *, field_name: str):
    def _validate(value: str) -> str:
        size = utf8_byte_length(value)
        if size > max_bytes:
            raise ValueError(f"{field_name} exceeds {max_bytes} UTF-8 bytes ({size})")
        return value

    return _validate


def json_utf8_byte_length(value: object) -> int:
    return len(
        json.dumps(
            thaw_json(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )


def _freeze_json(value: JsonValue) -> JsonValue:
    if isinstance(value, Mapping):
        _reject_secret_keys(value)
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})  # type: ignore[return-value]
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)  # type: ignore[return-value]
    return value


def freeze_json_object(value: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    return _freeze_json(_prepare_json_object(value))  # type: ignore[return-value]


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
    _validate_wire_json_numbers(prepared)
    return prepared


def _validate_wire_json_numbers(value: object, *, path: str = "$") -> None:
    """Keep every JSON integer exactly representable by ECMAScript Number."""

    if isinstance(value, Mapping):
        for key, nested in value.items():
            _validate_wire_json_numbers(nested, path=f"{path}.{key}")
        return
    if isinstance(value, list | tuple):
        for index, nested in enumerate(value):
            _validate_wire_json_numbers(nested, path=f"{path}[{index}]")
        return
    if value is None or isinstance(value, bool | str):
        return
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_WIRE_INTEGER:
            raise ValueError(f"{path} integer exceeds Number.MAX_SAFE_INTEGER")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-standard JSON number")
        if value.is_integer() and abs(value) > MAX_SAFE_WIRE_INTEGER:
            raise ValueError(f"{path} integer exceeds Number.MAX_SAFE_INTEGER")


def jsonable(value: object) -> JsonValue:
    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(
            (jsonable(item) for item in value),
            key=lambda item: json.dumps(
                item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ),
        )
    return value  # type: ignore[return-value]


def _reject_secret_keys(value: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in value:
        normalized = str(key).lower().replace("-", "_")
        if normalized in FORBIDDEN_SECRET_FIELD_NAMES:
            raise ValueError(
                f"secret-bearing field {key!r} is forbidden on runtime contracts"
            )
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
NonNegativeSequence = Annotated[int, Field(ge=0, le=MAX_SAFE_WIRE_INTEGER)]
PositiveAttempt = Annotated[int, Field(ge=1, le=MAX_SAFE_WIRE_INTEGER)]
NonNegativeWireInt = Annotated[int, Field(ge=0, le=MAX_SAFE_WIRE_INTEGER)]
JsonObjectTuple = Annotated[
    tuple[FrozenJsonObject, ...], BeforeValidator(_coerce_tuple)
]
InlineText = Annotated[
    str,
    AfterValidator(_limit_utf8_bytes(MAX_INLINE_TEXT_BYTES, field_name="inline text")),
]
BoundedPromptText = Annotated[
    str,
    Field(min_length=1),
    AfterValidator(_limit_utf8_bytes(MAX_INLINE_TEXT_BYTES, field_name="prompt_text")),
]
BoundedCommandText = Annotated[
    str,
    Field(min_length=1),
    AfterValidator(_limit_utf8_bytes(MAX_INLINE_TEXT_BYTES, field_name="text")),
]


def _optional_inline_text(value: str | None) -> str | None:
    if value is None:
        return None
    return _limit_utf8_bytes(MAX_INLINE_TEXT_BYTES, field_name="text")(value)


OptionalInlineText = Annotated[str | None, AfterValidator(_optional_inline_text)]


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


ResultArtifactKindValue = Annotated[
    ResultArtifactKind, BeforeValidator(_coerce_str_enum(ResultArtifactKind))
]
ModelDeltaKindValue = Annotated[
    ModelDeltaKind, BeforeValidator(_coerce_str_enum(ModelDeltaKind))
]
ApprovalDecisionValue = Annotated[
    ApprovalDecision, BeforeValidator(_coerce_str_enum(ApprovalDecision))
]
CancelReasonValue = Annotated[
    CancelReason, BeforeValidator(_coerce_str_enum(CancelReason))
]
TaskModeValue = Annotated[TaskMode, BeforeValidator(_coerce_str_enum(TaskMode))]
ToolExecutionModeValue = Annotated[
    ToolExecutionMode, BeforeValidator(_coerce_str_enum(ToolExecutionMode))
]
ContractKindValue = Annotated[
    ContractKind, BeforeValidator(_coerce_str_enum(ContractKind))
]


class ResultRef(RuntimeDomainModel):
    """Workspace-scoped opaque reference to a large result payload."""

    ref_id: NonEmptyId
    artifact_kind: ResultArtifactKindValue
    byte_length: NonNegativeWireInt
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
    prompt_text: BoundedPromptText
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    attempt: PositiveAttempt = 1
    requested_at: UtcDateTime
    # The provider-neutral command carries only the Pi-safe turn image.  It
    # never carries provider credentials or host paths; model selection stays
    # server-authoritative and the tool schemas are the already-projected
    # canonical read-only catalog.
    model_ref: NonEmptyId = "server-authoritative-model"
    system_prompt: OptionalInlineText = None
    tools: JsonObjectTuple = ()

    @field_serializer("tools")
    def serialize_tools(self, value: tuple[FrozenJsonObject, ...]) -> list[JsonValue]:
        return [thaw_json(item) for item in value]

    @model_validator(mode="after")
    def reject_oversized_tool_schemas(self) -> TurnRequest:
        for index, tool in enumerate(self.tools):
            if json_utf8_byte_length(tool) > MAX_INLINE_TEXT_BYTES:
                raise ValueError(f"tools[{index}] exceeds inline bound")
        return self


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
    def serialize_frozen_tuples(
        self, value: tuple[FrozenJsonObject, ...]
    ) -> list[JsonValue]:
        return [thaw_json(item) for item in value]

    @model_validator(mode="after")
    def reject_oversized_messages(self) -> ModelRequest:
        for index, message in enumerate(self.messages):
            size = json_utf8_byte_length(message)
            if size > MAX_INLINE_TEXT_BYTES:
                raise ValueError(
                    f"messages[{index}] exceeds inline bound; use result_ref outside control frames"
                )
        for index, tool in enumerate(self.tools):
            size = json_utf8_byte_length(tool)
            if size > MAX_INLINE_TEXT_BYTES:
                raise ValueError(f"tools[{index}] exceeds inline bound")
        return self


class ModelStreamDelta(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.EVENT] = ContractKind.EVENT
    request_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    sequence: NonNegativeSequence
    kind: ModelDeltaKindValue
    text: OptionalInlineText = None
    tool_call_id: NonEmptyId | None = None
    canonical_tool_name: NonEmptyId | None = None
    arguments_text: OptionalInlineText = None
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
            self.kind
            in {
                ModelDeltaKind.TOOL_CALL_START,
                ModelDeltaKind.TOOL_CALL_DELTA,
                ModelDeltaKind.TOOL_CALL_END,
            }
            and self.tool_call_id is None
        ):
            raise ValueError("tool-call deltas require tool_call_id")
        if self.kind is ModelDeltaKind.USAGE and self.usage is None:
            raise ValueError("usage deltas require usage")
        if (
            self.usage is not None
            and json_utf8_byte_length(self.usage) > MAX_INLINE_TEXT_BYTES
        ):
            raise ValueError("usage exceeds inline bound")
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

    @model_validator(mode="after")
    def reject_oversized_inline_message(self) -> ModelCompletion:
        size = json_utf8_byte_length(self.assistant_message)
        if size > MAX_INLINE_TEXT_BYTES:
            raise ValueError("assistant_message exceeds inline bound; use result_ref")
        if (
            self.usage is not None
            and json_utf8_byte_length(self.usage) > MAX_INLINE_TEXT_BYTES
        ):
            raise ValueError("usage exceeds inline bound")
        return self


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

    @model_validator(mode="after")
    def reject_oversized_arguments(self) -> CanonicalToolInvocation:
        if json_utf8_byte_length(self.arguments) > MAX_INLINE_TEXT_BYTES:
            raise ValueError(
                "arguments exceed inline bound; use result_ref outside control frames"
            )
        return self


class CanonicalToolResult(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.RESULT] = ContractKind.RESULT
    invocation_id: NonEmptyId
    tool_call_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    status: Literal["success", "error", "cancelled"]
    inline_text: OptionalInlineText = None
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
            if (
                self.inline_text is None
                and self.output is None
                and self.result_ref is None
            ):
                raise ValueError(
                    "successful tool results require inline_text, output, or result_ref"
                )
        else:
            if self.error_code is None or self.error_message is None:
                raise ValueError(
                    "non-successful tool results require error_code and error_message"
                )
        if (
            self.output is not None
            and json_utf8_byte_length(self.output) > MAX_INLINE_TEXT_BYTES
        ):
            raise ValueError("structured output exceeds inline bound; use result_ref")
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


class RuntimeRestoreState(RuntimeDomainModel):
    """Bounded Pi transcript required to resume one suspended tool call.

    The state is data-only: it carries no provider credentials, host paths, or
    executable handler references.  The final message must be the original
    assistant tool-call message for ``pending_invocation`` so a restarted Pi
    worker can append the durable result and call ``Agent.continue()`` without
    asking the model to regenerate the tool call.

    Phase D: for a migrated native tool family the persisted assistant tool
    call carries the model-facing native name while the invocation keeps the
    Gateway canonical name.  The pending tool call may therefore name either
    the canonical tool or the frozen native name that maps to it — this
    mirrors the Node protocol validator and the cross-language golden
    (``NATIVE_TOOL_GATEWAY_NAMES`` in ``electron/pi-runtime/native-tool-definitions.ts``,
    pinned by ``server/tests/test_pi_native_tool_name_ownership.py``).
    """

    system_prompt: OptionalInlineText = None
    model_ref: NonEmptyId = "server-authoritative-model"
    messages: JsonObjectTuple
    tools: JsonObjectTuple = ()
    pending_invocation: CanonicalToolInvocation

    @field_serializer("messages", "tools")
    def serialize_json_tuples(
        self, value: tuple[FrozenJsonObject, ...]
    ) -> list[JsonValue]:
        return [thaw_json(item) for item in value]

    @model_validator(mode="after")
    def validate_pending_tool_call(self) -> RuntimeRestoreState:
        if len(self.messages) < 2:
            raise ValueError("restore state requires user and assistant messages")
        final = self.messages[-1]
        if final.get("role") != "assistant":
            raise ValueError("restore state must end with an assistant message")
        content = final.get("content")
        if not isinstance(content, tuple | list):
            raise ValueError("restore assistant message must contain tool calls")
        canonical = self.pending_invocation.canonical_tool_name
        accepted_names = {canonical} | {
            native
            for native, canonical_name in NATIVE_MODEL_FACING_TOOL_NAMES.items()
            if canonical_name == canonical
        }
        match = next(
            (
                item
                for item in content
                if isinstance(item, Mapping)
                and item.get("type") == "toolCall"
                and item.get("id") == self.pending_invocation.tool_call_id
                and item.get("name") in accepted_names
            ),
            None,
        )
        if match is None:
            raise ValueError("restore state is missing the pending canonical tool call")
        for index, message in enumerate(self.messages):
            if json_utf8_byte_length(message) > MAX_INLINE_TEXT_BYTES:
                raise ValueError(f"messages[{index}] exceeds inline bound")
        for index, tool in enumerate(self.tools):
            if json_utf8_byte_length(tool) > MAX_INLINE_TEXT_BYTES:
                raise ValueError(f"tools[{index}] exceeds inline bound")
        return self


class SteeringCommand(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    command_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    text: BoundedCommandText
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    queued_at: UtcDateTime
    # Added for durable Task 8 queue correlation.  It remains optional on the
    # wire contract so older command fixtures can still be decoded; the Pi
    # intervention service always supplies it before dispatch.
    queue_entry_id: NonEmptyId | None = None
    turn_id: NonEmptyId | None = None


class FollowUpCommand(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    command_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    text: BoundedCommandText
    idempotency_key: NonEmptyId
    sequence: NonNegativeSequence
    queued_at: UtcDateTime
    queue_entry_id: NonEmptyId | None = None
    turn_id: NonEmptyId | None = None


class CancellationRequest(RuntimeDomainModel):
    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    operation_id: NonEmptyId
    session_id: NonEmptyId
    target_operation_id: NonEmptyId
    reason: CancelReasonValue
    idempotency_key: NonEmptyId
    requested_at: UtcDateTime


class NavigateTreeCommand(RuntimeDomainModel):
    """Navigate the live Pi session tree to ``target_id`` and open a branch."""

    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    command_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    target_id: NonEmptyId
    summarize: bool = False
    custom_instructions: BoundedCommandText | None = None
    idempotency_key: NonEmptyId
    requested_at: UtcDateTime


class CompactionCommand(RuntimeDomainModel):
    """Compact the live Pi session context into a new authoritative snapshot."""

    contract_kind: Literal[ContractKind.COMMAND] = ContractKind.COMMAND
    command_id: NonEmptyId
    operation_id: NonEmptyId
    session_id: NonEmptyId
    custom_instructions: BoundedCommandText | None = None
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


class PlatformSessionState(RuntimeDomainModel):
    """Normalized, reasoning-free Pi session tree used for platform recovery.

    The state is deliberately data-only.  Entry payloads remain opaque JSON
    because the published Pi SDK owns their public shapes; the repository
    sanitizes those values before this model is persisted.
    """

    contract_kind: Literal[ContractKind.EVENT] = ContractKind.EVENT
    schema_version: Literal["platform.session-state.v1"] = "platform.session-state.v1"
    session_id: NonEmptyId
    operation_id: NonEmptyId
    turn_id: NonEmptyId | None = None
    leaf_id: NonEmptyId | None = None
    entries: JsonObjectTuple
    branch: JsonObjectTuple
    tree: JsonObjectTuple
    model: FrozenJsonObject | None = None
    thinking_level: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    resource_manifest_digest: Annotated[str, Field(min_length=64, max_length=64)]
    tools: JsonObjectTuple = ()
    workspace_id: NonEmptyId | None = None
    approval_policy_version: NonEmptyId | None = None

    @field_validator("resource_manifest_digest")
    @classmethod
    def validate_resource_manifest_digest(cls, value: str) -> str:
        if any(ch not in "0123456789abcdef" for ch in value):
            raise ValueError("resource_manifest_digest must be lowercase hex")
        return value

    @field_serializer("entries", "branch", "tree", "tools")
    def serialize_json_tuples(
        self, value: tuple[FrozenJsonObject, ...]
    ) -> list[JsonValue]:
        return [thaw_json(item) for item in value]

    @field_serializer("model")
    def serialize_model(self, value: FrozenJsonObject | None) -> JsonValue | None:
        return thaw_json(value) if value is not None else None


def platform_session_state_canonical_json(
    value: PlatformSessionState | Mapping[str, Any]
) -> str:
    """Return the cross-language canonical JSON used for Pi state digests."""

    state = (
        value
        if isinstance(value, PlatformSessionState)
        else PlatformSessionState.model_validate(value)
    )
    return json.dumps(
        state.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def platform_session_state_digest(
    value: PlatformSessionState | Mapping[str, Any]
) -> str:
    """Hash the normalized PlatformSessionState wire payload as UTF-8."""

    return hashlib.sha256(
        platform_session_state_canonical_json(value).encode("utf-8")
    ).hexdigest()


def verify_platform_session_state_digest(
    value: PlatformSessionState | Mapping[str, Any],
    supplied_digest: object,
) -> bool:
    """Compare a Worker digest without treating the supplied value as authority."""

    if not isinstance(supplied_digest, str):
        return False
    try:
        expected = platform_session_state_digest(value)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, supplied_digest)


class PiSessionStateEvent(RuntimeDomainModel):
    """Wire envelope for one normalized native Pi session-state observation."""

    contract_kind: Literal[ContractKind.EVENT] = ContractKind.EVENT
    session_id: NonEmptyId
    operation_id: NonEmptyId
    phase: Literal[
        "journal",
        "before_compaction",
        "compacted",
        "compaction_aborted",
        "retrying",
        "retry_succeeded",
        "retry_exhausted",
        "tree_changed",
        "restored",
    ]
    native_event: Literal[
        "entry_appended",
        "compaction_start",
        "compaction_end",
        "auto_retry_start",
        "auto_retry_end",
        "branch",
        "restore",
    ]
    state_digest: Annotated[str, Field(min_length=64, max_length=64)]
    state: PlatformSessionState

    @field_validator("state_digest")
    @classmethod
    def validate_state_digest(cls, value: str) -> str:
        if any(ch not in "0123456789abcdef" for ch in value):
            raise ValueError("state_digest must be lowercase hex")
        return value

    @model_validator(mode="after")
    def validate_state_correlation(self) -> PiSessionStateEvent:
        if (
            self.state.session_id != self.session_id
            or self.state.operation_id != self.operation_id
        ):
            raise ValueError("Pi session-state correlation mismatch")
        if not verify_platform_session_state_digest(self.state, self.state_digest):
            raise ValueError("Pi session-state digest mismatch")
        return self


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
    PlatformSessionState,
    PiSessionStateEvent,
    Heartbeat,
    RuntimeAcknowledgement,
)
