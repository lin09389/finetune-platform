from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from agent_session.agent_registry import AgentRegistry
from agent_session.models import (
    AgentExecutionPlanRecoverRequest,
    AgentPromptRequest,
    AgentSessionCreate,
)
from agent_session.repository import AgentSessionRepository
from agent_session.runtime_contract import (
    PI_BUILD_PROMPT,
    AgentRuntimeContract,
    build_system_prompt,
)
from agent_session.runtime_factory import DeepAgentsRuntimeFactory
from agent_session.service import AgentSessionService
from fastapi import BackgroundTasks


class _Tool:
    def __init__(self, name: str) -> None:
        self.name = name


def _service(tmp_path: Path) -> AgentSessionService:
    return AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))


def _pi_session(service: AgentSessionService, tmp_path: Path, *, status: str = "created") -> str:
    response = service.create_session(
        AgentSessionCreate(
            title="Pi authority",
            project_path=str(Path.cwd()),
            provider="openai",
            model="server-model",
            metadata={"runtime_provider": "pi", "orchestration_mode": "controlled"},
        )
    )
    if status == "created":
        return response.id
    service.repository.update_session(response.id, status=status)
    return response.id


def _legacy_metadata() -> dict[str, object]:
    return {
        "runtime_provider": "pi",
        "runtime": "pi",
        "task_mode": "build",
        "orchestration_mode": "controlled",
        "execution_plan": {
            "goal_plan": {"schema_version": "agent.goal.plan.v1", "goal": "historical goal"},
            "current_node_id": "legacy-node",
        },
        "phase_state": {
            "schema_version": "agent.execution.phase_state.v1",
            "current_phase": "implement",
            "revision": 7,
        },
        "phase_tool_projection": {
            "schema_version": "agent.execution.phase_projection.v1",
            "application": "next_runtime_contract",
            "allowed_tools": ["execute"],
        },
        "phase_boundary_driver": "typed_work_unit.v1",
        "work_unit_orchestration": {
            "schema_version": "agent.work_unit.orchestration.v1",
            "status": "active",
            "plan_fingerprint": "a" * 64,
            "work_unit_ids": ["wu_historical"],
        },
    }


def test_new_pi_build_prompt_skips_all_legacy_planners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    session_id = _pi_session(service, tmp_path)
    calls: list[str] = []

    def fail(name: str):
        def _unexpected(*_args: object, **_kwargs: object) -> object:
            calls.append(name)
            raise AssertionError(f"Pi prompt invoked legacy {name}")

        return _unexpected

    import agent_session.services.background_task_manager as manager_module

    monkeypatch.setattr(manager_module, "attach_goal_plan_before_build_prompt_sync", fail("goal_planner"))
    monkeypatch.setattr(manager_module, "bootstrap_build_phase_routing", fail("phase_controller"))
    monkeypatch.setattr(manager_module, "compile_work_unit_tool_inputs", fail("work_unit_projection"))
    monkeypatch.setattr(manager_module, "compile_work_units", fail("work_unit_compiler"))

    response = service.start_prompt_background(
        session_id,
        AgentPromptRequest(content="inspect the project"),
        BackgroundTasks(),
    )

    assert response.status == "running"
    assert calls == []
    event_types = [event["event_type"] for event in service.repository.list_events(session_id)]
    assert not {
        "goal_plan_attached",
        "goal_plan_failed",
        "phase_routing_initialized",
        "work_units_compiled",
    }.intersection(event_types)


