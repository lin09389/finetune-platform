from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from agent_session.execution_plan_events import apply_execution_event
from agent_session.failure_guard import AgentLoopGuardTriggered
from agent_session.models import (
    AgentExecutionPlanRecoverRequest,
    AgentPromptRequest,
    AgentSessionCreate,
)
from agent_session.repository import AgentSessionRepository
from agent_session.service import AgentSessionService
from fastapi import BackgroundTasks


def _service(tmp_path: Path) -> AgentSessionService:
    async def model_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps(
            {
                "schema_version": "agent.goal.plan.v1",
                "goal": "recover execution plan",
                "constraints": ["preserve recovery semantics"],
                "phases": [{"id": "recover", "title": "Recover", "summary": "restore the plan", "order": 0}],
                "work_unit_candidates": [
                    {"id": "recover_node", "phase_id": "recover", "title": "Recover node", "summary": "retry the failed node"}
                ],
                "dependencies": [],
                "file_scopes": [{"path": "server/agent_session/", "mode": "read_write"}],
                "verification_requirements": [
                    {"id": "tests", "description": "run recovery tests", "command": None, "required": True}
                ],
                "risk_summaries": [{"id": "recovery", "summary": "preserve existing state", "severity": "medium"}],
                "retry_policy": {"max_replan_attempts": 1, "max_phase_retries": 1},
            }
        )

    return AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")), model_call=model_call)


def _mark_typed_work_unit_graph_active(
    service: AgentSessionService,
    session_id: str,
) -> None:
    session = service.repository.get_session(session_id)
    assert session
    metadata = dict(session.get("metadata") or {})
    metadata["phase_boundary_driver"] = "typed_work_unit.v1"
    metadata["work_unit_orchestration"] = {
        "schema_version": "agent.work_unit.orchestration.v1",
        "status": "active",
        "plan_fingerprint": "a" * 64,
        "work_unit_ids": [],
        "diagnostics": {},
    }
    service.repository.update_session(session_id, status="running", metadata=metadata)


def _session_with_plan(service: AgentSessionService, tmp_path: Path) -> str:
    session = service.create_session(AgentSessionCreate(title="recover", project_path=str(Path.cwd())))
    service.start_prompt_background(session.id, AgentPromptRequest(content="ship it"), BackgroundTasks())
    return session.id


def _mark_tool_failed(service: AgentSessionService, session_id: str) -> str:
    session = service.repository.get_session(session_id)
    assert session
    metadata = dict(session.get("metadata") or {})
    metadata = apply_execution_event(
        metadata,
        {
            "id": "event_tool_start",
            "event_type": "tool_call_started",
            "message": "tool",
            "payload": {"part_id": "part_tool", "tool": "execute"},
            "created_at": "2026-01-01T00:00:00+00:00",
        },
    )
    metadata = apply_execution_event(
        metadata,
        {
            "id": "event_failed",
            "event_type": "session_failed",
            "message": "boom",
            "payload": {"error": "boom"},
            "created_at": "2026-01-01T00:00:01+00:00",
        },
    )
    service.repository.update_session(session_id, status="needs_manual_review", metadata=metadata)
    return str(metadata["execution_plan"]["current_node_id"])


def test_recover_missing_node_is_rejected(tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)

    with pytest.raises(ValueError, match="node not found"):
        asyncio.run(
            service.recover_execution_node(
                session_id,
                "missing",
                AgentExecutionPlanRecoverRequest(action="retry_node"),
                BackgroundTasks(),
            )
        )


def test_restart_preserves_active_typed_graph_and_schedules_one_reconcile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    service = _service(tmp_path)
    session = service.create_session(
        AgentSessionCreate(title="typed recovery", project_path=str(Path.cwd()))
    )
    _mark_typed_work_unit_graph_active(service, session.id)
    scheduled: list[tuple[str, bool]] = []

    monkeypatch.setattr(
        service.background_manager,
        "schedule_work_unit_reconcile",
        lambda session_id, *, recover_running=False: scheduled.append(
            (session_id, recover_running)
        ),
    )

    first = service.recover_active_sessions_after_restart()
    second = service.recover_active_sessions_after_restart()

    assert first["preserved"] == 1
    assert first["recovered"] == 0
    assert second["preserved"] == 1
    assert service.repository.get_session(session.id)["status"] == "running"
    assert scheduled == [(session.id, True)]


