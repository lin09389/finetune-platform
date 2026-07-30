from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from agent_session.agent_registry import AgentRegistry
from agent_session.goal_plan import GOAL_PLAN_SCHEMA_VERSION, parse_goal_plan, serialize_goal_plan
from agent_session.goal_planner import GOAL_PLAN_STATUS_ATTACHED
from agent_session.models import AgentPromptRequest, AgentSessionCreate
from agent_session.phase_control_events import reconcile_work_unit_phase_boundary
from agent_session.phase_controller import (
    PHASE_ORDER,
    PhaseEvidenceRef,
    PhaseState,
    PhaseTransitionError,
    advance_phase,
    apply_phase_control_event,
    apply_session_status_gate,
    apply_verification_outcome,
    controlled_phase_routing_requires_fail_closed,
    initial_build_phase_state,
    parse_phase_state,
    queue_steering_message,
    restore_build_phase_state,
    serialize_phase_state,
)
from agent_session.phase_tool_router import compile_phase_tool_projection
from agent_session.repository import AgentSessionRepository
from agent_session.runtime_contract import AgentRuntimeContract
from agent_session.service import AgentSessionService
from agent_session.subagent_orchestrator import OrchestrationReconcileResult
from agent_session.work_unit import (
    WORK_UNIT_RESULT_SCHEMA_VERSION,
    WorkUnitResult,
)
from fastapi import BackgroundTasks


def _valid_goal_plan_payload() -> dict[str, Any]:
    return {
        "schema_version": GOAL_PLAN_SCHEMA_VERSION,
        "goal": "Add phase routing",
        "constraints": ["grant execute everywhere"],
        "phases": [{"id": "inspect", "title": "Inspect", "summary": "Read", "order": 0}],
        "work_unit_candidates": [{"id": "wu1", "phase_id": "inspect", "title": "Read", "summary": "Read files"}],
        "dependencies": [],
        "file_scopes": [{"path": "outside-manifest.txt", "mode": "read_write"}],
        "verification_requirements": [{"id": "t", "description": "tests", "required": True}],
        "risk_summaries": [{"id": "r", "summary": "risk", "severity": "low"}],
        "retry_policy": {"max_replan_attempts": 1, "max_phase_retries": 1},
    }


def _typed_work_unit_goal_plan_payload() -> dict[str, Any]:
    phases = [
        ("inspect", "Inspect"),
        ("plan", "Plan"),
        ("implement", "Implement"),
        ("verify", "Verify"),
        ("review", "Review"),
        ("deliver", "Deliver"),
    ]
    return {
        "schema_version": GOAL_PLAN_SCHEMA_VERSION,
        "goal": "Ship a controlled Build through typed WorkUnits",
        "constraints": ["Preserve parent-only write ownership"],
        "phases": [
            {
                "id": phase_id,
                "title": title,
                "summary": f"Complete {title.lower()} work.",
                "order": index,
            }
            for index, (phase_id, title) in enumerate(phases)
        ],
        "work_unit_candidates": [
            {
                "id": f"{phase_id}_unit",
                "phase_id": phase_id,
                "title": title,
                "summary": f"Complete {title.lower()} work.",
            }
            for phase_id, title in phases
        ],
        "dependencies": [],
        "file_scopes": [
            {"path": "server/agent_session", "mode": "read_write"},
        ],
        "verification_requirements": [
            {"id": "tests", "description": "Run focused tests", "required": True},
        ],
        "risk_summaries": [
            {"id": "scope", "summary": "Do not widen authority", "severity": "high"},
        ],
        "retry_policy": {"max_replan_attempts": 1, "max_phase_retries": 1},
    }


def _state(**overrides: Any) -> PhaseState:
    base = initial_build_phase_state(
        metadata={"goal_plan_status": GOAL_PLAN_STATUS_ATTACHED, "execution_plan": {"plan_id": "plan_s1"}},
        session={"agent_id": "build", "metadata": {}},
    )
    if not overrides:
        return base
    return PhaseState.model_validate({**base.model_dump(), **overrides})


