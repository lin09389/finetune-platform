from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.command_boundary import ManagedCommandBoundary
from agent_runtime.contracts import CanonicalToolInvocation
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.tool_bridge import PiToolApprovalRequired, PiToolBridge
from agent_session.repository import AgentSessionRepository

NOW = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)


def _repository(tmp_path: Path) -> AgentRuntimeRepository:
    db_path = str(tmp_path / "managed-command.db")
    AgentSessionRepository(db_path).create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "running",
            "title": "managed command",
            "metadata": {},
        }
    )
    return AgentRuntimeRepository(db_path)


def _invocation(command: str, *, invocation_id: str = "command-1") -> CanonicalToolInvocation:
    return CanonicalToolInvocation(
        invocation_id=invocation_id,
        tool_call_id=f"call-{invocation_id}",
        operation_id="operation-1",
        session_id="session-1",
        turn_id="turn-1",
        canonical_tool_name="workspace.execute",
        arguments={"command": command, "timeout": 10},
        idempotency_key=invocation_id,
        sequence=1,
        requested_at=NOW,
    )


def _record_running(repository: AgentRuntimeRepository, invocation: CanonicalToolInvocation) -> None:
    repository.append_runtime_event(
        session_id=invocation.session_id,
        frame_id=f"requested-{invocation.invocation_id}",
        operation_id=invocation.operation_id,
        event_type="invocation.requested",
        payload={"invocation": invocation.model_dump(mode="json")},
        invocation={**invocation.model_dump(mode="json"), "status": "running"},
    )


def _bridge(tmp_path: Path, repository: AgentRuntimeRepository) -> PiToolBridge:
    return PiToolBridge.for_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "autonomy_mode": "safe_auto",
                "workspace": {"id": "workspace-1", "path": str(tmp_path)},
                "tool_projection": {
                    "application": "controlled",
                    "allowed_tools": ["workspace.execute", "workspace.run_tests"],
                },
            },
        },
        project_root=tmp_path,
        runtime_repository=repository,
    )


@pytest.mark.asyncio
async def test_execute_is_projected_only_through_the_managed_boundary_and_requires_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "provider-secret-must-not-reach-command"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("PI_RUNTIME_TOKEN", secret)
    script = tmp_path / "inspect_command.py"
    script.write_text(
        "import json, os\n"
        "print(json.dumps({'cwd_alias': os.getcwd(), "
        "'provider_present': os.getenv('OPENAI_API_KEY') is not None, "
        "'runtime_present': os.getenv('PI_RUNTIME_TOKEN') is not None}))\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script.name}"'
    repository = _repository(tmp_path)
    invocation = _invocation(command)
    _record_running(repository, invocation)
    bridge = _bridge(tmp_path, repository)

    assert bridge.projection.tool_names == (
        "workspace.execute",
        "workspace.run_tests",
    )
    with pytest.raises(PiToolApprovalRequired):
        await bridge.invoke(invocation)
    assert not any(
        item["event_type"] == "invocation.dispatched"
        for item in repository.list_journal("session-1")
    )

    result = await bridge.invoke(invocation, approved=True)
    assert result.status == "success"
    assert result.output is not None
    observed = json.loads(str(result.output["output"]).splitlines()[0])
    assert observed["provider_present"] is False
    assert observed["runtime_present"] is False
    assert observed["cwd_alias"] in {"/workspace", "[REDACTED_PATH]"}
    assert secret not in repr(result)
    dispatches = [
        item
        for item in repository.list_journal("session-1")
        if item["event_type"] == "invocation.dispatched"
    ]
    assert len(dispatches) == 1
    assert command not in json.dumps(dispatches, ensure_ascii=False)
    assert str(tmp_path) not in json.dumps(dispatches, ensure_ascii=False)
    public = repository.list_public_outbox("session-1")
    assert [item["event_type"] for item in public] == [
        "command.started.v1",
        "command.completed.v1",
    ]
    assert public[-1]["payload"]["exit_code"] == 0
    assert "inspect_command.py" in public[0]["payload"]["command"]
    assert str(tmp_path) not in json.dumps(public, ensure_ascii=False)


@pytest.mark.asyncio
async def test_command_output_is_bounded_and_workspace_paths_are_redacted(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    invocation = _invocation("ignored", invocation_id="bounded-output")
    _record_running(repository, invocation)
    boundary = ManagedCommandBoundary(repository, workspace_root=tmp_path, max_output_bytes=64)
    script = tmp_path / "large_output.py"
    script.write_text("import os\nprint(os.getcwd())\nprint('x' * 1000)\n", encoding="utf-8")

    result = await boundary.run(
        f'"{sys.executable}" "{script.name}"',
        10,
        invocation=invocation,
    )

    assert result.exit_code == 0
    assert result.truncated is True
    assert str(tmp_path) not in result.output
    assert "/workspace" in result.output
    assert len(result.output.encode("utf-8")) < 200


@pytest.mark.asyncio
async def test_timeout_terminates_the_entire_command_process_tree(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    invocation = _invocation("ignored", invocation_id="timeout-tree")
    _record_running(repository, invocation)
    child = tmp_path / "late_child.py"
    marker = tmp_path / "late-marker.txt"
    child.write_text(
        "import pathlib, time\n"
        "time.sleep(2)\n"
        "pathlib.Path('late-marker.txt').write_text('should not exist', encoding='utf-8')\n",
        encoding="utf-8",
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, 'late_child.py'])\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    boundary = ManagedCommandBoundary(repository, workspace_root=tmp_path)

    result = await boundary.run(
        f'"{sys.executable}" "{parent.name}"',
        1,
        invocation=invocation,
    )
    await __import__("asyncio").sleep(2.2)

    assert result.exit_code == 124
    assert "timed out" in result.output
    assert not marker.exists()
