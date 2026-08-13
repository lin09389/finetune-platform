"""Strict public Workbench protocol for ``agent.client.v2``.

This module is deliberately independent from :mod:`agent_runtime.websocket`,
which owns the private ``agent.pi.runtime.v1`` Worker transport.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from .contracts import FORBIDDEN_SECRET_FIELD_NAMES
from .workbench_projection import (
    WorkbenchProjectionError,
    public_event_payload_digest,
    validate_public_event_payload,
    validate_workbench_projection,
)

CLIENT_SCHEMA_VERSION: Final = "agent.client.v2"
MAX_CLIENT_FRAME_BYTES: Final = 1_048_576
MAX_SAFE_INTEGER: Final = 9_007_199_254_740_991
MAX_COMMAND_TEXT_BYTES: Final = 65_536
MAX_DIAGNOSTIC_REPORTS: Final = 32
CLIENT_COMMAND_KINDS: Final[frozenset[str]] = frozenset(
    {
        "session.create",
        "session.bind",
        "prompt",
        "approval",
        "steering",
        "follow_up",
        "cancel",
        "branch",
        "compaction",
        "diagnostics",
    }
)

_ID = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:-]+$")]
_DIGEST = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_SEQUENCE = Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)]
_UTC_TIMESTAMP = re.compile(
    r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])T"
    r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?Z$"
)
class ClientProtocolError(ValueError):
    """Safe public protocol failure without echoing peer-controlled data."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _FrameBase(_StrictModel):
    schema_version: Literal["agent.client.v2"]
    type: str
    frame_id: _ID
    generation: _ID
    session_id: _ID | None
    workspace_id: _ID
    sent_at: str

    @model_validator(mode="after")
    def validate_timestamp(self) -> _FrameBase:
        _validate_utc_timestamp(self.sent_at)
        return self


class ClientHelloPayload(_StrictModel):
    client_id: _ID
    last_sequence: _SEQUENCE | None = None
    projection_digest: _DIGEST | None = None

    @model_validator(mode="after")
    def validate_resume_pair(self) -> ClientHelloPayload:
        if (self.last_sequence is None) != (self.projection_digest is None):
            raise ValueError("hello cursor and projection digest must be provided together")
        return self


class ClientHeartbeatPayload(_StrictModel):
    heartbeat_id: _ID


class ClientAckPayload(_StrictModel):
    through_sequence: _SEQUENCE
    projection_digest: _DIGEST


class ClientResyncPayload(_StrictModel):
    reason: Literal["initial", "gap", "invalid_cursor", "queue_overflow", "digest_mismatch"]
    cursor: _SEQUENCE | None = None
    projection_digest: _DIGEST | None = None


class ClientCommandPayload(_StrictModel):
    command_id: _ID
    idempotency_key: _ID
    kind: Literal[
        "session.create",
        "session.bind",
        "prompt",
        "approval",
        "steering",
        "follow_up",
        "cancel",
        "branch",
        "compaction",
        "diagnostics",
    ]
    data: dict[str, Any]

    @model_validator(mode="after")
    def validate_command_data(self) -> ClientCommandPayload:
        _validate_command_data(self.kind, self.data)
        return self


class SnapshotPayload(_StrictModel):
    sequence: Annotated[int, Field(ge=-1, le=MAX_SAFE_INTEGER)]
    projection_schema_version: Literal["agent.pi.workbench.projection.v2"]
    state: dict[str, Any]
    state_digest: _DIGEST

    @model_validator(mode="after")
    def validate_projection(self) -> SnapshotPayload:
        try:
            validate_workbench_projection(self.state)
        except WorkbenchProjectionError as exc:
            raise ValueError("snapshot Workbench projection is invalid") from exc
        timeline = self.state.get("timeline")
        if not isinstance(timeline, dict) or timeline.get("cursor") != self.sequence:
            raise ValueError("snapshot timeline cursor does not match sequence")
        return self


