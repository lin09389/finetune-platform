from __future__ import annotations

from typing import Any

import pytest
from agent_session.async_subagents import AsyncSubagentService
from agent_session.phase_controller import (
    PHASE_STATE_SCHEMA_VERSION,
    PhaseState,
)
from agent_session.repository import AgentSessionRepository
from agent_session.subagent_orchestrator import (
    WorkUnitOrchestrator,
    apply_review_verdict,
    apply_work_unit_event,
    cancel_work_unit_graph,
    next_orchestration_actions,
    ready_work_units,
    retry_or_degrade,
)
from agent_session.work_unit import (
    WORK_UNIT_RESULT_SCHEMA_VERSION,
    WORK_UNIT_SCHEMA_VERSION,
    WorkUnit,
    WorkUnitResult,
)


def _unit(
    unit_id: str,
    *,
    phase: str,
    owner: str,
    dependencies: tuple[str, ...] = (),
    max_retries: int = 2,
) -> WorkUnit:
    return WorkUnit.model_validate(
        {
            "schema_version": WORK_UNIT_SCHEMA_VERSION,
            "work_unit_id": unit_id,
            "parent_session_id": "parent-build",
            "plan_fingerprint": "a" * 64,
            "candidate_id": unit_id.removeprefix("wu_"),
            "phase": phase,
            "owner": owner,
            "title": f"{phase} unit",
            "instruction": f"Complete the {phase} unit.",
            "dependencies": [
                {"work_unit_id": dependency, "kind": "depends_on"}
                for dependency in dependencies
            ],
            "file_scopes": [
                {
                    "path": "server/agent_session",
                    "mode": "read" if owner != "parent_build" else "read_write",
                }
            ],
            "tool_projection": {
                "catalog_fingerprint": "b" * 64,
                "allowed_tools": (
                    ["workspace.read_file"]
                    if owner != "parent_build"
                    else ["workspace.read_file", "workspace.edit_file"]
                ),
                "facts": {"phase": phase},
            },
            "budget": {
                "max_attempts": max_retries + 1,
                "max_model_calls": 12,
                "timeout_seconds": 300,
                "concurrency_class": (
                    "readonly_parallel"
                    if owner != "parent_build"
                    else "parent_serial"
                ),
            },
            "verification_requirements": [],
            "expected_artifacts": [],
            "retry_policy": {
                "max_retries": max_retries,
                "retry_all_failures": True,
            },
            "cancellation": {
                "cascade_on_parent_cancel": True,
                "cancel_on_stale_plan": True,
            },
        },
        strict=True,
    )


def _record(
    unit: WorkUnit,
    *,
    status: str = "planned",
    attempt: int = 0,
    result: WorkUnitResult | None = None,
    child_session_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": unit.work_unit_id,
        "parent_session_id": unit.parent_session_id,
        "status": status,
        "work_unit_attempt": attempt,
        "child_session_id": child_session_id,
        "result_json": result.model_dump(mode="json") if result else {},
        "input_json": {
            "schema_version": "agent.work_unit.envelope.v1",
            "work_unit": unit.model_dump(mode="json"),
        },
    }


def _result(
    unit: WorkUnit,
    *,
    attempt: int = 1,
    verdict: str = "pass",
) -> WorkUnitResult:
    return WorkUnitResult.model_validate(
        {
            "schema_version": WORK_UNIT_RESULT_SCHEMA_VERSION,
            "work_unit_id": unit.work_unit_id,
            "attempt": attempt,
            "verdict": verdict,
            "summary": f"{unit.phase} result",
            "findings": [],
            "evidence_refs": [],
            "artifact_refs": [],
            "recommended_next_phase": None,
            "diagnostic": {},
        },
        strict=True,
    )


def _phase_state(*, phase: str = "review", steering: list[str] | None = None) -> PhaseState:
    return PhaseState.model_validate(
        {
            "schema_version": PHASE_STATE_SCHEMA_VERSION,
            "current_phase": phase,
            "routing_mode": "controlled",
            "lifecycle_status": "active",
            "transition_reason": "test",
            "evidence_refs": [],
            "retry_counters": {},
            "pending_steering": steering or [],
            "next_visible_action": "Continue.",
            "revision": 0,
            "terminal": False,
            "fail_closed": False,
            "fail_closed_reasons": [],
        },
        strict=True,
    )


