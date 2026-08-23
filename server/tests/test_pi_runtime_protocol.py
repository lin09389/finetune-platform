"""Wire-protocol tests for agent.pi.runtime.v1 and runtime token authority."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from agent_runtime.contracts import (
    SCHEMA_VERSION,
    ApprovalDecision,
    ApprovalResolutionRef,
    CancellationRequest,
    CancelReason,
    CanonicalToolInvocation,
    CanonicalToolResult,
    CompactionCommand,
    FollowUpCommand,
    Heartbeat,
    ModelCompletion,
    ModelDeltaKind,
    ModelError,
    ModelRequest,
    ModelStreamDelta,
    NavigateTreeCommand,
    ResultArtifactKind,
    ResultRef,
    RuntimeAcknowledgement,
    RuntimeRestoreState,
    SnapshotCandidate,
    SteeringCommand,
    TurnRequest,
    freeze_json_object,
)
from agent_runtime.protocol import (
    FRAME_TYPES,
    MAX_CONTROL_FRAME_BYTES,
    FrameType,
    ProtocolError,
    RuntimeTokenAuthority,
    decode_frame,
    encode_frame,
    public_frame_field_names,
)
from pydantic import ValidationError

UTC_NOW = datetime(2026, 8, 2, 4, 0, 0, tzinfo=UTC)
DIGEST = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
FIXTURE_PATH = (
    Path(__file__).resolve().parents[1]
    / "agent_runtime"
    / "fixtures"
    / "agent.pi.runtime.v1.golden.json"
)


def _json_path_parts(path: str) -> list[str | int]:
    parts: list[str | int] = []
    token = ""
    index = 0
    while index < len(path):
        char = path[index]
        if char == ".":
            if token:
                parts.append(token)
                token = ""
        elif char == "[":
            if token:
                parts.append(token)
                token = ""
            end = path.index("]", index)
            parts.append(int(path[index + 1 : end]))
            index = end
        else:
            token += char
        index += 1
    if token:
        parts.append(token)
    return parts


def _set_json_path(root: dict[str, Any], path: str, value: Any) -> None:
    parts = _json_path_parts(path)
    cursor: Any = root
    for part in parts[:-1]:
        cursor = cursor[part]
    cursor[parts[-1]] = deepcopy(value)


def _get_json_path(root: dict[str, Any], path: str) -> Any:
    cursor: Any = root
    for part in _json_path_parts(path):
        cursor = cursor[part]
    return cursor


def _value_parity_frames() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    by_type = {frame["type"]: frame for frame in fixture["accepted_frames"]}
    cases: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for case in fixture["value_parity_cases"]:
        frame = deepcopy(by_type[case["base_type"]])
        _set_json_path(frame, case["path"], case["value"])
        cases.append((case, frame))
    return cases


def _envelope(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "frame_id": "frm-1",
        "correlation_id": "corr-1",
        "session_id": "sess-1",
        "operation_id": "op-1",
        "sequence": 0,
        "type": FrameType.RUNTIME_CLOSE_SESSION.value,
        "sent_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
        "payload": {"reason": "closed"},
    }
    base.update(overrides)
    return base


def _result_ref() -> ResultRef:
    return ResultRef(
        ref_id="res-1",
        artifact_kind=ResultArtifactKind.TOOL_OUTPUT,
        byte_length=32,
        content_type="text/plain",
        digest_sha256=DIGEST,
    )


def _all_frames() -> list[object]:
    turn = TurnRequest(
        operation_id="op-1",
        turn_id="turn-1",
        session_id="sess-1",
        prompt_text="build",
        idempotency_key="idem-1",
        sequence=0,
        requested_at=UTC_NOW,
    )
    cancel = CancellationRequest(
        operation_id="op-1",
        session_id="sess-1",
        target_operation_id="op-9",
        reason=CancelReason.USER,
        idempotency_key="idem-2",
        requested_at=UTC_NOW,
    )
    steering = SteeringCommand(
        command_id="steer-1",
        operation_id="op-1",
        session_id="sess-1",
        text="steer",
        idempotency_key="idem-3",
        sequence=1,
        queued_at=UTC_NOW,
    )
    followup = FollowUpCommand(
        command_id="follow-1",
        operation_id="op-1",
        session_id="sess-1",
        text="follow",
        idempotency_key="idem-4",
        sequence=2,
        queued_at=UTC_NOW,
    )
    navigate = NavigateTreeCommand(
        command_id="branch-1",
        operation_id="op-1",
        session_id="sess-1",
        target_id="entry-1",
        summarize=True,
        custom_instructions=None,
        idempotency_key="idem-nav-1",
        requested_at=UTC_NOW,
    )
    compact = CompactionCommand(
        command_id="compact-1",
        operation_id="op-1",
        session_id="sess-1",
        custom_instructions="keep decisions",
        idempotency_key="idem-compact-1",
        requested_at=UTC_NOW,
    )
    resolution = ApprovalResolutionRef(
        approval_id="apr-1",
        invocation_id="inv-1",
        tool_call_id="call-1",
        operation_id="op-1",
        session_id="sess-1",
        decision=ApprovalDecision.APPROVE,
        idempotency_key="idem-5",
        resolved_at=UTC_NOW,
    )
    model_request = ModelRequest(
        request_id="req-1",
        operation_id="op-1",
        session_id="sess-1",
        turn_id="turn-1",
        model_ref="build-default",
        messages=(freeze_json_object({"role": "user", "content": "hi"}),),
        idempotency_key="idem-6",
        sequence=3,
        requested_at=UTC_NOW,
    )
    delta = ModelStreamDelta(
        request_id="req-1",
        operation_id="op-1",
        session_id="sess-1",
        sequence=4,
        kind=ModelDeltaKind.TEXT,
        text="hi",
        occurred_at=UTC_NOW,
    )
    completion = ModelCompletion(
        request_id="req-1",
        operation_id="op-1",
        session_id="sess-1",
        stop_reason="stop",
        assistant_message=freeze_json_object({"role": "assistant", "content": "hi"}),
        usage=freeze_json_object(
            {"completion_tokens": 2, "prompt_tokens": 1, "total_tokens": 3}
        ),
        completed_at=UTC_NOW,
    )
    model_error = ModelError(
        request_id="req-1",
        operation_id="op-1",
        session_id="sess-1",
        code="timeout",
        message="timed out",
        occurred_at=UTC_NOW,
    )
    invocation = CanonicalToolInvocation(
        invocation_id="inv-1",
        tool_call_id="call-1",
        operation_id="op-1",
        session_id="sess-1",
        turn_id="turn-1",
        canonical_tool_name="workspace.read_file",
        arguments=freeze_json_object(
            {"path": "a.py", "operation_id": "domain-operation"}
        ),
        idempotency_key="idem-7",
        sequence=5,
        requested_at=UTC_NOW,
    )
    tool_ok = CanonicalToolResult(
        invocation_id="inv-1",
        tool_call_id="call-1",
        operation_id="op-1",
        session_id="sess-1",
        status="success",
        result_ref=_result_ref(),
        completed_at=UTC_NOW,
    )
    tool_err = CanonicalToolResult(
        invocation_id="inv-1",
        tool_call_id="call-1",
        operation_id="op-1",
        session_id="sess-1",
        status="error",
        error_code="handler",
        error_message="failed",
        completed_at=UTC_NOW,
    )
    snapshot = SnapshotCandidate(
        snapshot_id="snap-1",
        operation_id="op-1",
        session_id="sess-1",
        sequence=6,
        state_digest=DIGEST,
        created_at=UTC_NOW,
    )
    heartbeat = Heartbeat(
        runtime_instance_id="rt-1",
        session_id="sess-1",
        sequence=7,
        sent_at=UTC_NOW,
    )
    ack = RuntimeAcknowledgement(
        operation_id="op-1",
        session_id="sess-1",
        accepted=True,
        ack_for_type="runtime.start_turn",
        acknowledged_at=UTC_NOW,
    )

    from agent_runtime.protocol import (
        CancelFrame,
        CancelPayload,
        CloseSessionFrame,
        CloseSessionPayload,
        CompactFrame,
        CompactPayload,
        EnqueueFollowupFrame,
        EnqueueFollowupPayload,
        EnqueueSteeringFrame,
        EnqueueSteeringPayload,
        HeartbeatFrame,
        HeartbeatPayload,
        LifecyclePayload,
        MessageCompletedFrame,
        MessageStartedFrame,
        ModelCompletionFrame,
        ModelCompletionPayload,
        ModelDeltaFrame,
        ModelDeltaPayload,
        ModelErrorFrame,
        ModelErrorPayload,
        ModelSampleFrame,
        ModelSamplePayload,
        NavigateTreeFrame,
        NavigateTreePayload,
        QueueAcceptedFrame,
        QueueConsumedFrame,
        ResolveApprovalFrame,
        ResolveApprovalPayload,
        RestoreFrame,
        RestorePayload,
        RuntimeAckFrame,
        RuntimeAckPayload,
        SnapshotCandidateFrame,
        SnapshotCandidatePayload,
        StartTurnFrame,
        StartTurnPayload,
        ToolCompletedFrame,
        ToolErrorFrame,
        ToolErrorPayload,
        ToolInvokeFrame,
        ToolInvokePayload,
        ToolResultFrame,
        ToolResultPayload,
        ToolStartedFrame,
        TurnCompletedFrame,
        TurnFailedFrame,
        TurnStartedFrame,
    )

    common = {
        "frame_id": "frm-1",
        "correlation_id": "corr-1",
        "session_id": "sess-1",
        "operation_id": "op-1",
        "sequence": 0,
        "sent_at": UTC_NOW,
    }
    return [
        StartTurnFrame(**common, payload=StartTurnPayload(turn=turn)),
        CancelFrame(**common, payload=CancelPayload(cancel=cancel)),
        EnqueueSteeringFrame(
            **common, payload=EnqueueSteeringPayload(steering=steering)
        ),
        EnqueueFollowupFrame(
            **common, payload=EnqueueFollowupPayload(followup=followup)
        ),
        NavigateTreeFrame(**common, payload=NavigateTreePayload(navigate=navigate)),
        CompactFrame(**common, payload=CompactPayload(compact=compact)),
        ResolveApprovalFrame(
            **common, payload=ResolveApprovalPayload(resolution=resolution)
        ),
        RestoreFrame(
            **common,
            payload=RestorePayload(restore_sequence=0, snapshot_ref=_result_ref()),
        ),
        CloseSessionFrame(**common, payload=CloseSessionPayload(reason="closed")),
        ModelDeltaFrame(**common, payload=ModelDeltaPayload(delta=delta)),
        ModelCompletionFrame(
            **common, payload=ModelCompletionPayload(completion=completion)
        ),
        ModelErrorFrame(**common, payload=ModelErrorPayload(error=model_error)),
        ToolResultFrame(**common, payload=ToolResultPayload(result=tool_ok)),
        ToolErrorFrame(**common, payload=ToolErrorPayload(result=tool_err)),
        RuntimeAckFrame(**common, payload=RuntimeAckPayload(ack=ack)),
        ModelSampleFrame(**common, payload=ModelSamplePayload(request=model_request)),
        ToolInvokeFrame(**common, payload=ToolInvokePayload(invocation=invocation)),
        SnapshotCandidateFrame(
            **common, payload=SnapshotCandidatePayload(snapshot=snapshot)
        ),
        HeartbeatFrame(**common, payload=HeartbeatPayload(heartbeat=heartbeat)),
        TurnStartedFrame(**common, payload=LifecyclePayload(turn_id="turn-1")),
        TurnCompletedFrame(**common, payload=LifecyclePayload(turn_id="turn-1")),
        TurnFailedFrame(
            **common, payload=LifecyclePayload(turn_id="turn-1", detail="boom")
        ),
        MessageStartedFrame(**common, payload=LifecyclePayload(message_id="msg-1")),
        MessageCompletedFrame(**common, payload=LifecyclePayload(message_id="msg-1")),
        ToolStartedFrame(**common, payload=LifecyclePayload(tool_call_id="call-1")),
        ToolCompletedFrame(**common, payload=LifecyclePayload(tool_call_id="call-1")),
        QueueAcceptedFrame(**common, payload=LifecyclePayload(queue_entry_id="q-1")),
        QueueConsumedFrame(**common, payload=LifecyclePayload(queue_entry_id="q-1")),
    ]


@pytest.mark.parametrize("frame", _all_frames(), ids=lambda item: item.type.value)
def test_each_frame_type_round_trips(frame: object) -> None:
    raw = encode_frame(frame)
    restored = decode_frame(raw)
    assert restored == frame
    assert encode_frame(restored) == raw


def test_frame_type_inventory_matches_fixture_and_enum() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert set(fixture["frame_types"]) == FRAME_TYPES
    assert set(fixture["frame_types"]) == {item.value for item in FrameType}


def test_assistant_frames_are_pi_to_python_directed() -> None:
    # Commit 678758e added the assistant.* frames to the enum and to the
    # Node worker's direction sets; the registry's direction facts must
    # cover them too or importing worker_registry fails closed.
    from agent_runtime.worker_registry import PI_TO_PYTHON_FRAME_TYPES

    assert FrameType.ASSISTANT_TEXT_DELTA in PI_TO_PYTHON_FRAME_TYPES
    assert FrameType.ASSISTANT_MESSAGE_COMPLETED in PI_TO_PYTHON_FRAME_TYPES


def test_unknown_schema_version_and_type_fail_closed() -> None:
    with pytest.raises(ProtocolError, match="schema_version"):
        decode_frame(
            json.dumps(_envelope(schema_version="agent.pi.runtime.v0")).encode("utf-8")
        )
    with pytest.raises(ProtocolError, match="frame type"):
        decode_frame(json.dumps(_envelope(type="runtime.unknown")).encode("utf-8"))


def test_unknown_envelope_and_payload_fields_fail_closed() -> None:
    with pytest.raises(ProtocolError):
        decode_frame(json.dumps(_envelope(runtime_token="leak")).encode("utf-8"))
    bad_payload = _envelope(
        type=FrameType.RUNTIME_CLOSE_SESSION.value,
        payload={"reason": "closed", "extra": 1},
    )
    with pytest.raises(ProtocolError):
        decode_frame(json.dumps(bad_payload).encode("utf-8"))


def test_wrong_payload_and_illegal_sequence_attempt() -> None:
    with pytest.raises(ProtocolError):
        decode_frame(
            json.dumps(_envelope(payload={"not_reason": True})).encode("utf-8")
        )
    with pytest.raises(ProtocolError):
        decode_frame(json.dumps(_envelope(sequence=-1)).encode("utf-8"))
    turn_payload = {
        "turn": {
            "contract_kind": "command",
            "operation_id": "op-1",
            "turn_id": "turn-1",
            "session_id": "sess-1",
            "prompt_text": "x",
            "idempotency_key": "idem-1",
            "sequence": 0,
            "attempt": 0,
            "requested_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
        }
    }
    with pytest.raises(ProtocolError):
        decode_frame(
            json.dumps(
                _envelope(type=FrameType.RUNTIME_START_TURN.value, payload=turn_payload)
            ).encode("utf-8")
        )


def test_one_mib_limit_checked_before_json_decode() -> None:
    oversized = b"{" + (b"a" * (MAX_CONTROL_FRAME_BYTES)) + b"}"
    assert len(oversized) > MAX_CONTROL_FRAME_BYTES
    with pytest.raises(ProtocolError, match="before JSON decode"):
        decode_frame(oversized)


def test_multibyte_utf8_limit_uses_bytes_not_characters() -> None:
    # Each CJK char is 3 bytes; character count can stay under 1 MiB while bytes exceed it.
    chars_needed = (MAX_CONTROL_FRAME_BYTES // 3) + 1
    body = "你" * chars_needed
    raw = ("{" + body + "}").encode("utf-8")
    assert len(body) < MAX_CONTROL_FRAME_BYTES
    assert len(raw) > MAX_CONTROL_FRAME_BYTES
    with pytest.raises(ProtocolError, match="before JSON decode"):
        decode_frame(raw)


def test_exact_one_mib_boundary_is_accepted_for_size_gate() -> None:
    # Size gate allows == 1 MiB; JSON validity is a separate concern.
    raw = b"x" * MAX_CONTROL_FRAME_BYTES
    with pytest.raises(ProtocolError) as excinfo:
        decode_frame(raw)
    assert "before JSON decode" not in str(excinfo.value)


def test_non_utc_and_naive_timestamps_rejected() -> None:
    with pytest.raises(ProtocolError):
        decode_frame(
            json.dumps(_envelope(sent_at="2026-08-02T12:00:00")).encode("utf-8")
        )
    with pytest.raises(ProtocolError):
        decode_frame(
            json.dumps(
                _envelope(
                    sent_at=datetime(
                        2026, 8, 2, 12, 0, 0, tzinfo=timezone(timedelta(hours=8))
                    ).isoformat()
                )
            ).encode("utf-8")
        )


def test_value_domain_parity_cases_match_python_contract() -> None:
    for case, frame in _value_parity_frames():
        try:
            decoded = decode_frame(
                json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            )
            accepted = True
        except ProtocolError:
            decoded = None
            accepted = False
        assert accepted is case["accepted"], case["name"]
        if accepted:
            normalized = json.loads(encode_frame(decoded).decode("utf-8"))
            if "expected_value" in case:
                assert (
                    _get_json_path(normalized, case["path"]) == case["expected_value"]
                ), case["name"]


def test_model_grant_requires_explicit_nullable_base_url_on_wire() -> None:
    """The Python decoder must match TypeScript's exact grant shape guard."""

    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    grant = next(
        frame
        for frame in fixture["accepted_frames"]
        if frame["type"] == FrameType.MODEL_GRANT.value
    )
    grant["payload"]["grant"].pop("base_url")

    with pytest.raises(ProtocolError):
        decode_frame(json.dumps(grant, separators=(",", ":")).encode("utf-8"))


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("a" * 200, True),
        ("你" * 200, True),
        ("😀" * 101, True),
        ("a" * 201, False),
        ("你" * 201, False),
        ("😀" * 201, False),
    ],
)
def test_wire_id_limits_use_unicode_code_points(value: str, accepted: bool) -> None:
    raw = json.dumps(_envelope(frame_id=value), ensure_ascii=False).encode("utf-8")
    if accepted:
        assert decode_frame(raw).frame_id == value
    else:
        with pytest.raises(ProtocolError):
            decode_frame(raw)