class PublicEvent(_StrictModel):
    sequence: _SEQUENCE
    event_type: Annotated[str, Field(min_length=1, max_length=200)]
    message: Annotated[str, Field(max_length=10_000)]
    payload: dict[str, Any]
    payload_digest: _DIGEST
    projection_sequence: _SEQUENCE

    @model_validator(mode="after")
    def validate_utf8_limits(self) -> PublicEvent:
        if len(self.event_type.encode("utf-8")) > 200:
            raise ValueError("event_type exceeds UTF-8 byte limit")
        if len(self.message.encode("utf-8")) > 10_000:
            raise ValueError("message exceeds UTF-8 byte limit")
        try:
            checked_payload = validate_public_event_payload(self.payload)
        except WorkbenchProjectionError as exc:
            raise ValueError("public event payload is invalid") from exc
        if checked_payload != self.payload:
            raise ValueError("public event payload is not canonical")
        if self.payload_digest != public_event_payload_digest(
            event_type=self.event_type,
            message=self.message,
            payload=checked_payload,
        ):
            raise ValueError("public event payload digest mismatch")
        return self


class EventBatchPayload(_StrictModel):
    from_sequence: _SEQUENCE
    to_sequence: _SEQUENCE
    projection_digest: _DIGEST
    events: Annotated[list[PublicEvent], Field(min_length=1, max_length=128)]

    @model_validator(mode="after")
    def validate_order(self) -> EventBatchPayload:
        sequences = [event.sequence for event in self.events]
        if sequences != list(range(self.from_sequence, self.to_sequence + 1)):
            raise ValueError("event batch sequence is not contiguous")
        return self


class ReceiptPayload(_StrictModel):
    command_id: _ID
    idempotency_key: _ID
    kind: Literal[
        "session.create",
        "session.bind",
        "prompt",
        "approval",
        "steering",
        "follow_up",
        "cancel",
        "branch",
        "compaction",
        "diagnostics",
    ]
    state: Literal["completed", "failed"]
    duplicate: bool
    result: dict[str, Any] = Field(default_factory=dict)
    error_code: Annotated[str, Field(min_length=1, max_length=100)] | None = None

    @model_validator(mode="after")
    def validate_error_code_bytes(self) -> ReceiptPayload:
        if self.error_code is not None and len(self.error_code.encode("utf-8")) > 100:
            raise ValueError("error_code exceeds UTF-8 byte limit")
        return self


class BackpressurePayload(_StrictModel):
    code: Literal["slow_consumer", "queue_overflow"]
    acknowledged_sequence: _SEQUENCE
    max_unacknowledged: Annotated[int, Field(ge=1, le=1024)]
    retryable: bool


class TerminalPayload(_StrictModel):
    status: Literal["completed", "failed", "cancelled", "closed"]
    reason_code: Annotated[str, Field(min_length=1, max_length=100)]
    retryable: bool
    final_sequence: _SEQUENCE

    @model_validator(mode="after")
    def validate_reason_code_bytes(self) -> TerminalPayload:
        if len(self.reason_code.encode("utf-8")) > 100:
            raise ValueError("reason_code exceeds UTF-8 byte limit")
        return self


class ClientHelloFrame(_FrameBase):
    type: Literal["client.hello"]
    payload: ClientHelloPayload


class ClientHeartbeatFrame(_FrameBase):
    type: Literal["client.heartbeat"]
    payload: ClientHeartbeatPayload


class ClientAckFrame(_FrameBase):
    type: Literal["client.ack"]
    payload: ClientAckPayload


class ClientResyncFrame(_FrameBase):
    type: Literal["client.resync"]
    payload: ClientResyncPayload


class ClientCommandFrame(_FrameBase):
    type: Literal["client.command"]
    payload: ClientCommandPayload

    @model_validator(mode="after")
    def validate_session_scope(self) -> ClientCommandFrame:
        if self.payload.kind == "session.create":
            if self.session_id is not None:
                raise ValueError("session.create must not claim an existing session")
        elif self.session_id is None:
            raise ValueError("command requires a bound session")
        return self


class ServerSnapshotFrame(_FrameBase):
    type: Literal["server.snapshot"]
    payload: SnapshotPayload


class ServerEventsFrame(_FrameBase):
    type: Literal["server.events"]
    payload: EventBatchPayload


class ServerReceiptFrame(_FrameBase):
    type: Literal["server.receipt"]
    payload: ReceiptPayload


class ServerBackpressureFrame(_FrameBase):
    type: Literal["server.backpressure"]
    payload: BackpressurePayload


class ServerTerminalFrame(_FrameBase):
    type: Literal["server.terminal"]
    payload: TerminalPayload