def test_dependency_readiness_and_review_gate_require_verified_pass() -> None:
    inspect = _unit("wu_inspect0001", phase="inspect", owner="explore_child")
    verify = _unit(
        "wu_verify00001",
        phase="verify",
        owner="parent_build",
        dependencies=(inspect.work_unit_id,),
    )
    review = _unit(
        "wu_review00001",
        phase="review",
        owner="review_child",
        dependencies=(verify.work_unit_id,),
    )
    records = {
        inspect.work_unit_id: _record(
            inspect,
            status="completed",
            attempt=1,
            result=_result(inspect),
        ),
        verify.work_unit_id: _record(verify),
        review.work_unit_id: _record(review),
    }

    assert ready_work_units((inspect, verify, review), records) == (verify,)

    records[verify.work_unit_id] = _record(
        verify,
        status="completed",
        attempt=1,
        result=_result(verify, verdict="completed"),
    )
    assert ready_work_units((inspect, verify, review), records) == (review,)


def test_degraded_child_unlocks_parent_fallback_without_widening_scope() -> None:
    inspect = _unit("wu_inspect0004", phase="inspect", owner="explore_child")
    implement = _unit(
        "wu_implement04",
        phase="implement",
        owner="parent_build",
        dependencies=(inspect.work_unit_id,),
    )
    records = {
        inspect.work_unit_id: _record(
            inspect,
            status="degraded",
            attempt=3,
            result=_result(inspect, attempt=3, verdict="degraded"),
        ),
        implement.work_unit_id: _record(implement),
    }

    actions = next_orchestration_actions((inspect, implement), records)

    assert len(actions) == 1
    assert actions[0].kind == "dispatch_parent"
    assert actions[0].work_unit == implement


def test_scheduler_selects_two_read_only_children_or_one_parent() -> None:
    inspect = _unit("wu_inspect0002", phase="inspect", owner="explore_child")
    plan = _unit("wu_plan0000001", phase="plan", owner="explore_child")
    implement = _unit(
        "wu_implement01",
        phase="implement",
        owner="parent_build",
    )

    child_actions = next_orchestration_actions(
        (inspect, plan),
        {
            inspect.work_unit_id: _record(inspect),
            plan.work_unit_id: _record(plan),
        },
    )
    assert [action.kind for action in child_actions] == [
        "dispatch_child",
        "dispatch_child",
    ]

    parent_actions = next_orchestration_actions(
        (implement,),
        {implement.work_unit_id: _record(implement)},
    )
    assert len(parent_actions) == 1
    assert parent_actions[0].kind == "dispatch_parent"


@pytest.mark.parametrize(
    "reason_code",
    [
        "provider_failure",
        "timeout",
        "invalid_result",
        "authority_violation",
        "child_crash",
        "review_runtime_failure",
    ],
)
def test_every_failure_uses_same_retry_budget(reason_code: str) -> None:
    unit = _unit("wu_retry000001", phase="review", owner="review_child")
    retry = retry_or_degrade(
        unit,
        _record(unit, status="running", attempt=1),
        reason_code=reason_code,
        summary="failed",
    )
    assert retry.target_status == "retrying"
    assert retry.result is None

    exhausted = retry_or_degrade(
        unit,
        _record(unit, status="running", attempt=3),
        reason_code=reason_code,
        summary="failed",
    )
    assert exhausted.target_status == "degraded"
    assert exhausted.result is not None
    assert exhausted.result.verdict == "degraded"


def test_retry_keeps_authority_and_increments_attempt_only() -> None:
    unit = _unit("wu_retry000002", phase="inspect", owner="explore_child")
    record = _record(unit, status="retrying", attempt=1)

    actions = next_orchestration_actions((unit,), {unit.work_unit_id: record})

    assert len(actions) == 1
    assert actions[0].attempt == 2
    assert actions[0].work_unit == unit


