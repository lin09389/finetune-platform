from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from agent_runtime.contracts import CanonicalToolInvocation
from agent_runtime.repository import AgentRuntimeRepository
from agent_session.repository import AgentSessionRepository


def test_dispatched_command_with_no_terminal_result_requires_manual_review(tmp_path: Path) -> None:
    db_path = str(tmp_path / "unknown-command.db")
    AgentSessionRepository(db_path).create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "running",
            "title": "unknown command",
            "metadata": {},
        }
    )
    repository = AgentRuntimeRepository(db_path)
    invocation = CanonicalToolInvocation(
        invocation_id="command-unknown",
        tool_call_id="call-command-unknown",
        operation_id="operation-1",
        session_id="session-1",
        turn_id="turn-1",
        canonical_tool_name="workspace.execute",
        arguments={"command": "opaque approved command"},
        idempotency_key="command-unknown",
        sequence=1,
        requested_at=datetime(2026, 8, 5, 6, 0, tzinfo=UTC),
    )
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="command-requested",
        operation_id="operation-1",
        event_type="invocation.requested",
        payload={"invocation": invocation.model_dump(mode="json")},
        invocation={**invocation.model_dump(mode="json"), "status": "running"},
    )
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="pi-command-dispatch-command-unknown",
        operation_id="operation-1",
        event_type="invocation.dispatched",
        payload={
            "invocation_id": invocation.invocation_id,
            "canonical_tool_name": invocation.canonical_tool_name,
            "boundary": "approved_local_process_v1",
        },
    )

    with repository.unit_of_work() as uow:
        write = uow.classify_and_record_recovery(
            session_id="session-1",
            frame_id="command-recovery",
            operation_id="operation-1",
            invocation_id=invocation.invocation_id,
            invocation_kind="mutating",
            invocation_outcome="unknown",
        )

    assert write.journal["payload"] == {
        "classification": "needs_manual_review",
        "action": "block_unknown_mutation_outcome",
        "invocation_id": invocation.invocation_id,
        "auto_retry": False,
    }
    assert repository.get_invocation(invocation.invocation_id)["status"] == "running"
    assert not any(
        item["event_type"] == "invocation.requested"
        and item["frame_id"] != "command-requested"
        for item in repository.list_journal("session-1")
    )