def test_pi_detached_prompt_ignores_historical_work_unit_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    session_id = _pi_session(service, tmp_path)
    metadata = _legacy_metadata()
    service.repository.update_session(session_id, metadata=metadata)
    selected: list[str] = []

    class _Thread:
        def __init__(self, *, target, args, name, daemon) -> None:  # type: ignore[no-untyped-def]
            _ = (args, name, daemon)
            self.target_name = getattr(target, "__name__", "")

        def start(self) -> None:
            selected.append(self.target_name)

        def is_alive(self) -> bool:
            return False

    import agent_session.services.background_task_manager as manager_module

    monkeypatch.setattr(manager_module.threading, "Thread", _Thread)

    response = asyncio.run(
        service.start_prompt_detached(
            session_id,
            AgentPromptRequest(content="continue with Pi"),
        )
    )

    assert response.status == "running"
    assert selected == ["_run_pi_prompt_thread_entry"]


@pytest.mark.parametrize("task_mode", ["build", "train", "hybrid"])
def test_pi_restart_does_not_reconcile_historical_work_units_or_rewrite_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_mode: str,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    service = AgentSessionService(repository)
    session_id = repository.create_session(
        {
            "id": "pi-restart",
            "agent_id": "build",
            "title": "Pi restart",
            "project_path": str(tmp_path),
            "status": "waiting_approval",
            "provider": "openai",
            "model": "server-model",
            "metadata": {**_legacy_metadata(), "task_mode": task_mode},
        }
    )["id"]
    before = deepcopy(repository.get_session(session_id)["metadata"])
    scheduled: list[str] = []
    monkeypatch.setattr(
        service.background_manager,
        "schedule_work_unit_reconcile",
        lambda current_id, **_kwargs: scheduled.append(current_id),
    )

    result = service.recover_active_sessions_after_restart()
    after = repository.get_session(session_id)

    assert result["preserved"] == 1
    assert result["failed"] == 0
    assert scheduled == []
    assert after is not None
    for key in (
        "execution_plan",
        "phase_state",
        "phase_tool_projection",
        "phase_boundary_driver",
        "work_unit_orchestration",
    ):
        assert after["metadata"].get(key) == before.get(key)


def test_pi_runtime_events_do_not_advance_historical_legacy_facts(tmp_path: Path) -> None:
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    service = AgentSessionService(repository)
    metadata = _legacy_metadata()
    metadata["execution_plan"] = {
        "schema_version": "agent.execution.plan.v1",
        "plan_id": "historical-plan",
        "status": "running",
        "agent_id": "build",
        "goal": "historical goal",
        "nodes": [],
        "edges": [],
        "current_node_id": None,
        "applied_event_ids": [],
    }
    metadata["phase_state"] = {
        "schema_version": "agent.execution.phase.v1",
        "current_phase": "implement",
        "routing_mode": "controlled",
        "lifecycle_status": "active",
        "transition_reason": "historical",
        "evidence_refs": [],
        "next_visible_action": "historical",
        "revision": 7,
    }
    session_id = repository.create_session(
        {
            "id": "pi-events",
            "agent_id": "build",
            "title": "Pi event history",
            "project_path": str(tmp_path),
            "status": "running",
            "metadata": metadata,
        }
    )["id"]
    before = deepcopy(repository.get_session(session_id)["metadata"])

    service.event_service._notify_event(
        session_id,
        {
            "id": "pi-summary-1",
            "event_type": "summary_completed",
            "message": "Pi completed a turn",
            "payload": {"summary": "historical Pi result"},
        },
    )

    after = repository.get_session(session_id)
    assert after is not None
    for key in (
        "execution_plan",
        "phase_state",
        "phase_tool_projection",
        "phase_boundary_driver",
        "work_unit_orchestration",
    ):
        assert after["metadata"].get(key) == before.get(key)