def test_review_changes_required_returns_to_implement_and_consumes_steering() -> None:
    review = _unit("wu_review00002", phase="review", owner="review_child")
    state = _phase_state(steering=["Please preserve the public API."])

    updated = apply_review_verdict(
        state,
        _result(review, verdict="changes_required"),
        retry_budget=2,
    )

    assert updated.current_phase == "implement"
    assert updated.retry_counters["review_correction"] == 1
    assert updated.pending_steering == []
    assert updated.lifecycle_status == "active"


def test_review_correction_exhaustion_needs_manual_review() -> None:
    review = _unit("wu_review00003", phase="review", owner="review_child")
    state = _phase_state().model_copy(
        update={"retry_counters": {"review_correction": 2}}
    )

    updated = apply_review_verdict(
        state,
        _result(review, verdict="changes_required"),
        retry_budget=2,
    )

    assert updated.current_phase == "review"
    assert updated.lifecycle_status == "needs_manual_review"


def test_terminal_and_stale_events_are_ignored() -> None:
    unit = _unit("wu_stale000001", phase="inspect", owner="explore_child")
    completed = _record(
        unit,
        status="completed",
        attempt=2,
        result=_result(unit, attempt=2),
    )

    assert (
        apply_work_unit_event(
            unit,
            completed,
            {
                "id": "late",
                "attempt": 1,
                "event_type": "work_unit_failed",
            },
        ).ignored_reason
        == "terminal"
    )
    running = _record(unit, status="running", attempt=2)
    assert (
        apply_work_unit_event(
            unit,
            running,
            {
                "id": "old",
                "attempt": 1,
                "event_type": "work_unit_failed",
            },
        ).ignored_reason
        == "stale_attempt"
    )


def test_event_projection_marks_boundaries_and_exhausted_failures() -> None:
    unit = _unit("wu_event000001", phase="review", owner="review_child")
    running = _record(unit, status="running", attempt=3)

    failed = apply_work_unit_event(
        unit,
        running,
        {
            "id": "failed",
            "attempt": 3,
            "event_type": "work_unit_failed",
        },
    )
    completed = apply_work_unit_event(
        unit,
        running,
        {
            "id": "completed",
            "attempt": 3,
            "event_type": "work_unit_completed",
        },
    )

    assert failed.target_status == "degraded"
    assert failed.boundary_complete is False
    assert completed.target_status == "completed"
    assert completed.boundary_complete is True


def test_parent_cancellation_cascades_only_to_non_terminal_units() -> None:
    first = _unit("wu_cancel00001", phase="inspect", owner="explore_child")
    second = _unit("wu_cancel00002", phase="implement", owner="parent_build")
    third = _unit("wu_cancel00003", phase="deliver", owner="parent_build")

    actions = cancel_work_unit_graph(
        (first, second, third),
        {
            first.work_unit_id: _record(
                first,
                status="running",
                attempt=1,
                child_session_id="child-1",
            ),
            second.work_unit_id: _record(second, status="ready"),
            third.work_unit_id: _record(
                third,
                status="completed",
                attempt=1,
                result=_result(third, verdict="completed"),
            ),
        },
        reason="parent_cancelled",
    )

    assert {action.work_unit_id for action in actions} == {
        first.work_unit_id,
        second.work_unit_id,
    }
    assert next(action for action in actions if action.work_unit_id == first.work_unit_id).child_session_id == "child-1"