def test_recover_completed_node_is_rejected(tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)

    with pytest.raises(ValueError, match="not recoverable"):
        asyncio.run(
            service.recover_execution_node(
                session_id,
                "understand_task",
                AgentExecutionPlanRecoverRequest(action="retry_node"),
                BackgroundTasks(),
            )
        )


def test_retry_node_queues_recovery_prompt_and_keeps_current_node(tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)
    node_id = _mark_tool_failed(service, session_id)
    background_tasks = BackgroundTasks()

    response = asyncio.run(
        service.recover_execution_node(
            session_id,
            node_id,
            AgentExecutionPlanRecoverRequest(action="retry_node", instruction="continue carefully"),
            background_tasks,
        )
    )

    assert len(background_tasks.tasks) == 1
    assert response.node_id == node_id
    assert response.action == "retry_node"
    assert response.execution_plan
    assert response.execution_plan.current_node_id == node_id
    node = next(item for item in response.execution_plan.nodes if item["id"] == node_id)
    assert node["status"] == "running"
    assert node["recoverable"] is False
    assert node["recovery_attempts"] == 1
    assert node["output"]["recovery_history"]


def test_retry_node_rearms_loop_guard_and_preserves_block_history(tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)
    node_id = _mark_tool_failed(service, session_id)
    session = service.repository.get_session(session_id)
    assert session
    metadata = dict(session.get("metadata") or {})
    metadata["loop_guard"] = {
        "blocked": True,
        "blocked_reason": "连续 3 次遇到相同工具失败。",
        "blocked_reason_code": "repeated_identical_failure",
        "blocked_signature": "signature-1",
        "repeat_count": 3,
        "threshold": 3,
        "tool": "execute",
        "input_excerpt": "python -m pytest",
        "error_excerpt": "exit code 1",
    }
    service.repository.update_session(session_id, metadata=metadata)

    response = asyncio.run(
        service.recover_execution_node(
            session_id,
            node_id,
            AgentExecutionPlanRecoverRequest(action="retry_node"),
            BackgroundTasks(),
        )
    )

    guard = response.session.metadata["loop_guard"]
    assert guard["blocked"] is False
    assert guard["repeat_count"] == 0
    assert guard["last_block"]["blocked_reason_code"] == "repeated_identical_failure"
    assert guard["history"][-1]["tool"] == "execute"

    def failed_event(index: int) -> dict[str, object]:
        part = service.repository.add_part(
            session_id,
            "tool_call",
            status="failed",
            title="execute",
            content="Command failed with exit code 1",
            payload={"tool": "execute", "input": {"command": "python -m pytest"}},
        )
        return {
            "id": f"event-rearmed-{index}",
            "session_id": session_id,
            "event_type": "tool_call_failed",
            "message": "工具调用失败：execute",
            "payload": {
                "session_id": session_id,
                "part_id": part["id"],
                "part_type": "tool_call",
                "status": "failed",
                "tool": "execute",
                "error": part["content"],
                "part": part,
            },
        }

    service._notify_event(session_id, failed_event(1))
    service._notify_event(session_id, failed_event(2))
    with pytest.raises(AgentLoopGuardTriggered):
        service._notify_event(session_id, failed_event(3))

    blocked = service.get_session(session_id)
    assert blocked.status == "needs_manual_review"
    assert blocked.metadata["loop_guard"]["blocked"] is True


def test_recover_with_existing_latch_does_not_queue_duplicate_prompt(tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)
    node_id = _mark_tool_failed(service, session_id)
    service._set_recovery_latch(session_id, node_id, "rec_existing", "retry_node")
    background_tasks = BackgroundTasks()

    response = asyncio.run(
        service.recover_execution_node(
            session_id,
            node_id,
            AgentExecutionPlanRecoverRequest(action="retry_node"),
            background_tasks,
        )
    )

    assert len(background_tasks.tasks) == 0
    assert response.node_id == node_id
    assert response.action == "retry_node"