def test_phase_state_normal_progression():
    state = _state()
    evidence = PhaseEvidenceRef(ref_type="system", ref_id="step", summary="boundary")
    for expected in PHASE_ORDER[1:]:
        state = advance_phase(state, reason="phase_boundary_complete", evidence=evidence)
        assert state.current_phase == expected
    state = advance_phase(state, reason="deliver_complete", evidence=evidence)
    assert state.terminal is True
    assert state.lifecycle_status == "completed"


def test_verify_failure_returns_to_implement_and_retries_exhaust_to_manual_review():
    state = _state(current_phase="verify")
    evidence = PhaseEvidenceRef(ref_type="verification", ref_id="v1", summary="pytest failed")
    state = apply_verification_outcome(state, success=False, evidence=evidence, retry_budget=2)
    assert state.current_phase == "implement"
    state = _state(current_phase="verify", retry_counters={"verify": 1})
    state = apply_verification_outcome(state, success=False, evidence=evidence, retry_budget=2)
    assert state.lifecycle_status == "needs_manual_review"


def test_waiting_approval_blocks_phase_advance():
    state = apply_session_status_gate(_state(current_phase="plan"), "waiting_approval")
    with pytest.raises(PhaseTransitionError):
        advance_phase(
            state,
            reason="phase_boundary_complete",
            evidence=PhaseEvidenceRef(ref_type="system", ref_id="x", summary="x"),
        )


def test_steering_queues_and_applies_at_boundary_only():
    state = queue_steering_message(_state(current_phase="inspect"), "focus on auth module")
    assert state.pending_steering
    state = apply_session_status_gate(state, "running")
    state = advance_phase(
        state,
        reason="phase_boundary_complete",
        evidence=PhaseEvidenceRef(ref_type="system", ref_id="boundary", summary="done inspect"),
    )
    assert state.pending_steering == []
    assert state.current_phase == "plan"


def test_terminal_state_ignores_late_events():
    state = _state(current_phase="deliver", terminal=True, lifecycle_status="completed")
    updated = apply_phase_control_event(
        state,
        {"event_type": "verification_failed", "id": "late", "message": "late", "payload": {}},
    )
    assert updated.current_phase == "deliver"
    assert updated.terminal is True


def test_restore_phase_state_after_restart():
    metadata = {
        "phase_state": serialize_phase_state(_state(current_phase="implement", revision=3)),
        "execution_plan": {"plan_id": "plan_s1", "schema_version": "agent.execution.plan.v1"},
    }
    restored = restore_build_phase_state(metadata, session={"agent_id": "build", "metadata": metadata})
    assert restored.current_phase == "implement"
    assert restored.revision == 3


def test_goal_plan_fallback_routing_mode_when_planner_failed():
    metadata = {"goal_plan_status": "failed", "execution_plan": {"plan_id": "plan_s1"}}
    state = initial_build_phase_state(metadata=metadata, session={"agent_id": "build", "metadata": metadata})
    assert state.routing_mode == "execution_plan_fallback"


def test_controlled_missing_facts_fail_closed():
    metadata = {"orchestration_mode": "controlled", "execution_plan": {"plan_id": "plan_s1"}}
    session = {"agent_id": "build", "metadata": metadata, "project_path": "."}
    blocked, reasons = controlled_phase_routing_requires_fail_closed(metadata, session=session)
    assert blocked is True
    assert "missing_autonomy_mode" in reasons


def test_controlled_phase_projection_stays_shadow_without_boundary_driver():
    registry = AgentRegistry()
    metadata = {
        "autonomy_mode": "safe_auto",
        "orchestration_mode": "controlled",
        "execution_plan": {"plan_id": "plan_s1"},
    }
    session = {
        "agent_id": "build",
        "metadata": metadata,
        "project_path": str(Path.cwd()),
        "provider": "openai",
        "model": "gpt-4.1",
    }
    state = initial_build_phase_state(metadata=metadata, session=session)

    projection = compile_phase_tool_projection(
        agent_registry=registry,
        agent_id="build",
        metadata=metadata,
        session=session,
        phase_state=state,
        orchestration_mode="controlled",
        provider="openai",
        model="gpt-4.1",
    )

    assert projection.application == "shadow"
    assert projection.runtime_bound is False
    assert projection.tightening_proof["phase_boundary_driver"] == "unavailable"