@pytest.mark.asyncio
async def test_effectful_scheduler_reads_sqlite_and_dispatches_ready_children(
    tmp_path,
    monkeypatch,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "orchestrator.db"))
    repository.create_session(
        {
            "id": "parent-build",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "autonomy_mode": "safe_auto",
                "orchestration_mode": "controlled",
                "task_mode": "build",
                "workspace": {"id": "workspace-1", "path": str(tmp_path)},
                "user_id": "owner-1",
            },
        }
    )
    first = _unit("wu_sched000001", phase="inspect", owner="explore_child")
    second = _unit("wu_sched000002", phase="plan", owner="explore_child")
    repository.create_work_unit_if_absent(first)
    repository.create_work_unit_if_absent(second)
    subagents = AsyncSubagentService(repository, notify_event=lambda *_args: None)
    calls: list[tuple[str, int]] = []

    async def fake_start(work_unit: WorkUnit, *, attempt: int) -> dict[str, Any]:
        calls.append((work_unit.work_unit_id, attempt))
        return repository.get_work_unit_record(work_unit.work_unit_id) or {}

    monkeypatch.setattr(subagents, "start_work_unit", fake_start)
    orchestrator = WorkUnitOrchestrator(
        repository,
        subagents,
        notify_event=lambda *_args: None,
    )

    result = await orchestrator.reconcile("parent-build")

    assert result.dispatched_children == 2
    assert result.pending_parent_actions == ()
    assert calls == [
        (first.work_unit_id, 1),
        (second.work_unit_id, 1),
    ]


@pytest.mark.asyncio
async def test_effectful_scheduler_durably_claims_one_parent_action(
    tmp_path,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "parent-orchestrator.db"))
    repository.create_session(
        {
            "id": "parent-build",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "autonomy_mode": "safe_auto",
                "orchestration_mode": "controlled",
                "task_mode": "build",
            },
        }
    )
    implement = _unit(
        "wu_parent000001",
        phase="implement",
        owner="parent_build",
    )
    repository.create_work_unit_if_absent(implement)
    orchestrator = WorkUnitOrchestrator(
        repository,
        AsyncSubagentService(repository, notify_event=lambda *_args: None),
        notify_event=lambda *_args: None,
    )

    result = await orchestrator.reconcile("parent-build")

    assert result.dispatched_children == 0
    assert len(result.pending_parent_actions) == 1
    assert repository.get_work_unit_record(implement.work_unit_id)["status"] == "ready"
    assert [
        event["event_type"]
        for event in repository.list_work_unit_events(implement.work_unit_id)
    ] == ["work_unit_ready", "work_unit_parent_dispatch_requested"]


@pytest.mark.asyncio
async def test_effectful_parent_cancellation_is_durable_and_idempotent(
    tmp_path,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "cancel-orchestrator.db"))
    repository.create_session(
        {
            "id": "parent-build",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "autonomy_mode": "safe_auto",
                "orchestration_mode": "controlled",
                "task_mode": "build",
            },
        }
    )
    inspect = _unit("wu_cancelint01", phase="inspect", owner="explore_child")
    implement = _unit(
        "wu_cancelint02",
        phase="implement",
        owner="parent_build",
    )
    repository.create_work_unit_if_absent(inspect)
    repository.create_work_unit_if_absent(implement)
    orchestrator = WorkUnitOrchestrator(
        repository,
        AsyncSubagentService(repository, notify_event=lambda *_args: None),
        notify_event=lambda *_args: None,
    )

    first = await orchestrator.cancel_graph(
        "parent-build",
        reason="parent_cancelled",
    )
    second = await orchestrator.cancel_graph(
        "parent-build",
        reason="parent_cancelled",
    )

    assert first == (inspect.work_unit_id, implement.work_unit_id)
    assert second == ()
    assert repository.get_work_unit_record(inspect.work_unit_id)["status"] == "cancelled"
    assert repository.get_work_unit_record(implement.work_unit_id)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_orchestrator_invokes_parent_runner_with_scoped_attempt(
    tmp_path,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "parent-runner.db"))
    repository.create_session(
        {
            "id": "parent-build",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "autonomy_mode": "safe_auto",
                "orchestration_mode": "controlled",
                "task_mode": "build",
            },
        }
    )
    implement = _unit(
        "wu_parentrun001",
        phase="implement",
        owner="parent_build",
    )
    repository.create_work_unit_if_absent(implement)
    scopes = []

    class ParentRunner:
        async def run_work_unit(self, session_id, instruction, *, scope):
            assert session_id == "parent-build"
            assert instruction == implement.instruction
            assert repository.get_work_unit_record(implement.work_unit_id)["status"] == "running"
            scopes.append(scope)
            return _result(implement, attempt=scope.attempt, verdict="completed")

    orchestrator = WorkUnitOrchestrator(
        repository,
        AsyncSubagentService(repository, notify_event=lambda *_args: None),
        notify_event=lambda *_args: None,
        parent_runner=ParentRunner(),
    )

    result = await orchestrator.reconcile("parent-build")

    assert result.dispatched_parents == 1
    assert result.pending_parent_actions == ()
    assert scopes[0].work_unit_id == implement.work_unit_id
    assert scopes[0].attempt == 1
    assert scopes[0].finalize_session is False
    assert repository.get_work_unit_record(implement.work_unit_id)["status"] == "completed"