def test_inline_large_result_rejected_result_ref_ok() -> None:
    huge = "x" * 70_000
    bad = {
        "contract_kind": "result",
        "invocation_id": "inv-1",
        "tool_call_id": "call-1",
        "operation_id": "op-1",
        "session_id": "sess-1",
        "status": "success",
        "inline_text": huge,
        "output": None,
        "result_ref": None,
        "error_code": None,
        "error_message": None,
        "completed_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
    }
    with pytest.raises((ProtocolError, ValidationError)):
        decode_frame(
            json.dumps(
                _envelope(type=FrameType.TOOL_RESULT.value, payload={"result": bad})
            ).encode("utf-8")
        )
    ok = {
        "contract_kind": "result",
        "invocation_id": "inv-1",
        "tool_call_id": "call-1",
        "operation_id": "op-1",
        "session_id": "sess-1",
        "status": "success",
        "inline_text": None,
        "output": None,
        "result_ref": {
            "ref_id": "res-1",
            "artifact_kind": "tool_output",
            "byte_length": 70000,
            "content_type": "text/plain",
            "digest_sha256": DIGEST,
        },
        "error_code": None,
        "error_message": None,
        "completed_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
    }
    frame = decode_frame(
        json.dumps(
            _envelope(type=FrameType.TOOL_RESULT.value, payload={"result": ok})
        ).encode("utf-8")
    )
    assert frame.type is FrameType.TOOL_RESULT
    assert frame.payload.result.result_ref is not None