@pytest.mark.parametrize("task_mode", ["build", "train", "hybrid"])
def test_pi_legacy_execution_plan_recovery_is_not_an_execution_path(
    tmp_path: Path,
    task_mode: str,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    service = AgentSessionService(repository)
    metadata = _legacy_metadata()
    metadata["task_mode"] = task_mode
    metadata["execution_plan"] = {
        "nodes": [
            {
                "id": "legacy-node",
                "kind": "tool",
                "status": "failed",
                "recoverable": True,
                "recovery_action": "retry_node",
            }
        ]
    }
    session_id = repository.create_session(
        {
            "id": "pi-recovery",
            "agent_id": "build",
            "title": "Pi recovery",
            "project_path": str(tmp_path),
            "status": "needs_manual_review",
            "metadata": metadata,
        }
    )["id"]

    with pytest.raises(ValueError, match="Pi sessions do not use legacy execution-plan recovery"):
        asyncio.run(
            service.recover_execution_node(
                session_id,
                "legacy-node",
                AgentExecutionPlanRecoverRequest(action="retry_node"),
                BackgroundTasks(),
            )
        )


def test_pi_contract_drops_legacy_authority_and_delegation_catalog(tmp_path: Path) -> None:
    registry = AgentRegistry()
    contract = AgentRuntimeContract.for_agent_session(
        session={
            "id": "pi-contract",
            "project_path": str(tmp_path),
            "agent_id": "build",
            "metadata": {
                **_legacy_metadata(),
                "phase_tool_projection": {"application": "blocked", "allowed_tools": []},
            },
        },
        goal="ignored by Pi contract",
        model=object(),
        agent_registry=registry,
        tools=[_Tool("start_async_task"), _Tool("read_file"), _Tool("execute")],
        middleware=[],
        subagents=[{"name": "legacy-child"}],
        checkpointer=False,
    )

    assert contract.runtime_provider == "pi"
    assert contract.subagents == []
    assert contract.phase_state is None
    assert contract.phase_tool_projection is None
    assert contract.phase_projection_application == "none"
    assert contract.work_unit_scope is None
    assert contract.work_unit_allowed_tools is None
    assert {tool.name for tool in contract.tools or []} == {"read_file", "execute"}
    assert contract.system_prompt == PI_BUILD_PROMPT
    assert "start_async_task" not in build_system_prompt(
        registry,
        registry.get("build"),
        metadata={"runtime_provider": "pi"},
    )


def test_pi_train_and_hybrid_contracts_fail_closed(tmp_path: Path) -> None:
    registry = AgentRegistry()
    for task_mode in ("train", "hybrid"):
        with pytest.raises(ValueError, match="Build sessions only"):
            AgentRuntimeContract.for_agent_session(
                session={
                    "id": f"pi-{task_mode}",
                    "project_path": str(tmp_path),
                    "agent_id": "build",
                    "metadata": {"runtime_provider": "pi", "task_mode": task_mode},
                },
                goal="must fail closed",
                model=object(),
                agent_registry=registry,
                tools=[],
                middleware=[],
                subagents=[],
                checkpointer=False,
            )


def test_deepagents_factory_remains_the_legacy_control_boundary(tmp_path: Path) -> None:
    registry = AgentRegistry()
    contract = AgentRuntimeContract.for_agent_session(
        session={
            "id": "deepagents-contract",
            "project_path": str(tmp_path),
            "agent_id": "build",
            "metadata": {"orchestration_mode": "controlled"},
        },
        goal="legacy build",
        model=object(),
        agent_registry=registry,
        tools=[],
        middleware=[],
        subagents=[{"name": "legacy-child"}],
        checkpointer=False,
    )

    assert contract.runtime_provider == "deepagents"
    assert contract.orchestration_mode == "controlled"
    assert contract.subagents == [{"name": "legacy-child"}]
    with pytest.raises(ValueError, match="Pi sessions must use the Pi runtime provider"):
        DeepAgentsRuntimeFactory().build(
            AgentRuntimeContract.for_agent_session(
                session={
                    "id": "pi-factory",
                    "project_path": str(tmp_path),
                    "agent_id": "build",
                    "metadata": {"runtime_provider": "pi"},
                },
                goal="pi",
                model=object(),
                agent_registry=registry,
                tools=[],
                middleware=[],
                subagents=[],
                checkpointer=False,
            )
        )
