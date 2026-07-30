from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from agent_session.async_subagents import AsyncSubagentService
from agent_session.permission import resolve_deepagents_interrupt_on
from agent_session.repository import AgentSessionRepository
from agent_session.work_unit import (
    WORK_UNIT_RESULT_SCHEMA_VERSION,
    WORK_UNIT_SCHEMA_VERSION,
    WorkUnit,
)


def _repository(tmp_path) -> AgentSessionRepository:
    repository = AgentSessionRepository(str(tmp_path / "typed-subagents.db"))
    repository.create_session(
        {
            "id": "parent-build",
            "agent_id": "build",
            "status": "running",
            "title": "Build parent",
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
    return repository


def _work_unit(
    *,
    owner: str = "explore_child",
    phase: str = "inspect",
    allowed_tools: tuple[str, ...] = ("workspace.read_file",),
) -> WorkUnit:
    return WorkUnit.model_validate(
        {
            "schema_version": WORK_UNIT_SCHEMA_VERSION,
            "work_unit_id": "wu_asyncsubagent0001",
            "parent_session_id": "parent-build",
            "plan_fingerprint": "a" * 64,
            "candidate_id": "inspect-runtime",
            "phase": phase,
            "owner": owner,
            "title": "Inspect the runtime",
            "instruction": "Inspect the runtime and return bounded evidence.",
            "dependencies": [],
            "file_scopes": [{"path": "server/agent_session", "mode": "read"}],
            "tool_projection": {
                "catalog_fingerprint": "b" * 64,
                "allowed_tools": list(allowed_tools),
                "facts": {"phase": phase, "secret": "must-redact"},
            },
            "budget": {
                "max_attempts": 3,
                "max_model_calls": 12,
                "timeout_seconds": 300,
                "concurrency_class": "readonly_parallel",
            },
            "verification_requirements": [],
            "expected_artifacts": [],
            "retry_policy": {
                "max_retries": 2,
                "retry_all_failures": True,
            },
            "cancellation": {
                "cascade_on_parent_cancel": True,
                "cancel_on_stale_plan": True,
            },
        },
        strict=True,
    )


def _service(repository: AgentSessionRepository) -> AsyncSubagentService:
    return AsyncSubagentService(repository, notify_event=lambda *_args: None)


async def _disable_schedule(
    _work_unit_id: str,
    _child_session_id: str,
    _prompt: str,
    *,
    attempt: int,
    recovered: bool = False,
) -> bool:
    _ = attempt, recovered
    return False


def _result_payload(work_unit: WorkUnit, attempt: int) -> dict[str, Any]:
    return {
        "schema_version": WORK_UNIT_RESULT_SCHEMA_VERSION,
        "work_unit_id": work_unit.work_unit_id,
        "attempt": attempt,
        "verdict": "pass",
        "summary": "The requested files were inspected.",
        "findings": [],
        "evidence_refs": [],
        "artifact_refs": [],
        "recommended_next_phase": "plan",
        "diagnostic": {"token": "must-redact"},
    }


@pytest.mark.asyncio
async def test_start_work_unit_retains_identity_and_creates_read_only_child(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit()

    record = await service.start_work_unit(unit, attempt=1)

    assert record["id"] == unit.work_unit_id
    assert record["work_unit_attempt"] == 1
    assert record["status"] == "running"
    child = repository.get_session(record["child_session_id"])
    assert child is not None
    assert child["agent_id"] == "explore"
    assert child["provider"] == "openai"
    assert child["model"] == "gpt-4.1"
    assert child["project_path"] == str(tmp_path)
    metadata = child["metadata"]
    assert metadata["parent_session_id"] == "parent-build"
    assert metadata["work_unit_id"] == unit.work_unit_id
    assert metadata["work_unit_attempt"] == 1
    assert metadata["plan_fingerprint"] == unit.plan_fingerprint
    assert metadata["autonomy_mode"] == "read_only"
    assert resolve_deepagents_interrupt_on(metadata) is None
    assert metadata["work_unit_file_scopes"] == [
        {"path": "server/agent_session", "mode": "read"}
    ]
    assert metadata["phase_tool_projection"]["allowed_tools"] == [
        "workspace.read_file"
    ]
    assert not {
        "workspace.write_file",
        "workspace.edit_file",
        "workspace.execute",
        "task",
        "start_async_task",
    }.intersection(metadata["phase_tool_projection"]["allowed_tools"])
    assert metadata["work_unit_tool_projection"]["facts"]["secret"] == "[REDACTED]"


@pytest.mark.asyncio
async def test_typed_child_projection_reaches_controlled_gateway_runtime(
    tmp_path,
    monkeypatch,
) -> None:
    from agent_session.agent_registry import AgentRegistry
    from agent_session.deepagents_runtime import DeepAgentsSessionRunner
    from agent_session.runtime_contract import AgentRuntimeContract

    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit()
    record = await service.start_work_unit(unit, attempt=1)
    child = repository.get_session(record["child_session_id"])
    assert child is not None

    contract = AgentRuntimeContract.for_agent_session(
        session=child,
        goal=unit.instruction,
        model=object(),
        agent_registry=AgentRegistry(),
        tools=[],
        middleware=[],
        subagents=[],
        checkpointer=False,
    )
    runner = DeepAgentsSessionRunner.__new__(DeepAgentsSessionRunner)
    runner.repository = repository
    runner.notify_event = lambda *_args: None
    runner.agent_registry = AgentRegistry()

    patched = runner._apply_controlled_cutover(
        contract,
        str(child["id"]),
        str(child["project_path"]),
        "explore",
        dict(child["metadata"]),
    )
    gateway_names = {getattr(tool, "name", "") for tool in patched.tools or []}

    assert gateway_names == {"workspace.read_file"}
    assert patched.interrupt_on is None or patched.interrupt_on == {}


@pytest.mark.asyncio
async def test_review_work_unit_uses_review_child_and_manifest_intersection(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit(
        owner="review_child",
        phase="review",
        allowed_tools=("workspace.read_file", "git.status"),
    )

    record = await service.start_work_unit(unit, attempt=1)
    child = repository.get_session(record["child_session_id"])

    assert child is not None
    assert child["agent_id"] == "review"
    assert child["metadata"]["phase_tool_projection"]["allowed_tools"] == [
        "workspace.read_file"
    ]


@pytest.mark.asyncio
async def test_typed_child_rejects_side_effect_tool_even_if_supplied(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit(
        owner="review_child",
        phase="review",
        allowed_tools=("workspace.execute",),
    )

    with pytest.raises(ValueError, match="read-only"):
        await service.start_work_unit(unit, attempt=1)

    assert repository.get_work_unit_record(unit.work_unit_id) is None


@pytest.mark.asyncio
async def test_typed_work_unit_start_is_idempotent_and_concurrency_is_capped(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = AsyncSubagentService(
        repository,
        notify_event=lambda *_args: None,
        max_concurrency=8,
    )
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit()

    first, second = await asyncio.gather(
        service.start_work_unit(unit, attempt=1),
        service.start_work_unit(unit, attempt=1),
    )

    assert first["id"] == second["id"] == unit.work_unit_id
    assert first["child_session_id"] == second["child_session_id"]
    assert service._work_unit_semaphore_for_loop()._value == 2
    assert service._semaphore_for_loop()._value == 8


@pytest.mark.asyncio
async def test_completed_child_parses_and_persists_structured_work_unit_result(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit()
    record = await service.start_work_unit(unit, attempt=1)
    child_session_id = str(record["child_session_id"])

    class FakeRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def run_prompt(self, session_id: str, _prompt: str) -> dict[str, Any]:
            repository.add_part(
                session_id,
                "summary",
                status="completed",
                content=json.dumps(_result_payload(unit, 1)),
            )
            repository.update_session(session_id, status="completed")
            return repository.get_session(session_id) or {}

    monkeypatch.setattr(
        "agent_session.deepagents_runtime.DeepAgentsSessionRunner",
        FakeRunner,
    )

    await service._run_work_unit(
        unit.work_unit_id,
        child_session_id,
        service._work_unit_prompt(unit, attempt=1),
        attempt=1,
    )

    updated = repository.get_work_unit_record(unit.work_unit_id)
    assert updated is not None
    assert updated["status"] == "completed"
    assert updated["result_json"]["schema_version"] == WORK_UNIT_RESULT_SCHEMA_VERSION
    assert updated["result_json"]["work_unit_id"] == unit.work_unit_id
    assert updated["result_json"]["diagnostic"]["token"] == "[REDACTED]"


@pytest.mark.asyncio
async def test_invalid_structured_output_marks_attempt_for_retry(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit()
    record = await service.start_work_unit(unit, attempt=1)
    child_session_id = str(record["child_session_id"])

    class FakeRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def run_prompt(self, session_id: str, _prompt: str) -> dict[str, Any]:
            repository.add_part(
                session_id,
                "summary",
                status="completed",
                content="not a WorkUnitResult",
            )
            repository.update_session(session_id, status="completed")
            return repository.get_session(session_id) or {}

    monkeypatch.setattr(
        "agent_session.deepagents_runtime.DeepAgentsSessionRunner",
        FakeRunner,
    )

    await service._run_work_unit(
        unit.work_unit_id,
        child_session_id,
        service._work_unit_prompt(unit, attempt=1),
        attempt=1,
    )

    updated = repository.get_work_unit_record(unit.work_unit_id)
    assert updated is not None
    assert updated["status"] == "retrying"
    events = repository.list_work_unit_events(unit.work_unit_id)
    assert events[-1]["event_type"] == "work_unit_retrying"
    assert events[-1]["payload"]["data"]["reason_code"] == "invalid_result"


@pytest.mark.asyncio
async def test_all_failed_attempts_exhaust_shared_budget_before_degraded(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit()

    for attempt in range(1, unit.budget.max_attempts + 1):
        record = await service.start_work_unit(unit, attempt=attempt)
        service._record_work_unit_failure(
            unit,
            attempt=attempt,
            child_session_id=str(record["child_session_id"]),
            reason_code="provider_failure",
            summary=f"Attempt {attempt} failed.",
        )

    updated = repository.get_work_unit_record(unit.work_unit_id)
    assert updated is not None
    assert updated["work_unit_attempt"] == unit.budget.max_attempts
    assert updated["status"] == "degraded"
    assert updated["result_json"]["verdict"] == "degraded"
    events = repository.list_work_unit_events(unit.work_unit_id)
    assert [event["event_type"] for event in events].count("work_unit_retrying") == 2
    assert events[-1]["event_type"] == "work_unit_degraded"


@pytest.mark.asyncio
async def test_stale_child_revision_cannot_update_current_attempt(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)
    monkeypatch.setattr(service, "_schedule_work_unit", _disable_schedule)
    unit = _work_unit()
    first = await service.start_work_unit(unit, attempt=1)
    old_child_id = str(first["child_session_id"])
    repository.transition_work_unit(
        unit.work_unit_id,
        expected_attempt=1,
        target_status="retrying",
        event_id="wue_prepare_retry",
        event_type="work_unit_retrying",
        payload={"reason_code": "test_retry"},
        expected_child_session_id=old_child_id,
    )
    second = await service.start_work_unit(unit, attempt=2)

    await service._run_work_unit(
        unit.work_unit_id,
        old_child_id,
        service._work_unit_prompt(unit, attempt=1),
        attempt=1,
    )

    current = repository.get_work_unit_record(unit.work_unit_id)
    assert current is not None
    assert current["work_unit_attempt"] == 2
    assert current["child_session_id"] == second["child_session_id"]
    assert current["status"] == "running"
    assert repository.list_work_unit_events(unit.work_unit_id)[-1][
        "event_type"
    ] == "work_unit_stale_result_ignored"


@pytest.mark.asyncio
async def test_legacy_start_task_remains_a_legacy_subtask(
    tmp_path,
    monkeypatch,
) -> None:
    repository = _repository(tmp_path)
    service = _service(repository)

    async def no_schedule(
        _task_id: str,
        _child_session_id: str,
        _description: str,
        *,
        recovered: bool = False,
    ) -> bool:
        _ = recovered
        return False

    monkeypatch.setattr(service, "_schedule_task", no_schedule)
    result = await service.start_task("parent-build", "explore", "Inspect code")
    task = repository.get_subtask(result["task_id"])

    assert task is not None
    assert task["record_kind"] == "legacy_async_subtask"
    assert repository.get_work_unit_record(result["task_id"]) is None