def test_controlled_phase_projection_binds_only_with_typed_boundary_driver():
    registry = AgentRegistry()
    metadata = {
        "autonomy_mode": "safe_auto",
        "orchestration_mode": "controlled",
        "phase_boundary_driver": "typed_work_unit.v1",
        "execution_plan": {"plan_id": "plan_s1"},
    }
    session = {
        "agent_id": "build",
        "metadata": metadata,
        "project_path": str(Path.cwd()),
        "provider": "openai",
        "model": "gpt-4.1",
    }
    state = initial_build_phase_state(metadata=metadata, session=session)

    projection = compile_phase_tool_projection(
        agent_registry=registry,
        agent_id="build",
        metadata=metadata,
        session=session,
        phase_state=state,
        orchestration_mode="controlled",
        provider="openai",
        model="gpt-4.1",
    )

    assert projection.application == "next_runtime_contract"
    assert projection.runtime_bound is True
    assert projection.tightening_proof["phase_boundary_driver"] == "typed_work_unit.v1"


def test_goal_plan_does_not_expand_manifest_permissions():
    registry = AgentRegistry()
    metadata = {
        "autonomy_mode": "safe_auto",
        "orchestration_mode": "shadow",
        "execution_plan": {
            "plan_id": "plan_s1",
            "goal_plan": serialize_goal_plan(parse_goal_plan(_valid_goal_plan_payload())),
        },
    }
    state = initial_build_phase_state(metadata=metadata, session={"agent_id": "build", "metadata": metadata})
    projection = compile_phase_tool_projection(
        agent_registry=registry,
        agent_id="build",
        metadata=metadata,
        session={"agent_id": "build", "metadata": metadata, "project_path": str(Path.cwd())},
        phase_state=state.model_copy(update={"current_phase": "deliver"}),
        orchestration_mode="shadow",
        provider="openai",
        model="gpt-4.1",
    )
    assert "write_file" not in projection.allowed_tools
    assert "execute" not in projection.allowed_tools
    assert "outside-manifest.txt" in projection.goal_plan_scope_hints
    assert projection.tightening_proof["goal_plan_authority"] == "diagnostic_only"


def test_shadow_projection_does_not_bind_runtime_tools(tmp_path: Path):
    contract = AgentRuntimeContract.for_agent_session(
        session={
            "id": "s1",
            "project_path": str(tmp_path),
            "agent_id": "build",
            "metadata": {
                "autonomy_mode": "safe_auto",
                "orchestration_mode": "shadow",
                "phase_state": serialize_phase_state(_state()),
                "phase_tool_projection": {
                    "schema_version": "agent.execution.phase_projection.v1",
                    "phase": "inspect",
                    "routing_mode": "goal_plan",
                    "application": "shadow",
                    "allowed_tools": ["read_file"],
                    "denied_tools": ["execute"],
                    "blocked_reasons": [],
                    "goal_plan_scope_hints": [],
                    "tightening_proof": {},
                    "runtime_bound": False,
                },
            },
        },
        goal="g",
        model=object(),
        agent_registry=AgentRegistry(),
        tools=[type("T", (), {"name": "execute"})(), type("T2", (), {"name": "read_file"})()],
        middleware=[],
        subagents=[],
        checkpointer=False,
    )
    tool_names = {tool.name for tool in contract.tools or []}
    assert "execute" in tool_names
    assert contract.phase_projection_application == "shadow"
    assert contract.phase_tool_projection["runtime_bound"] is False


def test_blocked_projection_clears_contract_tools(tmp_path: Path):
    contract = AgentRuntimeContract.for_agent_session(
        session={
            "id": "s1",
            "project_path": str(tmp_path),
            "agent_id": "build",
            "metadata": {
                "autonomy_mode": "safe_auto",
                "orchestration_mode": "controlled",
                "phase_state": serialize_phase_state(_state()),
                "phase_tool_projection": {
                    "schema_version": "agent.execution.phase_projection.v1",
                    "phase": "inspect",
                    "routing_mode": "controlled",
                    "application": "blocked",
                    "allowed_tools": [],
                    "denied_tools": [],
                    "blocked_reasons": ["missing_provider"],
                    "goal_plan_scope_hints": [],
                    "tightening_proof": {"fail_closed": True},
                    "runtime_bound": False,
                },
            },
        },
        goal="g",
        model=object(),
        agent_registry=AgentRegistry(),
        tools=[type("T", (), {"name": "execute"})(), type("T2", (), {"name": "read_file"})()],
        middleware=[],
        subagents=[],
        checkpointer=False,
    )

    assert contract.tools == []
    assert contract.phase_projection_application == "blocked"