ClientFrame = Annotated[
    ClientHelloFrame
    | ClientHeartbeatFrame
    | ClientAckFrame
    | ClientResyncFrame
    | ClientCommandFrame
    | ServerSnapshotFrame
    | ServerEventsFrame
    | ServerReceiptFrame
    | ServerBackpressureFrame
    | ServerTerminalFrame,
    Field(discriminator="type"),
]

_FRAME_ADAPTER: Final[TypeAdapter[ClientFrame]] = TypeAdapter(ClientFrame)
_FRAME_TYPES: Final = frozenset(
    {
        "client.hello",
        "client.heartbeat",
        "client.ack",
        "client.resync",
        "client.command",
        "server.snapshot",
        "server.events",
        "server.receipt",
        "server.backpressure",
        "server.terminal",
    }
)


def _validate_utc_timestamp(value: str) -> None:
    if not _UTC_TIMESTAMP.fullmatch(value):
        raise ValueError("timestamp must be canonical UTC")
    try:
        datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError as exc:
        raise ValueError("timestamp calendar is invalid") from exc


def _assert_json_contract(value: Any, *, path: str = "$") -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise ClientProtocolError("JSON integer exceeds safe range")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ClientProtocolError("non-finite JSON number is forbidden")
        if value.is_integer() and abs(value) > MAX_SAFE_INTEGER:
            raise ClientProtocolError("JSON integer exceeds safe range")
        return
    if isinstance(value, str):
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _assert_json_contract(item, path=f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for raw_key, item in value.items():
            key = str(raw_key)
            normalized = key.lower().replace("-", "_")
            if normalized in FORBIDDEN_SECRET_FIELD_NAMES or normalized in {
                "ticket",
                "ticket_digest",
                "runtime_token",
            }:
                raise ClientProtocolError("secret-bearing field is forbidden")
            _assert_json_contract(item, path=f"{path}.{key}")
        return
    raise ClientProtocolError("non-JSON value is forbidden")


def _require_text(data: dict[str, Any], key: str, *, max_bytes: int = MAX_COMMAND_TEXT_BYTES) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"{key} must be bounded non-empty UTF-8 text")
    return value


def _exact_keys(
    data: dict[str, Any],
    *,
    required: set[str],
    optional: set[str] | None = None,
) -> None:
    optional = optional or set()
    keys = set(data)
    if not required <= keys or not keys <= required | optional:
        raise ValueError("command data fields do not match the selected command")


def _validate_command_data(kind: str, data: dict[str, Any]) -> None:
    if kind == "session.create":
        _exact_keys(
            data,
            required=set(),
            optional={"title", "agent_id", "task_mode", "provider", "model", "autonomy_mode", "enabled_skill_sources"},
        )
        if data.get("agent_id", "build") != "build" or data.get("task_mode", "build") != "build":
            raise ValueError("agent.client.v2 creates Build sessions only")
    elif kind == "session.bind":
        _exact_keys(data, required=set())
    elif kind == "prompt":
        _exact_keys(
            data,
            required={"content"},
            optional={"active_context", "explicit_context", "scope_paths", "scope_notes", "clear_scope"},
        )
        _require_text(data, "content")
    elif kind == "approval":
        _exact_keys(data, required={"part_id", "approved"})
        _require_text(data, "part_id", max_bytes=200)
        if not isinstance(data["approved"], bool):
            raise ValueError("approved must be boolean")
    elif kind in {"steering", "follow_up"}:
        _exact_keys(data, required={"text"})
        _require_text(data, "text")
    elif kind == "cancel":
        _exact_keys(data, required=set(), optional={"reason"})
        if "reason" in data and data["reason"] != "user":
            raise ValueError("client cancellation reason must be user")
    elif kind == "branch":
        _exact_keys(data, required={"target_id"}, optional={"summarize", "custom_instructions"})
        _require_text(data, "target_id", max_bytes=200)
        if "summarize" in data and not isinstance(data["summarize"], bool):
            raise ValueError("summarize must be boolean")
        if "custom_instructions" in data:
            _require_text(data, "custom_instructions")
    elif kind == "compaction":
        _exact_keys(data, required=set(), optional={"custom_instructions"})
        if "custom_instructions" in data:
            _require_text(data, "custom_instructions")
    elif kind == "diagnostics":
        _exact_keys(data, required={"reports"})
        reports = data.get("reports")
        if not isinstance(reports, list) or not 1 <= len(reports) <= MAX_DIAGNOSTIC_REPORTS:
            raise ValueError("diagnostics reports must be bounded")
        for report in reports:
            if not isinstance(report, dict):
                raise ValueError("diagnostic report must be an object")
            _exact_keys(
                report,
                required={"sessionId"},
                optional={
                    "version", "protocolVersion", "unknownEvents", "parseFailures",
                    "reconnects", "recoveryRequested", "recoverySucceeded",
                    "recoveryFailed", "attentionByKind", "updatedAt",
                },
            )
            _require_text(report, "sessionId", max_bytes=200)
            if "protocolVersion" in report and report["protocolVersion"] != CLIENT_SCHEMA_VERSION:
                raise ValueError("diagnostics protocolVersion mismatch")
            for key in {
                "version", "unknownEvents", "parseFailures", "reconnects",
                "recoveryRequested", "recoverySucceeded", "recoveryFailed",
            }:
                if key in report and (
                    not isinstance(report[key], int)
                    or isinstance(report[key], bool)
                    or not 0 <= report[key] <= MAX_SAFE_INTEGER
                ):
                    raise ValueError("diagnostic counters must be safe non-negative integers")
            attention = report.get("attentionByKind")
            if attention is not None and (
                not isinstance(attention, dict)
                or any(
                    not isinstance(value, int)
                    or isinstance(value, bool)
                    or not 0 <= value <= MAX_SAFE_INTEGER
                    for value in attention.values()
                )
            ):
                raise ValueError("diagnostic attention counters are invalid")
            if "updatedAt" in report:
                _validate_utc_timestamp(report["updatedAt"])
    else:
        raise ValueError("unknown client command")
    _assert_json_contract(data)


