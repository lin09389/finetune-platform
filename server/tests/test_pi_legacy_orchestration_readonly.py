from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from agent_runtime.tool_bridge import compile_pi_tool_projection
from agent_session.async_subagents import AsyncSubagentService
from agent_session.repository import AgentSessionRepository
from agent_session.service import AgentSessionService


def _pi_metadata() -> dict[str, object]:
    return {
        "runtime_provider": "pi",
        "runtime": "pi",
        "task_mode": "build",
        "tool_projection": {
            "application": "controlled",
            "allowed_tools": ["workspace.read_file", "workspace.write_file"],
        },
    }


def test_legacy_phase_projection_cannot_change_pi_gateway_catalog() -> None:
    canonical = _pi_metadata()
    with_legacy_phase = {
        **canonical,
        "phase_tool_projection": {
            "schema_version": "agent.execution.phase_projection.v1",
            "application": "blocked",
            "allowed_tools": [],
        },
    }

    assert compile_pi_tool_projection(with_legacy_phase) == compile_pi_tool_projection(canonical)
    assert compile_pi_tool_projection(with_legacy_phase).tool_names == (
        "workspace.read_file",
        "workspace.write_file",
    )


def test_pi_work_unit_reconcile_is_a_noop_for_historical_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    service = AgentSessionService(repository)
    session = repository.create_session(
        {
            "id": "pi-work-unit",
            "agent_id": "build",
            "title": "Pi historical WorkUnit",
            "project_path": str(tmp_path),
            "status": "running",
            "metadata": {
                **_pi_metadata(),
                "orchestration_mode": "controlled",
                "phase_boundary_driver": "typed_work_unit.v1",
                "work_unit_orchestration": {
                    "status": "active",
                    "plan_fingerprint": "b" * 64,
                    "work_unit_ids": ["wu-old"],
                },
            },
        }
    )
    called = False

    async def unexpected(*_args: object, **_kwargs: object) -> None:
        nonlocal called
        called = True
        raise AssertionError("Pi historical WorkUnit must not be reconciled")

    monkeypatch.setattr(service.work_unit_orchestrator, "reconcile", unexpected)

    asyncio.run(service.background_manager.reconcile_work_units(session["id"]))

    assert called is False
    assert repository.get_session(session["id"])["metadata"]["work_unit_orchestration"]["status"] == "active"


@pytest.mark.parametrize("task_mode", ["build", "train", "hybrid"])
def test_pi_async_subagent_recovery_leaves_historical_task_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_mode: str,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session(
        {
            "id": "pi-parent",
            "agent_id": "build",
            "title": "Pi parent",
            "project_path": str(tmp_path),
            "status": "running",
            "metadata": {**_pi_metadata(), "task_mode": task_mode},
        }
    )
    child = repository.create_session(
        {
            "id": "pi-child",
            "agent_id": "explore",
            "title": "historical child",
            "project_path": str(tmp_path),
            "status": "running",
            "metadata": {"parent_session_id": parent["id"], "async_subagent": True},
        }
    )
    task = repository.create_subtask(
        {
            "id": "pi-task",
            "parent_session_id": parent["id"],
            "child_session_id": child["id"],
            "agent_name": "explore",
            "status": "running",
            "input_json": {"description": "historical inspection"},
            "result_json": {"summary": "historical result"},
        }
    )
    service = AsyncSubagentService(repository, notify_event=lambda *_args: None, model_call=lambda _messages: "ok")
    scheduled: list[str] = []

    async def unexpected(task_id: str, *_args: object, **_kwargs: object) -> bool:
        scheduled.append(task_id)
        return True

    monkeypatch.setattr(service, "_schedule_task", unexpected)

    result = asyncio.run(service.recover_running_tasks())

    assert result["scheduled"] == 0
    assert scheduled == []
    assert repository.get_subtask(task["id"])["status"] == "running"