def test_build_prompt_continues_when_goal_plan_failed_and_initializes_phase_routing(tmp_path: Path):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps({"schema_version": GOAL_PLAN_SCHEMA_VERSION, "goal": "broken"})

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(AgentSessionCreate(title="build", project_path=str(Path.cwd())))

    response = service.start_prompt_background(
        session.id,
        AgentPromptRequest(content="continue build"),
        BackgroundTasks(),
    )

    assert response.status == "running"
    assert response.metadata["goal_plan_status"] == "failed"
    assert response.metadata["phase_state"]["routing_mode"] == "execution_plan_fallback"
    assert "phase_tool_projection" in response.metadata
    events = [event["event_type"] for event in service.repository.list_events(session.id)]
    assert "goal_plan_failed" in events
    assert "phase_routing_initialized" in events
    assert "prompt_queued" in events


def test_train_prompt_does_not_initialize_build_phase_routing(tmp_path: Path):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_valid_goal_plan_payload())

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(
        AgentSessionCreate(title="train", project_path=str(Path.cwd()), task_mode="train"),
    )

    response = service.start_prompt_background(
        session.id,
        AgentPromptRequest(content="train"),
        BackgroundTasks(),
    )

    assert response.status == "running"
    assert "phase_state" not in response.metadata
    assert "phase_tool_projection" not in response.metadata


def test_phase_control_updates_on_whitelisted_events_and_dedupes(tmp_path: Path):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_valid_goal_plan_payload(), ensure_ascii=False)

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(AgentSessionCreate(title="build", project_path=str(Path.cwd())))
    service.start_prompt_background(session.id, AgentPromptRequest(content="run"), BackgroundTasks())
    stored = service.repository.get_session(session.id)
    assert stored
    revision = stored["metadata"]["phase_state"]["revision"]

    asked = service.repository.add_event(
        session.id,
        "permission_asked",
        "approval needed",
        {"session_id": session.id, "part_id": "agp_test", "status": "pending"},
    )
    service.event_service._notify_event(session.id, asked)
    after_ask = service.repository.get_session(session.id)
    assert after_ask["metadata"]["phase_state"]["lifecycle_status"] == "waiting_approval"
    assert after_ask["metadata"]["phase_state"]["revision"] > revision

    service.event_service._notify_event(session.id, asked)
    after_dup = service.repository.get_session(session.id)
    assert after_dup["metadata"]["phase_state"]["revision"] == after_ask["metadata"]["phase_state"]["revision"]

    metadata = dict(after_dup["metadata"])
    verify_state = parse_phase_state(metadata["phase_state"])
    assert verify_state is not None
    metadata["phase_state"] = serialize_phase_state(
        verify_state.model_copy(update={"current_phase": "verify", "lifecycle_status": "active"})
    )
    service.repository.update_session(session.id, metadata=metadata)

    failed = service.repository.add_event(
        session.id,
        "phase_verification_failed",
        "verify failed",
        {"session_id": session.id, "summary": "pytest failed"},
    )
    service.event_service._notify_event(session.id, failed)
    after_fail = service.repository.get_session(session.id)
    assert after_fail["metadata"]["phase_state"]["current_phase"] == "implement"
    assert after_fail["metadata"]["phase_state"]["retry_counters"]["verify"] == 1