def test_deterministic_serialization() -> None:
    frame = decode_frame(json.dumps(_envelope()).encode("utf-8"))
    first = encode_frame(frame)
    second = encode_frame(frame)
    assert first == second
    assert list(json.loads(first).keys()) == sorted(json.loads(first).keys())


def test_token_issue_verify_reject_revoke_rotate_and_non_leakage() -> None:
    authority = RuntimeTokenAuthority()
    issued = authority.issue(runtime_instance_id="rt-1", process_binding_id="proc-1")
    secret = issued.reveal()
    authority.verify(
        runtime_instance_id="rt-1", process_binding_id="proc-1", token=secret
    )
    with pytest.raises(ProtocolError, match="invalid runtime token"):
        authority.verify(
            runtime_instance_id="rt-1", process_binding_id="proc-1", token="wrong-token"
        )
    try:
        authority.verify(
            runtime_instance_id="rt-1", process_binding_id="proc-1", token="wrong-token"
        )
    except ProtocolError as exc:
        assert secret not in str(exc)
        assert secret not in repr(exc)
    assert secret not in repr(issued)
    assert secret not in str(issued)

    frame = decode_frame(json.dumps(_envelope()).encode("utf-8"))
    dumped = encode_frame(frame).decode("utf-8")
    assert "runtime_token" not in dumped
    assert secret not in dumped
    assert secret not in frame.model_dump_json()

    authority.revoke(runtime_instance_id="rt-1", process_binding_id="proc-1")
    with pytest.raises(ProtocolError):
        authority.verify(
            runtime_instance_id="rt-1", process_binding_id="proc-1", token=secret
        )

    rotated = authority.rotate(runtime_instance_id="rt-1", process_binding_id="proc-1")
    with pytest.raises(ProtocolError):
        authority.verify(
            runtime_instance_id="rt-1", process_binding_id="proc-1", token=secret
        )
    authority.verify(
        runtime_instance_id="rt-1", process_binding_id="proc-1", token=rotated
    )


