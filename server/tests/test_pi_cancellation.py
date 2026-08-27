from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.approval_resume import PiApprovalStale
from agent_runtime.pi_provider import PiRuntimeProvider
from agent_runtime.protocol import decode_frame
from agent_runtime.reducer import ReducerConflict, replay_events

from tests.test_pi_steering_queue import _FakeCloudProviderRepository, _runtime, _start

NOW = datetime(2026, 8, 8, 4, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a stable, non-secret provider record for native Pi grants."""

    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


def _invocation(
    handle: object, invocation_id: str, *, status: str
) -> dict[str, object]:
    return {
        "invocation_id": invocation_id,
        "tool_call_id": f"call-{invocation_id}",
        "operation_id": handle.operation_id,
        "session_id": "session-1",
        "turn_id": handle.turn_id,
        "canonical_tool_name": "workspace.write_file",
        "arguments": {"file_path": "/workspace/result.txt", "content": "data"},
        "idempotency_key": f"idem-{invocation_id}",
        "sequence": 1,
        "attempt": 1,
        "requested_at": NOW,
        "status": status,
    }


@pytest.mark.asyncio
async def test_cancel_atomically_invalidates_queue_approval_part_and_invocations(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    queued = await provider.enqueue_steering(
        "session-1", "Stop and report.", idempotency_key="cancel-steer"
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)

    pending = _invocation(handle, "inv-pending", status="requested")
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="pending-invocation-frame",
        operation_id=handle.operation_id,
        event_type="invocation.requested",
        payload={"invocation": pending},
        invocation=pending,
    )
    _, part = repository.suspend_tool_approval(
        session_id="session-1",
        frame_id="pending-approval-frame",
        operation_id=handle.operation_id,
        invocation_id="inv-pending",
        approval={
            "approval_id": "approval-pending",
            "invocation_id": "inv-pending",
            "tool_call_id": "call-inv-pending",
            "canonical_tool_name": "workspace.write_file",
            "decision": "pending",
        },
        title="Permission",
        content="Allow the write?",
        public_event={
            "event_type": "approval.pending",
            "message": "Permission required",
            "payload": {
                "approval_id": "approval-pending",
                "invocation_id": "inv-pending",
            },
        },
    )
    running = _invocation(handle, "inv-running", status="running")
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="running-invocation-frame",
        operation_id=handle.operation_id,
        event_type="invocation.requested",
        payload={"invocation": running},
        invocation=running,
    )

    result = await provider.cancel_turn("session-1")
    assert result["status"] == "interrupted"
    cancel_frame = registry.require("runtime-1").connection.pop_outbound(0.1)
    assert decode_frame(cancel_frame).type.value == "runtime.cancel"
    assert (
        repository.get_queue("session-1", queued["queue_entry_id"])["state"]
        == "cancelled"
    )
    assert repository.get_invocation("inv-pending")["status"] == "cancelled"
    assert repository.get_invocation("inv-running")["status"] == "unknown"
    assert (
        repository.get_invocation("inv-running")["recovery_class"]
        == "needs_manual_review"
    )
    assert repository.get_approval("approval-pending")["decision"] == "reject"
    assert repository.get_part(part["id"])["status"] == "blocked"
    assert repository.get_session("session-1")["status"] == "interrupted"

    with pytest.raises(PiApprovalStale):
        provider.prepare_approval(part["id"], approved=True)
    with pytest.raises(TimeoutError):
        registry.require("runtime-1").connection.pop_outbound(0.02)


@pytest.mark.asyncio
async def test_cancel_is_idempotent_and_does_not_resurrect_terminal_state(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    await _start(provider, registry)
    await provider.cancel_turn("session-1")
    registry.require("runtime-1").connection.pop_outbound(0.1)
    count = len(repository.list_journal("session-1"))

    restarted = PiRuntimeProvider(registry=registry, repository=repository)
    result = await restarted.cancel_turn("session-1")
    assert result["status"] == "interrupted"
    assert len(repository.list_journal("session-1")) == count
    assert repository.get_session("session-1")["status"] == "interrupted"


@pytest.mark.asyncio
async def test_cancel_failure_rolls_back_approval_and_terminal_projection_together(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    queued = await provider.enqueue_steering(
        "session-1", "Stop safely.", idempotency_key="rollback-steer"
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)
    pending = _invocation(handle, "inv-rollback", status="requested")
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="rollback-invocation-frame",
        operation_id=handle.operation_id,
        event_type="invocation.requested",
        payload={"invocation": pending},
        invocation=pending,
    )
    _, part = repository.suspend_tool_approval(
        session_id="session-1",
        frame_id="rollback-approval-frame",
        operation_id=handle.operation_id,
        invocation_id="inv-rollback",
        approval={
            "approval_id": "approval-rollback",
            "invocation_id": "inv-rollback",
            "tool_call_id": "call-inv-rollback",
            "canonical_tool_name": "workspace.write_file",
            "decision": "pending",
        },
        title="Permission",
        content="Allow the write?",
        public_event={
            "event_type": "approval.pending",
            "message": "Permission required",
            "payload": {},
        },
    )

    def fail_after_cancellation_applied(step: str) -> None:
        if step == "cancellation_applied":
            raise RuntimeError("injected cancellation failure")

    with pytest.raises(
        RuntimeError, match="injected cancellation failure"
    ), repository.unit_of_work(failure_injector=fail_after_cancellation_applied) as uow:
        uow.cancel_turn(
            session_id="session-1",
            frame_id="rollback-cancel-frame",
            operation_id="rollback-cancel-operation",
            idempotency_key="rollback-cancel-key",
            target_operation_id=handle.operation_id,
            target_turn_id=handle.turn_id,
            payload={"cancel": {"reason": "user"}},
            public_event={
                "event_type": "turn.failed",
                "message": "Pi turn cancelled",
                "payload": {},
            },
        )

    assert (
        repository.get_queue("session-1", queued["queue_entry_id"])["state"]
        == "accepted"
    )
    assert repository.get_invocation("inv-rollback")["status"] == "pending_approval"
    assert repository.get_approval("approval-rollback")["decision"] == "pending"
    assert repository.get_part(part["id"])["status"] == "pending"
    assert repository.get_session("session-1")["status"] == "waiting_approval"
    assert all(
        event["frame_id"] != "rollback-cancel-frame"
        for event in repository.list_journal("session-1")
    )


def test_reducer_replays_queue_and_terminal_cancellation_deterministically() -> None:
    def event(
        sequence: int, event_type: str, payload: dict[str, object], frame_id: str
    ) -> dict[str, object]:
        return {
            "session_id": "session-1",
            "operation_id": "operation-1",
            "sequence": sequence,
            "frame_id": frame_id,
            "event_type": event_type,
            "payload": payload,
        }

    accepted = event(
        0,
        "queue.accepted",
        {
            "queue_entry_id": "queue-1",
            "command_id": "command-1",
            "idempotency_key": "idem-1",
            "kind": "steering",
            "state": "accepted",
        },
        "queue-accepted-1",
    )
    cancelled = event(
        1,
        "queue.cancelled",
        {
            "queue_entry_id": "queue-1",
            "command_id": "command-1",
            "idempotency_key": "idem-1",
            "kind": "steering",
            "state": "cancelled",
        },
        "queue-cancelled-1",
    )
    terminal = event(
        2,
        "runtime.cancellation.applied",
        {
            "status": "interrupted",
            "turn_id": "turn-1",
            "target_operation_id": "operation-1",
            "queue_entry_ids": ["queue-1"],
            "invocation_ids": ["inv-1"],
        },
        "cancel-applied-1",
    )
    state = replay_events([accepted, cancelled, terminal], session_id="session-1")
    assert state["status"] == "interrupted"
    assert state["queue"]["queue-1"]["state"] == "cancelled"
    assert state["recovery"]["cancellation"]["target_operation_id"] == "operation-1"
    assert (
        replay_events([accepted, cancelled, terminal], session_id="session-1") == state
    )

    with pytest.raises(ReducerConflict):
        replay_events(
            [
                accepted,
                cancelled,
                event(
                    2,
                    "queue.consumed",
                    {"queue_entry_id": "queue-1", "state": "consumed"},
                    "queue-consumed-after-cancel",
                ),
            ],
            session_id="session-1",
        )
