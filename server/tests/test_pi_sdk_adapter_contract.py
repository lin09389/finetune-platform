"""Contract locks for Task 9's published-Pi adapters and Python authority seams."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from agent_runtime.contracts import (
    CanonicalToolInvocation,
    CanonicalToolResult,
    ModelRequest,
    SnapshotCandidate,
)
from agent_runtime.protocol import (
    ModelSampleFrame,
    SnapshotCandidateFrame,
    decode_frame,
    encode_frame,
)
from agent_runtime.tool_bridge import compile_pi_tool_projection


NOW = datetime(2026, 8, 9, tzinfo=UTC)


def _model_request(**overrides: object) -> ModelRequest:
    values: dict[str, object] = {
        "request_id": "request-1",
        "operation_id": "operation-1",
        "session_id": "session-1",
        "turn_id": "turn-1",
        "model_ref": "server-authoritative-model",
        "messages": ({"role": "user", "content": "hello"},),
        "tools": (),
        "idempotency_key": "request-key-1",
        "sequence": 0,
        "attempt": 1,
        "requested_at": NOW,
    }
    values.update(overrides)
    return ModelRequest(**values)


def _invocation(**overrides: object) -> CanonicalToolInvocation:
    values: dict[str, object] = {
        "invocation_id": "invocation-1",
        "tool_call_id": "call-1",
        "operation_id": "operation-1",
        "session_id": "session-1",
        "turn_id": "turn-1",
        "canonical_tool_name": "workspace.read_file",
        "arguments": {"path": "README.md"},
        "idempotency_key": "invocation-key-1",
        "sequence": 0,
        "attempt": 1,
        "requested_at": NOW,
    }
    values.update(overrides)
    return CanonicalToolInvocation(**values)


def test_model_authority_contract_is_opaque_and_strict() -> None:
    request = _model_request(model_ref="caller-supplied-value")
    assert request.model_ref == "caller-supplied-value"
    with pytest.raises(ValidationError):
        _model_request(unexpected_field="must-fail")
    with pytest.raises(ValidationError):
        _model_request(api_key="must-not-be-carried")


def test_canonical_tool_gateway_contract_is_exact_and_secret_free() -> None:
    invocation = _invocation()
    result = CanonicalToolResult(
        invocation_id=invocation.invocation_id,
        tool_call_id=invocation.tool_call_id,
        operation_id=invocation.operation_id,
        session_id=invocation.session_id,
        status="success",
        inline_text="bounded result",
        output={"truncation": {"truncated": False}, "diff": {"format": "unified"}},
        completed_at=NOW,
    )
    assert result.output is not None
    with pytest.raises(ValidationError):
        _invocation(extra="must-fail")
    with pytest.raises(ValidationError):
        _invocation(arguments={"path": "README.md", "authorization": "must-not-cross"})


def test_snapshot_candidate_wire_contract_round_trips_without_extra_state() -> None:
    candidate = SnapshotCandidate(
        snapshot_id="snapshot-1",
        operation_id="operation-1",
        session_id="session-1",
        sequence=3,
        state_digest="a" * 64,
        created_at=NOW,
    )
    frame = SnapshotCandidateFrame(
        frame_id="snapshot-frame-1",
        correlation_id="snapshot-1",
        session_id="session-1",
        operation_id="operation-1",
        sequence=3,
        sent_at=NOW,
        payload={"snapshot": candidate},
    )
    decoded = decode_frame(encode_frame(frame))
    assert decoded.payload.snapshot.state_digest == "a" * 64
    with pytest.raises(ValidationError):
        SnapshotCandidate(
            snapshot_id="snapshot-1",
            operation_id="operation-1",
            session_id="session-1",
            sequence=3,
            state_digest="a" * 64,
            created_at=NOW,
            hidden_reasoning="must-fail",
        )


def test_blocked_or_empty_persistent_tool_projection_never_falls_back_to_defaults() -> None:
    assert compile_pi_tool_projection({"metadata": {"pi_tool_projection": {"application": "blocked"}}}).tool_names == ()
    assert compile_pi_tool_projection({"metadata": {"pi_tool_projection": {"application": "none"}}}).tool_names == ()
    assert compile_pi_tool_projection({"metadata": {"pi_tool_projection": {"allowed_tools": ["unknown-tool"]}}}).tool_names == ()


def test_model_sample_wire_rejects_unknown_fields_and_preserves_v1_sequence() -> None:
    frame = ModelSampleFrame(
        frame_id="model-frame-1",
        correlation_id="request-1",
        session_id="session-1",
        operation_id="operation-1",
        sequence=0,
        sent_at=NOW,
        payload={"request": _model_request()},
    )
    decoded = decode_frame(encode_frame(frame))
    assert decoded.schema_version == "agent.pi.runtime.v1"
    assert decoded.sequence == 0
    with pytest.raises(ValidationError):
        ModelRequest.model_validate({**_model_request().model_dump(), "provider_secret": "must-fail"})