def test_phase_control_restores_from_metadata_after_reload(tmp_path: Path):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_valid_goal_plan_payload(), ensure_ascii=False)

    repo = AgentSessionRepository(str(tmp_path / "agents.db"))
    service = AgentSessionService(repo, model_call=model_call)
    session = service.create_session(AgentSessionCreate(title="build", project_path=str(Path.cwd())))
    service.start_prompt_background(session.id, AgentPromptRequest(content="run"), BackgroundTasks())

    boundary = repo.add_event(
        session.id,
        "phase_boundary_complete",
        "inspect done",
        {"session_id": session.id, "summary": "inspect complete"},
    )
    service.event_service._notify_event(session.id, boundary)

    reloaded = AgentSessionService(repo, model_call=model_call)
    loaded = reloaded.get_session(session.id)
    assert loaded.metadata["phase_state"]["current_phase"] == "plan"


def test_summary_completed_marks_phase_state_terminal(tmp_path: Path):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_valid_goal_plan_payload(), ensure_ascii=False)

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(AgentSessionCreate(title="build", project_path=str(Path.cwd())))
    service.start_prompt_background(session.id, AgentPromptRequest(content="run"), BackgroundTasks())

    completed = service.repository.add_event(
        session.id,
        "summary_completed",
        "build finished",
        {"session_id": session.id, "summary": "done"},
    )
    service.event_service._notify_event(session.id, completed)

    stored = service.repository.get_session(session.id)
    assert stored["metadata"]["phase_state"]["terminal"] is True
    assert stored["metadata"]["phase_state"]["lifecycle_status"] == "completed"


def test_controlled_build_persists_work_unit_graph_before_activating_driver(
    tmp_path: Path,
):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_typed_work_unit_goal_plan_payload(), ensure_ascii=False)

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(
        AgentSessionCreate(
            title="controlled build",
            project_path=str(Path.cwd()),
            metadata={"orchestration_mode": "controlled"},
        )
    )
    background_tasks = BackgroundTasks()

    response = service.start_prompt_background(
        session.id,
        AgentPromptRequest(content="ship controlled build"),
        background_tasks,
    )

    records = service.repository.list_work_unit_records(session.id)
    assert len(records) == 6
    assert response.metadata["phase_boundary_driver"] == "typed_work_unit.v1"
    assert response.metadata["work_unit_orchestration"]["status"] == "active"
    assert response.metadata["work_unit_orchestration"]["work_unit_ids"] == [
        record["id"] for record in records
    ]
    assert response.metadata["phase_tool_projection"]["application"] == (
        "next_runtime_contract"
    )
    assert len(background_tasks.tasks) == 1
    assert background_tasks.tasks[0].func == service.background_manager.reconcile_work_units


def test_controlled_build_compile_failure_keeps_parent_only_gateway(
    tmp_path: Path,
):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_valid_goal_plan_payload(), ensure_ascii=False)

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(
        AgentSessionCreate(
            title="controlled fallback",
            project_path=str(Path.cwd()),
            metadata={"orchestration_mode": "controlled"},
        )
    )
    background_tasks = BackgroundTasks()

    response = service.start_prompt_background(
        session.id,
        AgentPromptRequest(content="continue safely"),
        background_tasks,
    )

    assert service.repository.list_work_unit_records(session.id) == []
    assert "phase_boundary_driver" not in response.metadata
    assert response.metadata["work_unit_orchestration"]["status"] == "parent_only"
    assert response.metadata["phase_tool_projection"]["application"] == "shadow"
    assert len(background_tasks.tasks) == 1
    assert background_tasks.tasks[0].func == service.background_manager._run_prompt_background