def test_public_envelope_has_no_token_fields() -> None:
    assert "token" not in public_frame_field_names()
    assert "runtime_token" not in public_frame_field_names()


def test_golden_fixture_accept_reject_parity() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    for frame in fixture["accepted_frames"]:
        decoded = decode_frame(
            json.dumps(
                frame, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        )
        assert decoded.schema_version == SCHEMA_VERSION
        assert decoded.type.value == frame["type"]
    for case in fixture["rejected_cases"]:
        raw = json.dumps(
            case["frame"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        with pytest.raises(ProtocolError) as excinfo:
            decode_frame(raw)
        if case["reason_contains"]:
            assert case["reason_contains"] in str(excinfo.value)


def test_schema_driven_secrets_allow_usage_and_bearer_text() -> None:
    prompt = "Document that Authorization: Bearer tokens belong in headers, not frames."
    turn = TurnRequest(
        operation_id="op-1",
        turn_id="turn-1",
        session_id="sess-1",
        prompt_text=prompt,
        idempotency_key="idem-1",
        sequence=0,
        requested_at=UTC_NOW,
    )
    from agent_runtime.protocol import StartTurnFrame, StartTurnPayload

    frame = StartTurnFrame(
        frame_id="frm-1",
        correlation_id="corr-1",
        session_id="sess-1",
        operation_id="op-1",
        sequence=0,
        sent_at=UTC_NOW,
        payload=StartTurnPayload(turn=turn),
    )
    raw = encode_frame(frame)
    assert b"Authorization: Bearer" in raw
    restored = decode_frame(raw)
    assert restored.payload.turn.prompt_text == prompt

    usage_delta = ModelStreamDelta(
        request_id="req-1",
        operation_id="op-1",
        session_id="sess-1",
        sequence=1,
        kind=ModelDeltaKind.USAGE,
        usage=freeze_json_object(
            {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
        ),
        occurred_at=UTC_NOW,
    )
    from agent_runtime.protocol import ModelDeltaFrame, ModelDeltaPayload

    usage_frame = ModelDeltaFrame(
        frame_id="frm-2",
        correlation_id="corr-2",
        session_id="sess-1",
        operation_id="op-1",
        sequence=1,
        sent_at=UTC_NOW,
        payload=ModelDeltaPayload(delta=usage_delta),
    )
    assert (
        decode_frame(encode_frame(usage_frame)).payload.delta.usage["completion_tokens"]
        == 2
    )


def test_envelope_correlation_and_nested_required_fields() -> None:
    bad_session = _envelope(
        type=FrameType.RUNTIME_START_TURN.value,
        payload={
            "turn": {
                "contract_kind": "command",
                "operation_id": "op-1",
                "turn_id": "turn-1",
                "session_id": "other",
                "prompt_text": "x",
                "idempotency_key": "idem-1",
                "sequence": 0,
                "attempt": 1,
                "requested_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
            }
        },
    )
    with pytest.raises(ProtocolError, match="session_id"):
        decode_frame(json.dumps(bad_session).encode("utf-8"))
    with pytest.raises(ProtocolError):
        decode_frame(
            json.dumps(
                _envelope(type=FrameType.RUNTIME_START_TURN.value, payload={})
            ).encode("utf-8")
        )
    with pytest.raises(ProtocolError):
        decode_frame(
            json.dumps(
                _envelope(type=FrameType.RUNTIME_START_TURN.value, payload={"turn": {}})
            ).encode("utf-8")
        )


def test_utf8_byte_limits_and_large_structured_output_require_result_ref() -> None:
    huge_chars = "你" * 30_000  # > 65_536 UTF-8 bytes, fewer than 65_536 characters
    assert len(huge_chars) < 65_536
    assert len(huge_chars.encode("utf-8")) > 65_536
    with pytest.raises(ValidationError, match="UTF-8 bytes"):
        TurnRequest(
            operation_id="op-1",
            turn_id="turn-1",
            session_id="sess-1",
            prompt_text=huge_chars,
            idempotency_key="idem-1",
            sequence=0,
            requested_at=UTC_NOW,
        )
    large_output = {"blob": "x" * 70_000}
    with pytest.raises(ValidationError, match="result_ref"):
        CanonicalToolResult(
            invocation_id="inv-1",
            tool_call_id="call-1",
            operation_id="op-1",
            session_id="sess-1",
            status="success",
            output=freeze_json_object(large_output),
            completed_at=UTC_NOW,
        )


def test_reject_nan_infinity_json_constants() -> None:
    for constant in ("NaN", "Infinity", "-Infinity"):
        raw = (
            '{"schema_version":"agent.pi.runtime.v1","frame_id":"frm-1","correlation_id":"corr-1",'
            '"session_id":"sess-1","operation_id":"op-1","sequence":0,"type":"runtime.close_session",'
            f'"sent_at":"2026-08-02T04:00:00Z","payload":{{"reason":{constant}}}}}'
        ).encode()
        with pytest.raises(ProtocolError, match="non-standard JSON"):
            decode_frame(raw)


def test_golden_fixture_covers_all_frame_types() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    accepted_types = {frame["type"] for frame in fixture["accepted_frames"]}
    assert accepted_types == FRAME_TYPES
    assert len(fixture["accepted_frames"]) == 32


def test_nan_text_in_prompt_is_accepted() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    start = next(
        frame
        for frame in fixture["accepted_frames"]
        if frame["type"] == "runtime.start_turn"
    )
    assert "NaN" in start["payload"]["turn"]["prompt_text"]
    assert "Infinity" in start["payload"]["turn"]["prompt_text"]
    decode_frame(json.dumps(start, separators=(",", ":")).encode("utf-8"))


def test_missing_contract_kind_and_close_reason_rejected_on_wire() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    start = next(
        frame
        for frame in fixture["accepted_frames"]
        if frame["type"] == "runtime.start_turn"
    )
    close = next(
        frame
        for frame in fixture["accepted_frames"]
        if frame["type"] == "runtime.close_session"
    )
    missing_kind = json.loads(json.dumps(start))
    del missing_kind["payload"]["turn"]["contract_kind"]
    with pytest.raises(ProtocolError, match="contract_kind"):
        decode_frame(json.dumps(missing_kind, separators=(",", ":")).encode("utf-8"))
    missing_reason = json.loads(json.dumps(close))
    del missing_reason["payload"]["reason"]
    with pytest.raises(ProtocolError, match="reason"):
        decode_frame(json.dumps(missing_reason, separators=(",", ":")).encode("utf-8"))


def test_unsafe_wire_integer_rejected() -> None:
    from agent_runtime.contracts import MAX_SAFE_WIRE_INTEGER

    payload = _envelope(sequence=MAX_SAFE_WIRE_INTEGER + 2)
    with pytest.raises(ProtocolError):
        decode_frame(json.dumps(payload).encode("utf-8"))


def test_opaque_tool_arguments_operation_id_is_not_correlated() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    invoke = next(
        frame for frame in fixture["accepted_frames"] if frame["type"] == "tool.invoke"
    )
    assert (
        invoke["payload"]["invocation"]["arguments"]["operation_id"]
        == "domain-operation"
    )
    decode_frame(json.dumps(invoke, separators=(",", ":")).encode("utf-8"))


@pytest.mark.cross_language
def test_field_deletion_parity_with_typescript() -> None:
    """Field deletion and value-domain cases must match Python and TypeScript."""

    import tempfile

    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    repo_root = Path(__file__).resolve().parents[2]
    node_modules_root = Path(
        os.environ.get(
            "PI_RUNTIME_NODE_MODULES", str(repo_root / "client" / "node_modules")
        )
    )
    tsc_js = node_modules_root / "typescript" / "lib" / "tsc.js"
    protocol_ts = repo_root / "electron" / "pi-runtime" / "protocol.ts"
    if not tsc_js.is_file():
        message = (
            f"TypeScript compiler missing at {tsc_js}; run the dedicated Pi parity job"
        )
        if os.environ.get("PI_RUNTIME_REQUIRE_TYPESCRIPT") == "1":
            pytest.fail(message)
        pytest.skip(message)

    opaque = {"arguments", "output", "messages", "tools", "usage", "assistant_message"}

    def walk(value: object, path: str) -> list[str]:
        paths: list[str] = []
        if isinstance(value, dict):
            for key, nested in value.items():
                child = f"{path}.{key}" if path else key
                paths.append(child)
                if key in opaque:
                    continue
                paths.extend(walk(nested, child))
        elif isinstance(value, list):
            for index, nested in enumerate(value):
                paths.extend(walk(nested, f"{path}[{index}]"))
        return paths

    def delete_path(root: dict, dotted: str) -> dict:
        clone = json.loads(json.dumps(root))
        parts: list[str | int] = []
        token = ""
        i = 0
        while i < len(dotted):
            ch = dotted[i]
            if ch == ".":
                parts.append(token)
                token = ""
            elif ch == "[":
                if token:
                    parts.append(token)
                    token = ""
                end = dotted.index("]", i)
                parts.append(int(dotted[i + 1 : end]))
                i = end
            else:
                token += ch
            i += 1
        if token:
            parts.append(token)
        cursor: object = clone
        for part in parts[:-1]:
            cursor = cursor[part]  # type: ignore[index]
        del cursor[parts[-1]]  # type: ignore[index]
        return clone

    mutants: list[dict[str, object]] = []
    for frame_index, frame in enumerate(fixture["accepted_frames"]):
        for dotted in walk(frame, ""):
            mutant = delete_path(frame, dotted)
            try:
                decode_frame(json.dumps(mutant, separators=(",", ":")).encode("utf-8"))
                python_accepted = True
            except ProtocolError:
                python_accepted = False
            mutants.append(
                {
                    "frame_index": frame_index,
                    "path": dotted,
                    "python_accepted": python_accepted,
                    "frame": mutant,
                }
            )

    value_cases: list[dict[str, Any]] = []
    for case, frame in _value_parity_frames():
        try:
            decoded = decode_frame(
                json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            )
            python_accepted = True
            python_normalized = json.loads(encode_frame(decoded).decode("utf-8"))
        except ProtocolError:
            python_accepted = False
            python_normalized = None
        value_cases.append(
            {
                "name": case["name"],
                "path": case["path"],
                "expected_value": case.get("expected_value"),
                "python_accepted": python_accepted,
                "python_normalized": python_normalized,
                "frame": frame,
            }
        )

    with tempfile.TemporaryDirectory(prefix="pi-runtime-parity-") as temp:
        temp_path = Path(temp)
        src = temp_path / "src"
        out = temp_path / "out"
        src.mkdir()
        out.mkdir()
        (src / "protocol.ts").write_text(
            protocol_ts.read_text(encoding="utf-8"), encoding="utf-8"
        )
        # protocol.ts imports the frozen native-name golden from a
        # zero-import leaf module; the parity compile needs it alongside.
        native_names_ts = protocol_ts.parent / "native-tool-names.ts"
        (src / "native-tool-names.ts").write_text(
            native_names_ts.read_text(encoding="utf-8"), encoding="utf-8"
        )
        (temp_path / "tsconfig.json").write_text(
            json.dumps(
                {
                    "compilerOptions": {
                        "target": "ES2020",
                        "module": "CommonJS",
                        "moduleResolution": "node",
                        "strict": True,
                        "esModuleInterop": True,
                        "skipLibCheck": True,
                        "rootDir": "src",
                        "outDir": "out",
                        "types": ["node"],
                        "typeRoots": [str(node_modules_root / "@types")],
                    },
                    "include": ["src/protocol.ts"],
                }
            ),
            encoding="utf-8",
        )
        compiled = subprocess.run(
            ["node", str(tsc_js), "-p", str(temp_path / "tsconfig.json")],
            cwd=temp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert compiled.returncode == 0, compiled.stdout + compiled.stderr
        mutants_path = temp_path / "mutants.json"
        mutants_path.write_text(
            json.dumps(
                {
                    "deletions": [
                        {"path": m["path"], "frame": m["frame"]} for m in mutants
                    ],
                    "values": [
                        {
                            "name": item["name"],
                            "path": item["path"],
                            "expected_value": item["expected_value"],
                            "frame": item["frame"],
                        }
                        for item in value_cases
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        runner = temp_path / "run.js"
        runner.write_text(
            "\n".join(
                [
                    "const fs = require('fs');",
                    "const protocol = require('./out/protocol.js');",
                    "const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));",
                    "const deletionResults = cases.deletions.map((item) => {",
                    "  try { protocol.decodeFrame(Buffer.from(JSON.stringify(item.frame), 'utf8')); return { path: item.path, ts_accepted: true }; }",
                    "  catch (error) { return { path: item.path, ts_accepted: false }; }",
                    "});",
                    "const valueResults = cases.values.map((item) => {",
                    "  try {",
                    "    const decoded = protocol.decodeFrame(Buffer.from(JSON.stringify(item.frame), 'utf8'));",
                    "    return { name: item.name, ts_accepted: true, ts_normalized: JSON.parse(protocol.encodeFrame(decoded).toString('utf8')) };",
                    "  } catch (error) {",
                    "    return { name: item.name, ts_accepted: false, ts_normalized: null };",
                    "  }",
                    "});",
                    "process.stdout.write(JSON.stringify({ deletions: deletionResults, values: valueResults }));",
                ]
            ),
            encoding="utf-8",
        )
        node = subprocess.run(
            ["node", str(runner), str(mutants_path)],
            cwd=temp_path,
            capture_output=True,
            text=True,
            check=False,
            env=os.environ.copy(),
        )
        assert node.returncode == 0, node.stdout + node.stderr
        ts_results = json.loads(node.stdout)

    mismatches = []
    deletion_results = ts_results["deletions"]
    for python_case, ts_case in zip(mutants, deletion_results, strict=True):
        if python_case["python_accepted"] != ts_case["ts_accepted"]:
            mismatches.append(
                {
                    "path": python_case["path"],
                    "frame_index": python_case["frame_index"],
                    "python_accepted": python_case["python_accepted"],
                    "ts_accepted": ts_case["ts_accepted"],
                }
            )
    assert not mismatches, f"Python/TS field-deletion drift: {mismatches[:20]}"

    value_mismatches = []
    for python_case, ts_case in zip(value_cases, ts_results["values"], strict=True):
        if python_case["python_accepted"] != ts_case["ts_accepted"]:
            value_mismatches.append(
                {
                    "name": python_case["name"],
                    "python_accepted": python_case["python_accepted"],
                    "ts_accepted": ts_case["ts_accepted"],
                }
            )
            continue
        if (
            python_case["python_accepted"]
            and python_case["python_normalized"] != ts_case["ts_normalized"]
        ):
            value_mismatches.append(
                {
                    "name": python_case["name"],
                    "reason": "normalized frame differs",
                    "python_normalized": python_case["python_normalized"],
                    "ts_normalized": ts_case["ts_normalized"],
                }
            )
    assert (
        not value_mismatches
    ), f"Python/TS value-domain drift: {value_mismatches[:20]}"


def test_restore_state_requires_the_original_assistant_tool_call() -> None:
    invocation = CanonicalToolInvocation(
        invocation_id="inv-restore",
        tool_call_id="call-restore",
        operation_id="op-1",
        session_id="sess-1",
        turn_id="turn-1",
        canonical_tool_name="workspace.write_file",
        arguments=freeze_json_object({"file_path": "/workspace/a.py", "content": "x"}),
        idempotency_key="inv-restore",
        sequence=9,
        requested_at=UTC_NOW,
    )
    state = RuntimeRestoreState(
        messages=(
            freeze_json_object({"role": "user", "content": "write it"}),
            freeze_json_object(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "call-restore",
                            "name": "workspace.write_file",
                            "arguments": {
                                "file_path": "/workspace/a.py",
                                "content": "x",
                            },
                        }
                    ],
                }
            ),
        ),
        tools=(freeze_json_object({"name": "workspace.write_file"}),),
        pending_invocation=invocation,
    )
    assert state.pending_invocation.invocation_id == "inv-restore"
    with pytest.raises(ValidationError, match="pending canonical tool call"):
        RuntimeRestoreState(
            messages=(
                freeze_json_object({"role": "user", "content": "write it"}),
                freeze_json_object({"role": "assistant", "content": []}),
            ),
            pending_invocation=invocation,
        )


def test_protocol_import_guard_subprocess() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    script = """
import sys
forbidden = ("langgraph", "deepagents", "fastapi", "electron", "openai", "anthropic")
before = set(sys.modules)
import agent_runtime.protocol
after = set(sys.modules) - before
leaked = sorted(
    name for name in after
    if any(name == item or name.startswith(item + ".") for item in forbidden)
)
print("LEAKED=" + ",".join(leaked))
raise SystemExit(1 if leaked else 0)
"""
    import os

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(repo_root / "server")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