@pytest.mark.asyncio
async def test_degraded_review_runs_parent_fallback_before_deliver(
    tmp_path,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "review-fallback.db"))
    repository.create_session(
        {
            "id": "parent-build",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "autonomy_mode": "safe_auto",
                "orchestration_mode": "controlled",
                "task_mode": "build",
            },
        }
    )
    review = _unit(
        "wu_reviewfallback",
        phase="review",
        owner="review_child",
        max_retries=0,
    )
    deliver = _unit(
        "wu_deliverafter01",
        phase="deliver",
        owner="parent_build",
        dependencies=(review.work_unit_id,),
    )
    repository.create_work_unit_if_absent(review)
    repository.create_work_unit_if_absent(deliver)
    repository.advance_work_unit_attempt(
        review.work_unit_id,
        expected_attempt=0,
        event_id="review-attempt-1",
    )
    repository.transition_work_unit(
        review.work_unit_id,
        expected_attempt=1,
        target_status="ready",
        event_id="review-ready-1",
        event_type="work_unit_ready",
        payload={},
    )
    repository.transition_work_unit(
        review.work_unit_id,
        expected_attempt=1,
        target_status="running",
        event_id="review-running-1",
        event_type="work_unit_started",
        payload={},
    )
    repository.transition_work_unit(
        review.work_unit_id,
        expected_attempt=1,
        target_status="degraded",
        event_id="review-degraded-1",
        event_type="work_unit_degraded",
        payload={"reason_code": "retry_exhausted"},
        result=_result(review, verdict="degraded"),
    )
    calls = []

    class ParentRunner:
        async def run_work_unit(self, session_id, instruction, *, scope):
            calls.append((session_id, instruction, scope))
            if scope.work_unit_id == review.work_unit_id:
                return None
            return _result(deliver, attempt=scope.attempt, verdict="completed")

    orchestrator = WorkUnitOrchestrator(
        repository,
        AsyncSubagentService(repository, notify_event=lambda *_args: None),
        notify_event=lambda *_args: None,
        parent_runner=ParentRunner(),
    )

    first = await orchestrator.reconcile("parent-build")
    second = await orchestrator.reconcile("parent-build")
    fallback_result = WorkUnitResult.model_validate(
        {
            **_result(review, verdict="pass").model_dump(mode="json"),
            "summary": "parent fallback passed",
        },
        strict=True,
    )
    repository.add_work_unit_event_once(
        event_id="review-parent-fallback-completed",
        work_unit_id=review.work_unit_id,
        attempt=1,
        event_type="work_unit_parent_fallback_completed",
        payload={
            "result": fallback_result.model_dump(mode="json"),
            "summary": fallback_result.summary,
        },
    )
    third = await orchestrator.reconcile("parent-build")

    assert first.dispatched_parents == 1
    assert calls[0][2].work_unit_id == review.work_unit_id
    assert calls[0][2].phase == "review"
    assert "parent fallback Review" in calls[0][1]
    assert repository.get_work_unit_record(review.work_unit_id)["status"] == "degraded"
    assert second.dispatched_parents == 0
    assert len(calls) == 2
    assert third.dispatched_parents == 1
    assert calls[1][2].work_unit_id == deliver.work_unit_id
    assert "parent fallback passed" in calls[1][1]
    assert repository.get_work_unit_record(deliver.work_unit_id)["status"] == "completed"
