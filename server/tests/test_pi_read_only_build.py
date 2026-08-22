"""Task 4 tests for Pi Build's canonical read-only Tool Gateway bridge."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.contracts import CanonicalToolInvocation
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.tool_bridge import PiToolBridge
from agent_session.repository import AgentSessionRepository

NOW = datetime(2026, 8, 4, 4, 0, tzinfo=UTC)


def _invocation(name: str, arguments: dict[str, object], *, invocation_id: str) -> CanonicalToolInvocation:
    return CanonicalToolInvocation(
        invocation_id=invocation_id,
        tool_call_id=f"call-{invocation_id}",
        operation_id="operation-1",
        session_id="session-1",
        turn_id="turn-1",
        canonical_tool_name=name,
        arguments=arguments,
        idempotency_key=f"key-{invocation_id}",
        sequence=0,
        requested_at=NOW,
    )


@pytest.mark.asyncio
async def test_read_file_and_search_use_the_canonical_gateway(tmp_path: Path) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("alpha\nneedle\nomega\n", encoding="utf-8")
    bridge = PiToolBridge.for_session(
        {
            "id": "session-1",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        },
        project_root=tmp_path,
    )

    read_result = await bridge.invoke(
        _invocation(
            "workspace.read_file",
            {"file_path": "/workspace/notes.txt", "offset": 0, "limit": 10},
            invocation_id="read-1",
        )
    )
    grep_result = await bridge.invoke(
        _invocation(
            "workspace.grep",
            {
                "path": "/workspace/",
                "pattern": "needle",
                "glob": "*.txt",
                "output_mode": "content",
            },
            invocation_id="grep-1",
        )
    )

    assert read_result.status == "success"
    assert read_result.output is not None
    assert read_result.output["content"] == "alpha\nneedle\nomega"
    assert grep_result.status == "success"
    assert grep_result.output is not None
    assert "notes.txt:needle" in grep_result.output["matches"]
    assert str(tmp_path) not in repr(read_result)
    assert str(tmp_path) not in repr(grep_result)


@pytest.mark.asyncio
async def test_git_read_is_gateway_bound_and_does_not_expose_project_root() -> None:
    project_root = Path(__file__).resolve().parents[2]
    bridge = PiToolBridge.for_session(
        {
            "id": "session-1",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        },
        project_root=project_root,
    )

    result = await bridge.invoke(
        _invocation("git.status", {}, invocation_id="git-1")
    )

    assert result.status == "success"
    assert result.output is not None
    assert str(project_root) not in repr(result)


@pytest.mark.asyncio
async def test_update_plan_is_a_canonical_session_tool_and_persists_one_public_event(tmp_path: Path) -> None:
    db_path = str(tmp_path / "plan.db")
    AgentSessionRepository(db_path).create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "running",
            "title": "plan",
            "metadata": {"workspace": {"id": "workspace-1"}},
        }
    )
    repository = AgentRuntimeRepository(db_path)
    bridge = PiToolBridge.for_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        },
        project_root=tmp_path,
        runtime_repository=repository,
    )

    assert "workflow.update_plan" in bridge.projection.tool_names
    result = await bridge.invoke(
        _invocation(
            "workflow.update_plan",
            {
                "plan_id": "plan-1",
                "steps": [
                    {"step_id": "step-1", "text": "Inspect", "status": "completed"},
                    {"step_id": "step-2", "text": "Implement", "status": "in_progress"},
                ],
            },
            invocation_id="plan-1",
        )
    )

    assert result.status == "success"
    outbox = repository.list_public_outbox("session-1")
    assert [item["event_type"] for item in outbox] == ["workflow.plan.updated.v1"]
    assert outbox[0]["payload"]["steps"][1]["status"] == "in_progress"


@pytest.mark.asyncio
async def test_write_and_execute_are_denied_without_touching_the_workspace(tmp_path: Path) -> None:
    source = tmp_path / "safe.txt"
    source.write_text("unchanged", encoding="utf-8")
    bridge = PiToolBridge.for_session(
        {
            "id": "session-1",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        },
        project_root=tmp_path,
    )

    write_result = await bridge.invoke(
        _invocation(
            "workspace.write_file",
            {"file_path": "/workspace/safe.txt", "content": "must not write"},
            invocation_id="write-1",
        )
    )
    execute_result = await bridge.invoke(
        _invocation("execute", {"command": "whoami"}, invocation_id="execute-1")
    )

    assert write_result.status == "error"
    assert execute_result.status == "error"
    assert source.read_text(encoding="utf-8") == "unchanged"
    assert "must not write" not in repr(write_result)
    assert "whoami" not in repr(execute_result)
