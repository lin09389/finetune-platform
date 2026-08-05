from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.contracts import CanonicalToolInvocation
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.tool_bridge import PiToolApprovalRequired, PiToolBridge

NOW = datetime(2026, 8, 5, 3, 0, tzinfo=UTC)


def _invocation(name: str, arguments: dict[str, object]) -> CanonicalToolInvocation:
    return CanonicalToolInvocation(
        invocation_id="mutation-1",
        tool_call_id="call-1",
        operation_id="operation-1",
        session_id="session-1",
        turn_id="turn-1",
        canonical_tool_name=name,
        arguments=arguments,
        idempotency_key="mutation-1",
        sequence=0,
        requested_at=NOW,
    )


@pytest.mark.asyncio
async def test_write_requires_approval_then_records_recoverable_mutation(tmp_path: Path) -> None:
    sessions_db = tmp_path / "mutation.db"
    from agent_session.repository import AgentSessionRepository

    AgentSessionRepository(str(sessions_db)).create_session(
        {"id": "session-1", "agent_id": "build", "status": "running", "title": "mutation", "metadata": {}}
    )
    repository = AgentRuntimeRepository(str(sessions_db))
    bridge = PiToolBridge.for_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "workspace": {"id": "workspace-1", "path": str(tmp_path)},
                "tool_projection": {"application": "controlled", "allowed_tools": ["workspace.write_file"]},
            },
        },
        project_root=tmp_path,
        runtime_repository=repository,
    )
    invocation = _invocation(
        "workspace.write_file",
        {"file_path": "/workspace/file.txt", "content": "new"},
    )
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="mutation-requested-1",
        operation_id="operation-1",
        event_type="invocation.requested",
        payload={"invocation": invocation.model_dump(mode="json")},
        invocation=invocation.model_dump(mode="json"),
    )
    with pytest.raises(PiToolApprovalRequired):
        await bridge.invoke(invocation)
    assert not (tmp_path / "file.txt").exists()

    result = await bridge.invoke(invocation, approved=True)
    assert result.status == "success"
    assert (tmp_path / "file.txt").read_text(encoding="utf-8") == "new"
    from agent_runtime.mutation_ledger import MutationLedger

    records = MutationLedger(repository, workspace_root=tmp_path, workspace_id="workspace-1").list_mutations("session-1")
    assert len(records) == 1
    assert records[0].status == "applied"


@pytest.mark.asyncio
async def test_execute_and_run_tests_remain_unprojected_when_command_boundary_is_unavailable(tmp_path: Path) -> None:
    bridge = PiToolBridge.for_session(
        {
            "id": "session-1",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "tool_projection": {
                    "application": "controlled",
                    "allowed_tools": ["workspace.execute", "workspace.run_tests"],
                },
            },
        },
        project_root=tmp_path / "missing-workspace",
    )
    assert bridge.projection.tool_names == ()