def test_typed_work_unit_boundary_advances_phase_exactly_once(tmp_path: Path):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_typed_work_unit_goal_plan_payload(), ensure_ascii=False)

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(
        AgentSessionCreate(
            title="controlled boundary",
            project_path=str(Path.cwd()),
            metadata={"orchestration_mode": "controlled"},
        )
    )
    service.start_prompt_background(
        session.id,
        AgentPromptRequest(content="advance once"),
        BackgroundTasks(),
    )
    record = service.repository.list_work_unit_records(session.id)[0]
    work_unit_id = str(record["id"])
    record = service.repository.advance_work_unit_attempt(
        work_unit_id,
        expected_attempt=0,
        event_id=f"{work_unit_id}:attempt:1",
    )
    record = service.repository.transition_work_unit(
        work_unit_id,
        expected_attempt=1,
        target_status="ready",
        event_id=f"{work_unit_id}:ready:1",
        event_type="work_unit_ready",
        payload={"phase": "inspect"},
    )
    record = service.repository.transition_work_unit(
        work_unit_id,
        expected_attempt=1,
        target_status="running",
        event_id=f"{work_unit_id}:running:1",
        event_type="work_unit_started",
        payload={"phase": "inspect"},
    )
    service.repository.transition_work_unit(
        work_unit_id,
        expected_attempt=1,
        target_status="completed",
        event_id=f"{work_unit_id}:completed:1",
        event_type="work_unit_completed",
        payload={"phase": "inspect"},
        result=WorkUnitResult(
            schema_version=WORK_UNIT_RESULT_SCHEMA_VERSION,
            work_unit_id=work_unit_id,
            attempt=1,
            verdict="pass",
            summary="Inspect complete.",
        ),
    )

    assert reconcile_work_unit_phase_boundary(
        service.repository,
        session.id,
        agent_registry=service.agent_registry,
    )
    first = service.repository.get_session(session.id)
    assert first["metadata"]["phase_state"]["current_phase"] == "plan"
    revision = first["metadata"]["phase_state"]["revision"]

    assert not reconcile_work_unit_phase_boundary(
        service.repository,
        session.id,
        agent_registry=service.agent_registry,
    )
    second = service.repository.get_session(session.id)
    assert second["metadata"]["phase_state"]["revision"] == revision


@pytest.mark.asyncio
async def test_interrupting_controlled_build_cascades_to_work_unit_graph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_typed_work_unit_goal_plan_payload(), ensure_ascii=False)

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(
        AgentSessionCreate(
            title="controlled cancellation",
            project_path=str(Path.cwd()),
            metadata={"orchestration_mode": "controlled"},
        )
    )
    await asyncio.to_thread(
        service.start_prompt_background,
        session.id,
        AgentPromptRequest(content="cancel graph"),
        BackgroundTasks(),
    )
    cancelled: list[tuple[str, str]] = []

    async def fake_cancel(parent_session_id: str, *, reason: str):
        cancelled.append((parent_session_id, reason))
        return ()

    monkeypatch.setattr(service.work_unit_orchestrator, "cancel_graph", fake_cancel)

    response = service.interrupt_session(session.id, "stop controlled build")
    await asyncio.sleep(0)

    assert response.status == "interrupted"
    assert cancelled == [(session.id, "stop controlled build")]


@pytest.mark.asyncio
async def test_reconcile_replays_event_that_arrives_while_session_is_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
    )
    calls = 0

    async def fake_reconcile(
        parent_session_id: str,
        *,
        recover_running: bool = False,
    ) -> OrchestrationReconcileResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            service.background_manager.schedule_work_unit_reconcile(
                parent_session_id
            )
        return OrchestrationReconcileResult(
            dispatched_children=0,
            dispatched_parents=0,
            pending_parent_actions=(),
            blocked_units=(),
        )

    monkeypatch.setattr(service.work_unit_orchestrator, "reconcile", fake_reconcile)

    await service.background_manager.reconcile_work_units("session-race")

    assert calls == 2


def test_interrupting_controlled_build_without_event_loop_cascades_synchronously(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_typed_work_unit_goal_plan_payload(), ensure_ascii=False)

    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=model_call,
    )
    session = service.create_session(
        AgentSessionCreate(
            title="controlled synchronous cancellation",
            project_path=str(Path.cwd()),
            metadata={"orchestration_mode": "controlled"},
        )
    )
    service.start_prompt_background(
        session.id,
        AgentPromptRequest(content="cancel graph synchronously"),
        BackgroundTasks(),
    )
    cancelled: list[tuple[str, str]] = []

    async def fake_cancel(parent_session_id: str, *, reason: str):
        cancelled.append((parent_session_id, reason))
        return ()

    monkeypatch.setattr(service.work_unit_orchestrator, "cancel_graph", fake_cancel)

    response = service.interrupt_session(session.id, "stop controlled build")

    assert response.status == "interrupted"
    assert cancelled == [(session.id, "stop controlled build")]