def _reject_constant(_value: str) -> None:
    raise ClientProtocolError("non-standard JSON constant is forbidden")


def decode_client_frame(raw: bytes | bytearray | memoryview) -> ClientFrame:
    """Validate a public frame, checking byte size and UTF-8 before JSON."""

    if not isinstance(raw, bytes | bytearray | memoryview):
        raise ClientProtocolError("client frame must be bytes")
    data = bytes(raw)
    if len(data) > MAX_CLIENT_FRAME_BYTES:
        raise ClientProtocolError("client frame exceeds byte limit")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ClientProtocolError("client frame is not valid UTF-8") from exc
    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except ClientProtocolError:
        raise
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ClientProtocolError("client frame is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ClientProtocolError("client frame must be a JSON object")
    if parsed.get("schema_version") != CLIENT_SCHEMA_VERSION:
        raise ClientProtocolError("unknown client protocol version")
    if parsed.get("type") not in _FRAME_TYPES:
        raise ClientProtocolError("unknown client frame type")
    _assert_json_contract(parsed)
    try:
        return _FRAME_ADAPTER.validate_python(parsed)
    except ValidationError as exc:
        raise ClientProtocolError("client frame violates its strict contract") from exc


def encode_client_frame(frame: ClientFrame | BaseModel | dict[str, Any]) -> bytes:
    """Encode a validated frame as deterministic UTF-8 JSON."""

    value = frame.model_dump(mode="json") if isinstance(frame, BaseModel) else frame
    _assert_json_contract(value)
    try:
        validated = _FRAME_ADAPTER.validate_python(value)
        encoded = validated.model_dump(mode="json", exclude_none=True)
        if isinstance(validated, ClientCommandFrame) and validated.session_id is None:
            encoded["session_id"] = None
        raw = json.dumps(
            encoded,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, ValidationError) as exc:
        raise ClientProtocolError("client frame cannot be encoded") from exc
    if len(raw) > MAX_CLIENT_FRAME_BYTES:
        raise ClientProtocolError("encoded client frame exceeds byte limit")
    return raw


__all__ = [
    "CLIENT_COMMAND_KINDS",
    "CLIENT_SCHEMA_VERSION",
    "MAX_CLIENT_FRAME_BYTES",
    "BackpressurePayload",
    "ClientAckFrame",
    "ClientCommandFrame",
    "ClientFrame",
    "ClientHeartbeatFrame",
    "ClientHelloFrame",
    "ClientProtocolError",
    "ClientResyncFrame",
    "ServerBackpressureFrame",
    "ServerEventsFrame",
    "ServerReceiptFrame",
    "ServerSnapshotFrame",
    "ServerTerminalFrame",
    "decode_client_frame",
    "encode_client_frame",
]
