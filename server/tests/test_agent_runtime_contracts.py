"""Strict domain-contract tests for provider-neutral Agent Runtime DTOs."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

import pytest
from agent_runtime.contracts import (
    DOMAIN_MODEL_TYPES,
    MAX_SAFE_WIRE_INTEGER,
    SCHEMA_VERSION,
    ApprovalDecision,
    ApprovalResolutionRef,
    ApprovalSuspensionRef,
    CancellationRequest,
    CancelReason,
    CanonicalToolInvocation,
    CanonicalToolResult,
    ContractKind,
    FollowUpCommand,
    Heartbeat,
    ModelCompletion,
    ModelDeltaKind,
    ModelError,
    ModelRequest,
    ModelStreamDelta,
    PiSessionStateEvent,
    PlatformSessionState,
    ResultArtifactKind,
    ResultRef,
    RuntimeAcknowledgement,
    RuntimeBinding,
    RuntimeCapabilities,
    RuntimeIdentity,
    SequentialToolExecutionContract,
    SnapshotCandidate,
    SteeringCommand,
    TaskMode,
    ToolExecutionMode,
    TurnRequest,
    freeze_json_object,
)
from pydantic import ValidationError

UTC_NOW = datetime(2026, 8, 2, 4, 0, 0, tzinfo=UTC)
DIGEST = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _result_ref() -> ResultRef:
    return ResultRef(
        ref_id="res-1",
        artifact_kind=ResultArtifactKind.TOOL_OUTPUT,
        byte_length=128,
        content_type="text/plain",
        digest_sha256=DIGEST,
    )


def _binding() -> RuntimeBinding:
    return RuntimeBinding(
        binding_id="bind-1",
        session_id="sess-1",
        runtime=RuntimeIdentity(
            runtime_version="0.83.0",
            instance_id="rt-1",
            process_binding_id="proc-1",
        ),
        negotiated_capabilities=RuntimeCapabilities(),
        bound_at=UTC_NOW,
    )


def _all_domain_instances() -> list[object]:
    return [
        _result_ref(),
        RuntimeCapabilities(),
        RuntimeIdentity(runtime_version="0.83.0", instance_id="rt-1", process_binding_id="proc-1"),
        _binding(),
        SequentialToolExecutionContract(),
        TurnRequest(
            operation_id="op-1",
            turn_id="turn-1",
            session_id="sess-1",
            prompt_text="inspect workspace",
            idempotency_key="idem-turn-1",
            sequence=0,
            requested_at=UTC_NOW,
        ),
        ModelRequest(
            request_id="req-1",
            operation_id="op-1",
            session_id="sess-1",
            turn_id="turn-1",
            model_ref="build-default",
            messages=(freeze_json_object({"role": "user", "content": "hi"}),),
            idempotency_key="idem-model-1",
            sequence=1,
            requested_at=UTC_NOW,
        ),
        ModelStreamDelta(
            request_id="req-1",
            operation_id="op-1",
            session_id="sess-1",
            sequence=2,
            kind=ModelDeltaKind.TEXT,
            text="hello",
            occurred_at=UTC_NOW,
        ),
        ModelCompletion(
            request_id="req-1",
            operation_id="op-1",
            session_id="sess-1",
            stop_reason="stop",
            assistant_message=freeze_json_object({"role": "assistant", "content": "hello"}),
            completed_at=UTC_NOW,
        ),
        ModelError(
            request_id="req-1",
            operation_id="op-1",
            session_id="sess-1",
            code="provider_timeout",
            message="timed out",
            occurred_at=UTC_NOW,
        ),
        CanonicalToolInvocation(
            invocation_id="inv-1",
            tool_call_id="call-1",
            operation_id="op-1",
            session_id="sess-1",
            turn_id="turn-1",
            canonical_tool_name="workspace.read_file",
            arguments=freeze_json_object({"path": "README.md"}),
            idempotency_key="idem-tool-1",
            sequence=3,
            requested_at=UTC_NOW,
        ),
        CanonicalToolResult(
            invocation_id="inv-1",
            tool_call_id="call-1",
            operation_id="op-1",
            session_id="sess-1",
            status="success",
            result_ref=_result_ref(),
            completed_at=UTC_NOW,
        ),
        ApprovalSuspensionRef(
            approval_id="apr-1",
            invocation_id="inv-1",
            tool_call_id="call-1",
            operation_id="op-1",
            session_id="sess-1",
            reason="policy ask",
            suspended_at=UTC_NOW,
        ),
        ApprovalResolutionRef(
            approval_id="apr-1",
            invocation_id="inv-1",
            tool_call_id="call-1",
            operation_id="op-1",
            session_id="sess-1",
            decision=ApprovalDecision.APPROVE,
            idempotency_key="idem-apr-1",
            resolved_at=UTC_NOW,
        ),
        SteeringCommand(
            command_id="steer-1",
            operation_id="op-2",
            session_id="sess-1",
            text="focus on tests",
            idempotency_key="idem-steer-1",
            sequence=4,
            queued_at=UTC_NOW,
        ),
        FollowUpCommand(
            command_id="follow-1",
            operation_id="op-3",
            session_id="sess-1",
            text="then summarize",
            idempotency_key="idem-follow-1",
            sequence=5,
            queued_at=UTC_NOW,
        ),
        CancellationRequest(
            operation_id="op-4",
            session_id="sess-1",
            target_operation_id="op-1",
            reason=CancelReason.USER,
            idempotency_key="idem-cancel-1",
            requested_at=UTC_NOW,
        ),
        SnapshotCandidate(
            snapshot_id="snap-1",
            operation_id="op-1",
            session_id="sess-1",
            sequence=6,
            state_digest=DIGEST,
            result_ref=_result_ref(),
            created_at=UTC_NOW,
        ),
        PlatformSessionState(
            session_id="sess-1",
            operation_id="op-1",
            turn_id="turn-1",
            leaf_id="entry-1",
            entries=(freeze_json_object({"id": "entry-1", "type": "message"}),),
            branch=(freeze_json_object({"id": "entry-1", "parentId": None}),),
            tree=(freeze_json_object({"id": "entry-1", "type": "message"}),),
            model=freeze_json_object({"provider": "test", "modelId": "build-default"}),
            thinking_level="low",
            resource_manifest_digest=DIGEST,
            workspace_id="workspace-1",
            approval_policy_version="policy-1",
        ),
        PiSessionStateEvent(
            session_id="sess-1",
            operation_id="op-1",
            phase="journal",
            native_event="entry_appended",
            state_digest=DIGEST,
            state=PlatformSessionState(
                session_id="sess-1",
                operation_id="op-1",
                turn_id="turn-1",
                leaf_id="entry-1",
                entries=(freeze_json_object({"id": "entry-1", "type": "message"}),),
                branch=(freeze_json_object({"id": "entry-1", "parentId": None}),),
                tree=(freeze_json_object({"id": "entry-1", "type": "message"}),),
                model=freeze_json_object({"provider": "test", "modelId": "build-default"}),
                thinking_level="low",
                resource_manifest_digest=DIGEST,
                workspace_id="workspace-1",
                approval_policy_version="policy-1",
            ),
        ),
        Heartbeat(
            runtime_instance_id="rt-1",
            session_id="sess-1",
            sequence=7,
            sent_at=UTC_NOW,
        ),
        RuntimeAcknowledgement(
            operation_id="op-1",
            session_id="sess-1",
            accepted=True,
            ack_for_type="runtime.start_turn",
            acknowledged_at=UTC_NOW,
        ),
    ]


@pytest.mark.parametrize("instance", _all_domain_instances(), ids=lambda item: type(item).__name__)
def test_domain_dto_round_trip(instance: object) -> None:
    model = type(instance)
    restored = model.model_validate_json(instance.model_dump_json())
    assert restored == instance
    assert restored.model_dump(mode="json") == json.loads(instance.model_dump_json())


def test_all_declared_domain_types_are_covered() -> None:
    covered = {type(item) for item in _all_domain_instances()}
    assert covered == set(DOMAIN_MODEL_TYPES)


@pytest.mark.parametrize("instance", _all_domain_instances(), ids=lambda item: type(item).__name__)
def test_strict_frozen_extra_forbid(instance: object) -> None:
    model = type(instance)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        model.model_validate({**instance.model_dump(mode="json"), "unexpected": True})
    first_field = next(iter(model.model_fields))
    with pytest.raises(ValidationError):
        instance.__setattr__(first_field, "mutated")


def test_build_only_runtime_binding_and_sequential_tools() -> None:
    binding = _binding()
    assert binding.task_mode is TaskMode.BUILD
    assert binding.protocol_version == SCHEMA_VERSION
    assert binding.negotiated_capabilities.tool_execution == ToolExecutionMode.SEQUENTIAL
    assert SequentialToolExecutionContract().mode == "sequential"
    assert SequentialToolExecutionContract().max_in_flight == 1
    with pytest.raises(ValidationError):
        RuntimeBinding.model_validate(
            {
                **binding.model_dump(mode="json"),
                "task_mode": "train",
            }
        )
    with pytest.raises(ValidationError):
        RuntimeCapabilities.model_validate(
            {
                **RuntimeCapabilities().model_dump(mode="json"),
                "tool_execution": "parallel",
            }
        )


def test_stable_ids_sequence_attempt_idempotency_and_utc() -> None:
    turn = TurnRequest(
        operation_id="op-1",
        turn_id="turn-1",
        session_id="sess-1",
        prompt_text="go",
        idempotency_key="idem-1",
        sequence=0,
        attempt=2,
        requested_at=UTC_NOW,
    )
    assert turn.operation_id == "op-1"
    assert turn.sequence == 0
    assert turn.attempt == 2
    assert turn.idempotency_key == "idem-1"
    with pytest.raises(ValidationError):
        TurnRequest.model_validate({**turn.model_dump(mode="json"), "sequence": -1})
    with pytest.raises(ValidationError):
        TurnRequest.model_validate({**turn.model_dump(mode="json"), "attempt": 0})
    with pytest.raises(ValidationError, match="UTC"):
        TurnRequest.model_validate(
            {
                **turn.model_dump(mode="json"),
                "requested_at": datetime(2026, 8, 2, 12, 0, 0).isoformat(),
            }
        )
    with pytest.raises(ValidationError, match="UTC"):
        TurnRequest.model_validate(
            {
                **turn.model_dump(mode="json"),
                "requested_at": datetime(2026, 8, 2, 12, 0, 0, tzinfo=timezone(timedelta(hours=8))).isoformat(),
            }
        )


@pytest.mark.parametrize(
    ("timestamp", "normalized"),
    [
        ("2026-08-02T04:00:00Z", "2026-08-02T04:00:00Z"),
        ("2026-08-02T04:00:00+00:00", "2026-08-02T04:00:00Z"),
        ("2024-02-29T04:00:00.123Z", "2024-02-29T04:00:00.123000Z"),
        ("2024-02-29T04:00:00.123456+00:00", "2024-02-29T04:00:00.123456Z"),
    ],
)
def test_rfc3339_utc_subset_accepts_valid_calendar_values(timestamp: str, normalized: str) -> None:
    turn = TurnRequest(
        operation_id="op-1",
        turn_id="turn-1",
        session_id="sess-1",
        prompt_text="go",
        idempotency_key="idem-1",
        sequence=0,
        requested_at=timestamp,
    )
    assert json.loads(turn.model_dump_json())["requested_at"] == normalized


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-02-30T04:00:00Z",
        "2026-08-02T04:00:00+08:00",
        "2026-08-02T04:00:00",
        "2026-08-02T04:00:00.1234567Z",
    ],
)
def test_rfc3339_utc_subset_rejects_invalid_calendar_or_timezone_values(timestamp: str) -> None:
    with pytest.raises(ValidationError):
        TurnRequest(
            operation_id="op-1",
            turn_id="turn-1",
            session_id="sess-1",
            prompt_text="go",
            idempotency_key="idem-1",
            sequence=0,
            requested_at=timestamp,
        )


@pytest.mark.parametrize(
    "value",
    [
        {"sequence": MAX_SAFE_WIRE_INTEGER, "count": -MAX_SAFE_WIRE_INTEGER, "custom": "9007199254740993"},
        {"nested": [{"custom": MAX_SAFE_WIRE_INTEGER}]},
    ],
)
def test_opaque_json_integer_boundaries_are_recursive(value: dict[str, object]) -> None:
    frozen = freeze_json_object(value)
    assert "custom" in frozen or "nested" in frozen

    with pytest.raises(ValueError, match="MAX_SAFE_INTEGER"):
        freeze_json_object({"nested": [{"custom": MAX_SAFE_WIRE_INTEGER + 1}]})
    with pytest.raises(ValueError, match="MAX_SAFE_INTEGER"):
        freeze_json_object({"count": -MAX_SAFE_WIRE_INTEGER - 1})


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
def test_id_limits_use_unicode_code_points(value: str, accepted: bool) -> None:
    data = {
        "operation_id": value,
        "turn_id": "turn-1",
        "session_id": "sess-1",
        "prompt_text": "go",
        "idempotency_key": "idem-1",
        "sequence": 0,
        "requested_at": UTC_NOW,
    }
    if accepted:
        assert TurnRequest(**data).operation_id == value
    else:
        with pytest.raises(ValidationError):
            TurnRequest(**data)


def test_result_ref_and_nested_immutability() -> None:
    invocation = CanonicalToolInvocation(
        invocation_id="inv-1",
        tool_call_id="call-1",
        operation_id="op-1",
        session_id="sess-1",
        turn_id="turn-1",
        canonical_tool_name="workspace.read_file",
        arguments=freeze_json_object({"path": "a.py", "nested": {"ok": True}}),
        idempotency_key="idem-1",
        sequence=0,
        requested_at=UTC_NOW,
    )
    assert isinstance(invocation.arguments, Mapping)
    assert isinstance(invocation.arguments, MappingProxyType)
    with pytest.raises(TypeError):
        invocation.arguments["path"] = "mutated"  # type: ignore[index]
    nested = invocation.arguments["nested"]
    assert isinstance(nested, MappingProxyType)
    with pytest.raises(TypeError):
        nested["ok"] = False  # type: ignore[index]
    result = CanonicalToolResult(
        invocation_id="inv-1",
        tool_call_id="call-1",
        operation_id="op-1",
        session_id="sess-1",
        status="success",
        result_ref=_result_ref(),
        completed_at=UTC_NOW,
    )
    assert result.result_ref is not None
    assert result.result_ref.ref_id == "res-1"


def test_secret_fields_and_wrong_types_fail_closed() -> None:
    with pytest.raises(ValidationError):
        Heartbeat.model_validate(
            {
                "runtime_instance_id": "rt-1",
                "sequence": 0,
                "sent_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
                "token": "secret",
            }
        )
    with pytest.raises(ValidationError):
        CanonicalToolInvocation.model_validate(
            {
                "invocation_id": "inv-1",
                "tool_call_id": "call-1",
                "operation_id": "op-1",
                "session_id": "sess-1",
                "turn_id": "turn-1",
                "canonical_tool_name": "workspace.read_file",
                "arguments": {"api_key": "sk-test"},
                "idempotency_key": "idem-1",
                "sequence": 0,
                "requested_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
            }
        )
    # Usage counters containing the substring "token" remain legal.
    usage = ModelStreamDelta(
        request_id="req-1",
        operation_id="op-1",
        session_id="sess-1",
        sequence=0,
        kind=ModelDeltaKind.USAGE,
        usage=freeze_json_object({"completion_tokens": 2, "prompt_tokens": 1, "total_tokens": 3}),
        occurred_at=UTC_NOW,
    )
    assert usage.usage is not None
    assert usage.usage["completion_tokens"] == 2
    with pytest.raises(ValidationError):
        Heartbeat.model_validate(
            {
                "runtime_instance_id": "rt-1",
                "sequence": "0",
                "sent_at": UTC_NOW.isoformat().replace("+00:00", "Z"),
            }
        )


def test_contract_kinds_are_explicit() -> None:
    assert TurnRequest.model_fields["contract_kind"].default is ContractKind.COMMAND
    assert ModelRequest.model_fields["contract_kind"].default is ContractKind.REQUEST
    assert ModelStreamDelta.model_fields["contract_kind"].default is ContractKind.EVENT
    assert RuntimeAcknowledgement.model_fields["contract_kind"].default is ContractKind.ACKNOWLEDGEMENT
    assert CanonicalToolResult.model_fields["contract_kind"].default is ContractKind.RESULT


def test_provider_neutral_import_guard() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    script = """
import sys
forbidden_prefixes = (
    "langgraph",
    "deepagents",
    "fastapi",
    "electron",
    "openai",
    "anthropic",
    "httpx",
    "aiohttp",
)
before = set(sys.modules)
import agent_runtime.contracts
import agent_runtime.protocol
after = set(sys.modules) - before
leaked = sorted(
    name for name in after
    if name == "electron" or any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden_prefixes)
)
print("LEAKED=" + ",".join(leaked))
raise SystemExit(1 if leaked else 0)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        env={**dict(**{k: v for k, v in __import__("os").environ.items() if k != "PYTHONPATH"}), "PYTHONPATH": str(repo_root / "server")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "LEAKED=" in result.stdout
    assert result.stdout.strip().endswith("LEAKED=")