def test_recover_rejects_when_background_task_is_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)
    node_id = _mark_tool_failed(service, session_id)
    monkeypatch.setattr(service, "_has_running_prompt_task", lambda _session_id: True)

    with pytest.raises(ValueError, match="running background task"):
        asyncio.run(
            service.recover_execution_node(
                session_id,
                node_id,
                AgentExecutionPlanRecoverRequest(action="retry_node"),
                BackgroundTasks(),
            )
        )


def test_recovery_start_failure_records_manual_review(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)
    node_id = _mark_tool_failed(service, session_id)

    def fail_start(*_args, **_kwargs):
        raise RuntimeError("cannot queue")

    monkeypatch.setattr(service, "_start_recovery_prompt_background", fail_start)

    with pytest.raises(RuntimeError, match="cannot queue"):
        asyncio.run(
            service.recover_execution_node(
                session_id,
                node_id,
                AgentExecutionPlanRecoverRequest(action="retry_node"),
                BackgroundTasks(),
            )
        )

    session = service.repository.get_session(session_id)
    assert session
    assert session["status"] == "needs_manual_review"
    node = next(item for item in session["metadata"]["execution_plan"]["nodes"] if item["id"] == node_id)
    assert node["recovery_error"] == "cannot queue"


def test_workspace_repairs_plan_and_exposes_recovery_timeline(tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)
    node_id = _mark_tool_failed(service, session_id)
    session = service.repository.get_session(session_id)
    assert session
    service._event(
        session_id,
        "node_recovery_requested",
        "recover requested",
        {"node_id": node_id, "recovery_id": "rec_workspace", "action": "retry_node", "summary": "recover requested"},
    )
    session = service.repository.get_session(session_id)
    assert session
    metadata = dict(session.get("metadata") or {})
    plan = dict(metadata["execution_plan"])
    plan["current_node_id"] = "missing"
    plan["edges"] = [{"from": "missing", "to": "also_missing", "type": "depends_on"}]
    metadata["execution_plan"] = plan
    service.repository.update_session(session_id, metadata=metadata)

    workspace = service.get_workspace(session_id)

    assert workspace.execution_plan.current_node_id != "missing"
    assert workspace.diagnostics["execution_plan_warnings"]
    assert any(item.type == "recovery" for item in workspace.execution_timeline)


def test_restart_subagent_creates_new_task_linkage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    service = _service(tmp_path)
    session_id = _session_with_plan(service, tmp_path)
    session = service.repository.get_session(session_id)
    assert session
    metadata = apply_execution_event(
        dict(session.get("metadata") or {}),
        {
            "id": "event_sub_failed",
            "event_type": "async_subtask_failed",
            "message": "child failed",
            "payload": {"task_id": "agt_old", "agent_name": "explore", "summary": "child failed"},
            "created_at": "2026-01-01T00:00:00+00:00",
        },
    )
    service.repository.create_subtask(
        {
            "id": "agt_old",
            "parent_session_id": session_id,
            "agent_name": "explore",
            "status": "failed",
            "input_json": {"description": "inspect repo", "subagent_type": "explore"},
            "result_json": {},
        }
    )
    service.repository.update_session(session_id, status="needs_manual_review", metadata=metadata)
    node_id = str(metadata["execution_plan"]["current_node_id"])
    captured: dict[str, str] = {}

    async def fake_start_task(parent_session_id: str, subagent_type: str, description: str):
        captured.update({"parent": parent_session_id, "agent": subagent_type, "description": description})
        return {"task_id": "agt_new"}

    monkeypatch.setattr(service.async_subagent_service, "start_task", fake_start_task)

    response = asyncio.run(
        service.recover_execution_node(
            session_id,
            node_id,
            AgentExecutionPlanRecoverRequest(action="restart_subagent", instruction="retry with logs"),
            BackgroundTasks(),
        )
    )

    assert response.started_task_id == "agt_new"
    assert captured["agent"] == "explore"
    assert "inspect repo" in captured["description"]
    node = next(item for item in response.execution_plan.nodes if item["id"] == node_id)
    assert node["output"]["previous_task_id"] == "agt_old"
    assert node["output"]["recovery_task_id"] == "agt_new"
    assert node["output"]["recovery_history"][-1]["new_task_id"] == "agt_new"
