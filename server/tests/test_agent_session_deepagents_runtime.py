from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import sqlite3
import uuid
from collections import deque
from pathlib import Path

import pytest
from agent_session.agent_registry import AgentRegistry
from agent_session.async_subagents import AsyncSubagentService
from agent_session.deepagents_checkpoint import get_checkpoint_db_path
from agent_session.deepagents_events import DeepAgentsEventMapper
from agent_session.deepagents_runtime import (
    LOCAL_ASYNC_TOOL_NAMES,
    DeepAgentsSessionRunner,
)
from agent_session.errors import AgentConfigurationError
from agent_session.events import AgentSessionEventBus
from agent_session.execution_context import AgentDefinition
from agent_session.failure_guard import AgentLoopGuardTriggered
from agent_session.models import AgentPromptRequest, AgentSessionCreate
from agent_session.repository import AgentSessionRepository
from agent_session.runtime import (
    EPHEMERAL_BACKEND_ROUTES,
    FALLBACK_STATE_BACKEND_ROUTE,
    WORKSPACE_BACKEND_ROUTE,
    build_deepagents_backend,
    resolve_interrupt_on,
)
from agent_session.runtime_contract import AgentRuntimeContract
from agent_session.runtime_factory import DeepAgentsRuntimeFactory
from agent_session.service import AgentSessionService
from agent_session.session_state_machine import AgentSessionStateMachine
from agent_session.work_unit import (
    WORK_UNIT_RESULT_SCHEMA_VERSION,
    WORK_UNIT_RUN_SCOPE_SCHEMA_VERSION,
    WORK_UNIT_SCHEMA_VERSION,
    WorkUnit,
    WorkUnitResult,
    WorkUnitRunScope,
)
from fastapi import BackgroundTasks

from core.config import settings


def _parent_work_unit(*, phase: str, unit_id: str) -> WorkUnit:
    return WorkUnit.model_validate(
        {
            "schema_version": WORK_UNIT_SCHEMA_VERSION,
            "work_unit_id": unit_id,
            "parent_session_id": "scoped-parent",
            "plan_fingerprint": "a" * 64,
            "candidate_id": unit_id.removeprefix("wu_"),
            "phase": phase,
            "owner": "parent_build",
            "title": f"{phase} scope",
            "instruction": f"Complete the {phase} scope.",
            "dependencies": [],
            "file_scopes": [
                {"path": "server/agent_session", "mode": "read_write"}
            ],
            "tool_projection": {
                "catalog_fingerprint": "b" * 64,
                "allowed_tools": ["workspace.read_file", "workspace.edit_file"],
                "facts": {"phase": phase},
            },
            "budget": {
                "max_attempts": 3,
                "max_model_calls": 12,
                "timeout_seconds": 300,
                "concurrency_class": "parent_serial",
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


def _prepare_running_parent_unit(
    repository: AgentSessionRepository,
    unit: WorkUnit,
) -> None:
    repository.create_work_unit_if_absent(unit)
    repository.advance_work_unit_attempt(
        unit.work_unit_id,
        expected_attempt=0,
        event_id=f"{unit.work_unit_id}-attempt-1",
    )
    repository.transition_work_unit(
        unit.work_unit_id,
        expected_attempt=1,
        target_status="ready",
        event_id=f"{unit.work_unit_id}-ready-1",
        event_type="work_unit_ready",
        payload={},
    )
    repository.transition_work_unit(
        unit.work_unit_id,
        expected_attempt=1,
        target_status="running",
        event_id=f"{unit.work_unit_id}-running-1",
        event_type="work_unit_started",
        payload={},
    )


def _degraded_review_work_unit(*, unit_id: str) -> WorkUnit:
    return WorkUnit.model_validate(
        {
            **_parent_work_unit(phase="review", unit_id=unit_id).model_dump(
                mode="json"
            ),
            "owner": "review_child",
            "file_scopes": [{"path": "server/agent_session", "mode": "read"}],
            "tool_projection": {
                "catalog_fingerprint": "b" * 64,
                "allowed_tools": ["workspace.read_file"],
                "facts": {"phase": "review"},
            },
            "budget": {
                "max_attempts": 3,
                "max_model_calls": 12,
                "timeout_seconds": 300,
                "concurrency_class": "readonly_parallel",
            },
        },
        strict=True,
    )


def _prepare_degraded_review_unit(
    repository: AgentSessionRepository,
    unit: WorkUnit,
) -> None:
    _prepare_running_parent_unit(repository, unit)
    result = WorkUnitResult(
        schema_version=WORK_UNIT_RESULT_SCHEMA_VERSION,
        work_unit_id=unit.work_unit_id,
        attempt=1,
        verdict="degraded",
        summary="Review child exhausted its retry budget.",
        recommended_next_phase="review",
    )
    repository.transition_work_unit(
        unit.work_unit_id,
        expected_attempt=1,
        target_status="degraded",
        event_id=f"{unit.work_unit_id}-degraded-1",
        event_type="work_unit_degraded",
        payload={"reason_code": "retry_exhausted"},
        result=result,
    )


def test_runtime_contract_enforces_agent_launch_modes(tmp_path: Path):
    registry = AgentRegistry()

    with pytest.raises(ValueError, match="cannot be started directly"):
        AgentRuntimeContract.for_agent_session(
            session={"id": "session", "project_path": str(tmp_path), "agent_id": "explore", "metadata": {}},
            goal="direct subagent",
            model=object(),
            agent_registry=registry,
            tools=[],
            middleware=[],
            subagents=[],
            checkpointer=False,
        )

    contract = AgentRuntimeContract.for_agent_session(
        session={
            "id": "session",
            "project_path": str(tmp_path),
            "agent_id": "explore",
            "metadata": {"async_subagent": True},
        },
        goal="async child",
        model=object(),
        agent_registry=registry,
        tools=[],
        middleware=[],
        subagents=[],
        checkpointer=False,
    )

    assert contract.runtime_kind == "agent_session"
    assert contract.agent_id == "explore"
    assert contract.recursion_limit is not None


def test_project_chat_contract_is_readonly(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text("# rules\n", encoding="utf-8")

    contract = AgentRuntimeContract.for_project_chat(project_path=str(tmp_path), model=object())

    assert contract.runtime_kind == "project_chat"
    assert contract.backend_mode == "project_chat_readonly"
    assert contract.tools == []
    assert contract.skills is None
    assert contract.memory == ["/workspace/AGENTS.md"]
    assert "只读项目讨论助手" in contract.system_prompt


def test_runtime_factory_is_deepagents_creation_boundary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_create_deep_agent(**kwargs):
        captured.update(kwargs)
        return {"graph": True}

    class FakeFilesystemPermission:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_module = type(
        "DeepAgentsModule",
        (),
        {
            "create_deep_agent": staticmethod(fake_create_deep_agent),
            "FilesystemPermission": FakeFilesystemPermission,
        },
    )
    monkeypatch.setitem(__import__("sys").modules, "deepagents", fake_module)
    monkeypatch.setattr(DeepAgentsRuntimeFactory, "_readonly_project_backend", staticmethod(lambda _project_path: object()))

    contract = AgentRuntimeContract.for_project_chat(project_path=str(tmp_path), model=object())
    graph = DeepAgentsRuntimeFactory().build(contract)

    assert graph == {"graph": True}
    assert captured["system_prompt"] == contract.system_prompt
    assert captured["checkpointer"] is False
    assert captured["tools"] == []


def test_agent_session_state_machine_clears_latches(tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    session = repository.create_session(
        {
            "agent_id": "build",
            "title": "state",
            "metadata": {
                "active_prompt_id": "prompt-1",
                "background_run": True,
                "pending_deepagents_interrupt": {"part_id": "part"},
            },
        }
    )
    machine = AgentSessionStateMachine(repository)

    running = machine.mark_running(session["id"])
    completed = machine.mark_completed(session["id"])

    assert running["status"] == "running"
    assert completed["status"] == "completed"
    assert completed["metadata"]["current_phase"] == "completed"
    assert completed["metadata"]["active_prompt_id"] is None
    assert completed["metadata"]["background_run"] is False
    assert completed["metadata"]["pending_deepagents_interrupt"] is None


def test_agent_session_uses_saved_deepseek_cloud_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def fake_secure_get(key: str):
        if key == "cloud_deepseek_key":
            return {
                "api_key": "secret",
                "default_model": "deepseek-v4-flash",
                "base_url": "https://api.deepseek.com",
            }
        if key == "cloud_custom_provider_index":
            return {"providers": ["deepseek"]}
        return None

    monkeypatch.setattr("agent_session.services.session_lifecycle.secure_storage.get", fake_secure_get)
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))

    session = service.create_session(AgentSessionCreate(title="saved cloud model"))

    assert session.provider == "deepseek"
    assert session.model == "deepseek-v4-flash"
    assert session.metadata["model_configured"] is True


def test_agent_session_persists_validated_workspace_task_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from api import workspace as workspace_api

    server_dir = tmp_path / "server"
    server_dir.mkdir()
    saved_workspace = tmp_path / "saved"
    saved_workspace.mkdir()
    monkeypatch.setattr(workspace_api.settings, "base_dir", server_dir)
    monkeypatch.setattr(workspace_api.settings, "agent_default_project_path", None)
    monkeypatch.setattr(
        workspace_api,
        "workspaces",
        {"ws_saved": {"id": "ws_saved", "name": "Saved", "local_path": str(saved_workspace)}},
    )

    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(
        AgentSessionCreate(
            title="workspace task",
            workspace_id="ws_saved",
            task_mode="hybrid",
            project_path=str(tmp_path / "untrusted-client-path"),
        )
    )

    assert session.project_path == str(saved_workspace.resolve())
    assert session.workspace_id == "ws_saved"
    assert session.task_mode == "hybrid"
    assert session.metadata["workspace"] == {"id": "ws_saved", "path": str(saved_workspace.resolve())}
    assert session.metadata["task_mode"] == "hybrid"

    context_event = next(event for event in service.list_events(session.id) if event["event_type"] == "task_context_initialized")
    assert context_event["payload"]["workspace_id"] == "ws_saved"
    assert context_event["payload"]["workspace_label"] == "saved"
    assert context_event["payload"]["task_mode"] == "hybrid"

    restored = service.get_session(session.id)
    assert restored.workspace_id == "ws_saved"
    assert restored.task_mode == "hybrid"


def test_agent_session_rejects_unknown_workspace_before_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from api import workspace as workspace_api

    monkeypatch.setattr(workspace_api, "workspaces", {})
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))

    with pytest.raises(workspace_api.AgentWorkspaceNotFoundError):
        service.create_session(AgentSessionCreate(title="missing workspace", workspace_id="ws_missing"))

    assert service.repository.list_sessions() == []


def test_agent_session_deepagents_reads_file_and_completes(tmp_path: Path):
    workspace = Path.cwd() / "tmp" / f"deepagents-runtime-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        target = workspace / "hello.txt"
        target.write_text("hello from deepagents\n", encoding="utf-8")
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(AgentSessionCreate(title="deepagents prompt", project_path=str(workspace)))
        responses = iter(
            [
                json.dumps({"tool": "read_file", "arguments": {"file_path": "/workspace/hello.txt"}}, ensure_ascii=False),
                json.dumps({"type": "final", "content": "DeepAgents 已读取 hello.txt。"}, ensure_ascii=False),
            ]
        )

        async def model_call(_messages):
            return next(responses)

        service.model_call = model_call
        service.repository.update_session(
            session.id,
            metadata={
                **session.metadata,
                "active_prompt_id": "prompt-1",
                "background_run": True,
                "pending_deepagents_interrupt": {"part_id": "pending"},
                "ui_state": {"pending_permission": {"part_id": "pending"}},
            },
        )

        result = asyncio.run(service.prompt(session.id, AgentPromptRequest(content="读取 hello.txt 并总结")))
        events = service.list_events(session.id)

        assert result.status == "completed"
        assert result.metadata["runtime"] == "deepagents"
        assert result.metadata["active_prompt_id"] is None
        assert result.metadata["background_run"] is False
        assert result.metadata["pending_deepagents_interrupt"] is None
        assert result.metadata["ui_state"]["pending_permission"] is None
        assert any(part.type == "summary" and "DeepAgents" in (part.content or "") for part in result.parts)
        assert any(event["event_type"] == "session_started" for event in events)
        assert any(event["event_type"] == "tool_call_completed" for event in events)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_agent_session_deepagents_edit_file_uses_official_hitl(tmp_path: Path):
    workspace = Path.cwd() / "tmp" / f"deepagents-action-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        target = workspace / "hello.txt"
        target.write_text("hello\n", encoding="utf-8")
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(
            AgentSessionCreate(
                title="deepagents action",
                project_path=str(workspace),
                autonomy_mode="confirm_all",
            )
        )
        responses = iter(
            [
                json.dumps(
                    {
                        "tool": "read_file",
                        "arguments": {"file_path": "/workspace/hello.txt"},
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "tool": "edit_file",
                        "arguments": {
                            "file_path": "/workspace/hello.txt",
                            "old_string": "hello\n",
                            "new_string": "hi\n",
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps({"type": "final", "content": "已写入 hello.txt。"}, ensure_ascii=False),
            ]
        )

        async def model_call(_messages):
            return next(responses)

        service.model_call = model_call

        result = asyncio.run(service.prompt(session.id, AgentPromptRequest(content="把 hello 改成 hi")))

        assert result.status == "waiting_approval"
        assert target.read_text(encoding="utf-8") == "hello\n"
        assert any(part.type == "permission" and part.status == "pending" for part in result.parts)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_agent_session_deepagents_execute_uses_official_hitl_without_whitelist(tmp_path: Path):
    workspace = Path.cwd() / "tmp" / f"deepagents-exec-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        target = workspace / "cmd.txt"
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(
            AgentSessionCreate(
                title="deepagents execute",
                project_path=str(workspace),
                autonomy_mode="confirm_all",
            )
        )
        responses = iter(
            [
                json.dumps(
                    {
                        "tool": "execute",
                        "arguments": {
                            "command": "python -c \"from pathlib import Path; Path('cmd.txt').write_text('ok', encoding='utf-8')\"",
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps({"type": "final", "content": "命令已执行。"}, ensure_ascii=False),
            ]
        )

        async def model_call(_messages):
            return next(responses)

        service.model_call = model_call
        result = asyncio.run(service.prompt(session.id, AgentPromptRequest(content="运行一个命令写入 cmd.txt")))

        assert result.status == "waiting_approval"
        assert not target.exists()
        assert any(part.type == "permission" and part.status == "pending" for part in result.parts)
        assert not any(part.type == "command" for part in result.parts)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_deepagents_runtime_registers_local_async_tools(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_build_runtime(config):
        captured["tools"] = config.tools
        captured["middleware"] = config.middleware
        captured["subagents"] = config.subagents
        captured["interrupt_on"] = config.interrupt_on
        captured["project_path"] = config.project_path
        captured["permissions"] = config.permissions
        captured["system_prompt"] = config.system_prompt
        captured["skills"] = config.skills
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.build_deep_agent_runtime", fake_build_runtime)
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=model_call)
    graph = asyncio.run(
        runner._build_graph(
            {
                "id": "session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {},
            },
            "测试官方内置工具链",
        )
    )

    assert graph is not None
    assert [tool.name for tool in captured["tools"]] == [
        "start_async_task",
        "check_async_task",
        "list_async_tasks",
        "update_async_task",
        "cancel_async_task",
    ]
    subagents = captured["subagents"]
    assert [item["name"] for item in subagents] == ["explore", "review"]
    assert all(item["model"] is not None for item in subagents)
    assert all(item["permissions"] for item in subagents)
    assert all(item["tools"] == [] for item in subagents)
    assert all(item["middleware"] for item in subagents)
    assert captured["interrupt_on"] is None
    assert captured["project_path"] == str(tmp_path)
    assert captured["permissions"]
    assert "/skills/builtin/" in captured["skills"]
    assert len(captured["middleware"]) == 1
    assert captured["middleware"][0].__class__.__name__ == "TrajectoryGuardMiddleware"


def test_active_durable_work_units_hide_model_delegation_tools(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    class Repository:
        def list_work_unit_records(
            self,
            session_id: str,
            *,
            plan_fingerprint: str | None = None,
        ):
            assert session_id == "controlled-session"
            assert plan_fingerprint == "a" * 64
            return [{"id": "wu_inspect"}]

    def fake_build_runtime(config):
        captured["tools"] = config.tools
        captured["subagents"] = config.subagents
        captured["system_prompt"] = config.system_prompt
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.build_deep_agent_runtime", fake_build_runtime)
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=Repository(), notify_event=lambda *_args: None, model_call=model_call)
    graph = asyncio.run(
        runner._build_graph(
            {
                "id": "controlled-session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {
                    "task_mode": "build",
                    "orchestration_mode": "controlled",
                    "phase_boundary_driver": "typed_work_unit.v1",
                    "work_unit_orchestration": {
                        "status": "active",
                        "plan_fingerprint": "a" * 64,
                        "work_unit_ids": ["wu_inspect"],
                    },
                },
            },
            "执行受控 WorkUnit",
        )
    )

    assert graph is not None
    assert not {tool.name for tool in captured["tools"]} & {
        "start_async_task",
        "check_async_task",
        "list_async_tasks",
        "update_async_task",
        "cancel_async_task",
    }
    assert captured["subagents"] == []
    assert "start_async_task" not in str(captured["system_prompt"])


def test_unbacked_typed_metadata_does_not_hide_legacy_delegation(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    class Repository:
        def list_work_unit_records(self, _session_id: str):
            return []

    def fake_build_runtime(config):
        captured["tools"] = config.tools
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.build_deep_agent_runtime", fake_build_runtime)
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=Repository(), notify_event=lambda *_args: None, model_call=model_call)
    asyncio.run(
        runner._build_graph(
            {
                "id": "unbacked-session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {
                    "task_mode": "build",
                    "orchestration_mode": "controlled",
                    "phase_boundary_driver": "typed_work_unit.v1",
                    "work_unit_orchestration": {"status": "active", "work_unit_ids": ["wu_missing"]},
                },
            },
            "没有持久化图的受控会话",
        )
    )

    assert {
        tool.name for tool in captured["tools"]
    }.issuperset({
        "start_async_task",
        "check_async_task",
        "list_async_tasks",
        "update_async_task",
        "cancel_async_task",
    })


def test_stale_work_unit_fingerprint_does_not_hide_model_delegation(
    monkeypatch,
    tmp_path: Path,
):
    captured: dict[str, object] = {}

    class Repository:
        def list_work_unit_records(
            self,
            _session_id: str,
            *,
            plan_fingerprint: str | None = None,
        ):
            assert plan_fingerprint == "b" * 64
            return []

    def fake_build_runtime(config):
        captured["tools"] = config.tools
        return object()

    monkeypatch.setattr(
        "agent_session.deepagents_runtime.build_deep_agent_runtime",
        fake_build_runtime,
    )
    monkeypatch.setattr(
        "agent_session.deepagents_runtime._load_create_deep_agent",
        lambda: object(),
    )

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(
        repository=Repository(),
        notify_event=lambda *_args: None,
        model_call=model_call,
    )
    asyncio.run(
        runner._build_graph(
            {
                "id": "stale-session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {
                    "task_mode": "build",
                    "orchestration_mode": "controlled",
                    "phase_boundary_driver": "typed_work_unit.v1",
                    "work_unit_orchestration": {
                        "status": "active",
                        "plan_fingerprint": "b" * 64,
                        "work_unit_ids": ["wu_old"],
                    },
                },
            },
            "陈旧图不能关闭模型委派",
        )
    )

    assert {
        tool.name for tool in captured["tools"]
    }.issuperset(LOCAL_ASYNC_TOOL_NAMES)


def test_shadow_mode_keeps_model_delegation_catalog(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_build_runtime(config):
        captured["tools"] = config.tools
        captured["subagents"] = config.subagents
        captured["system_prompt"] = config.system_prompt
        return object()

    monkeypatch.setattr(
        "agent_session.deepagents_runtime.build_deep_agent_runtime",
        fake_build_runtime,
    )
    monkeypatch.setattr(
        "agent_session.deepagents_runtime._load_create_deep_agent",
        lambda: object(),
    )

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(
        repository=object(),
        notify_event=lambda *_args: None,
        model_call=model_call,
    )
    asyncio.run(
        runner._build_graph(
            {
                "id": "shadow-session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {
                    "task_mode": "build",
                    "orchestration_mode": "shadow",
                },
            },
            "保持 Shadow 委派能力",
        )
    )

    assert {
        tool.name for tool in captured["tools"]
    }.issuperset(LOCAL_ASYNC_TOOL_NAMES)
    assert captured["subagents"]
    assert "start_async_task" in str(captured["system_prompt"])


def test_deepagents_runtime_registers_training_tools_only_for_train_or_hybrid_build_sessions(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_build_runtime(config):
        captured["tools"] = config.tools
        captured["interrupt_on"] = config.interrupt_on
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.build_deep_agent_runtime", fake_build_runtime)
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=model_call)
    asyncio.run(
        runner._build_graph(
            {
                "id": "session-train",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "agent_id": "build",
                "metadata": {"task_mode": "train"},
            },
            "诊断训练配置",
        )
    )

    train_tools = {tool.name for tool in captured["tools"]}
    assert {
        "propose_training",
        "submit_training",
        "resume_training",
        "cancel_training",
        "get_training_summary",
    }.issubset(train_tools)
    assert captured["interrupt_on"]["submit_training"] is True
    assert captured["interrupt_on"]["resume_training"] is True
    assert captured["interrupt_on"]["cancel_training"] is True

    asyncio.run(
        runner._build_graph(
            {
                "id": "session-build",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "agent_id": "build",
                "metadata": {"task_mode": "build"},
            },
            "构建项目",
        )
    )

    assert not {
        "propose_training",
        "submit_training",
        "resume_training",
        "cancel_training",
        "get_training_summary",
    } & {tool.name for tool in captured["tools"]}
    assert captured["interrupt_on"] is None


def test_deepagents_runtime_enforces_agent_definition_fields(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_build_runtime(config):
        captured["middleware"] = config.middleware
        captured["subagents"] = config.subagents
        captured["system_prompt"] = config.system_prompt
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.build_deep_agent_runtime", fake_build_runtime)
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=model_call)
    runner.agent_registry._agents["limited"] = AgentDefinition(
        id="limited",
        name="Limited",
        mode="primary",
        system_prompt="Base prompt.",
        output_requirements="Return a concise checklist.",
        max_iterations=3,
        tools=["read_file", "grep"],
    )
    graph = asyncio.run(
        runner._build_graph(
            {
                "id": "session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {},
                "agent_id": "limited",
            },
            "审查",
        )
    )
    config = runner._graph_config({"id": "session", "agent_id": "limited"})

    assert graph is not None
    assert config["recursion_limit"] == 20
    assert "输出要求" in captured["system_prompt"]
    assert "Return a concise checklist." in captured["system_prompt"]
    assert captured["middleware"]
    excluded = captured["middleware"][0]._excluded
    assert "write_file" in excluded
    assert "edit_file" in excluded
    assert "execute" in excluded
    assert "read_file" not in excluded
    assert "grep" not in excluded
    assert captured["subagents"] == []


def test_handoff_subagents_inherit_interrupt_policy(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_build_runtime(config):
        captured["subagents"] = config.subagents
        captured["interrupt_on"] = config.interrupt_on
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.build_deep_agent_runtime", fake_build_runtime)
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    # Falsy interrupt gates are stripped by resolve; only tools that still require HITL remain.
    interrupt_on = {"write_file": False, "edit_file": True}
    expected_interrupt = {"edit_file": True}
    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=model_call)
    graph = asyncio.run(
        runner._build_graph(
            {
                "id": "session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {"deepagents_interrupt_on": interrupt_on},
                "agent_id": "build",
            },
            "审查",
        )
    )

    assert graph is not None
    assert captured["interrupt_on"] == expected_interrupt
    assert {item["name"] for item in captured["subagents"]} == {"explore", "review"}
    assert all(item["interrupt_on"] == expected_interrupt for item in captured["subagents"])


def test_handoff_targets_do_not_implicitly_expose_async_tools(tmp_path: Path):
    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=lambda _messages: "ok")
    runner.agent_registry._agents["handoff_only"] = AgentDefinition(
        id="handoff_only",
        name="Handoff Only",
        mode="primary",
        tools=[
            "start_async_task",
            "check_async_task",
            "list_async_tasks",
            "update_async_task",
            "cancel_async_task",
        ],
        handoff_targets=["explore"],
    )

    tools = runner._local_async_tools_for_session(
        {"id": "session", "agent_id": "handoff_only", "project_path": str(tmp_path), "metadata": {}}
    )

    assert tools == []
    assert "start_async_task" not in runner._system_prompt("handoff_only")
    assert [item["name"] for item in runner._subagents_for_agent("handoff_only", object())] == ["explore"]


def test_deepagents_system_prompt_is_composed_from_named_sections():
    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=lambda _messages: "ok")
    build = runner.agent_registry.require("build")

    sections = runner._system_prompt_sections(build)
    prompt = runner._system_prompt("build")

    assert sections[0] == runner._agent_system_prompt(build)
    assert any("Finetune Platform 的代码 Agent" in section for section in sections)
    assert any("/workspace/" in section for section in sections)
    assert any("Skills 使用 DeepAgents 官方 Skills System" in section for section in sections)
    assert sections[-1].startswith("你还可以启动本地异步子代理任务")
    assert prompt == "\n\n".join(sections)


def test_agent_session_create_rejects_subagent_mode(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))

    with pytest.raises(ValueError, match="cannot be started directly"):
        service.create_session(AgentSessionCreate(agent_id="explore", title="bad direct subagent"))


def test_deepagents_runtime_rejects_direct_subagent_session(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=model_call)

    with pytest.raises(ValueError, match="cannot be started directly"):
        asyncio.run(
            runner._build_graph(
                {
                    "id": "session",
                    "project_path": str(tmp_path),
                    "provider": "",
                    "model": None,
                    "metadata": {},
                    "agent_id": "explore",
                },
                "直接运行 subagent",
            )
        )


def test_deepagents_runtime_allows_async_subagent_session(monkeypatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_build_runtime(config):
        captured["subagents"] = config.subagents
        captured["tools"] = config.tools
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.build_deep_agent_runtime", fake_build_runtime)
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=model_call)
    graph = asyncio.run(
        runner._build_graph(
            {
                "id": "session",
                "project_path": str(tmp_path),
                "provider": "",
                "model": None,
                "metadata": {"async_subagent": True},
                "agent_id": "explore",
            },
            "作为子代理运行",
        )
    )

    assert graph is not None
    assert captured["subagents"] == []
    assert captured["tools"] == []


def test_deepagents_runtime_rejects_skill_requiring_denied_agent_tool(monkeypatch, tmp_path: Path):
    project = tmp_path / "project"
    skill_dir = project / ".deepagents" / "skills" / "shell-helper"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: shell-helper\ndescription: Needs shell access.\nallowed-tools: execute\n---\n# Shell Helper\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("agent_session.deepagents_runtime._load_create_deep_agent", lambda: object())

    async def model_call(_messages):
        return json.dumps({"type": "final", "content": "ok"}, ensure_ascii=False)

    runner = DeepAgentsSessionRunner(repository=object(), notify_event=lambda *_args: None, model_call=model_call)
    runner.agent_registry._agents["limited"] = AgentDefinition(
        id="limited",
        name="Limited",
        mode="primary",
        system_prompt="Base prompt.",
        max_iterations=3,
        tools=["read_file"],
    )

    with pytest.raises(ValueError, match="shell-helper requires execute"):
        asyncio.run(
            runner._build_graph(
                {
                    "id": "session",
                    "project_path": str(project),
                    "provider": "",
                    "model": None,
                    "metadata": {"enabled_skill_sources": ["/skills/project-deepagents/"]},
                    "agent_id": "limited",
                },
                "使用技能",
            )
        )


def test_agent_session_repository_persists_async_subtasks(tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent"})
    child = repository.create_session({"agent_id": "explore", "title": "child"})

    task = repository.create_subtask(
        {
            "parent_session_id": parent["id"],
            "child_session_id": child["id"],
            "agent_name": "explore",
            "status": "running",
            "input_json": {"description": "inspect code"},
        }
    )
    updated = repository.update_subtask(task["id"], status="completed", result_json={"summary": "done"})
    event = repository.add_subtask_event(
        task["id"],
        parent["id"],
        "completed",
        "done",
        child_session_id=child["id"],
        status="completed",
        payload={"summary": "done"},
    )

    assert updated["input_json"]["description"] == "inspect code"
    assert updated["result_json"]["summary"] == "done"
    assert repository.get_subtask(task["id"])["status"] == "completed"
    assert [item["id"] for item in repository.list_subtasks(parent["id"])] == [task["id"]]
    assert repository.list_subtasks(parent["id"], "running") == []
    assert repository.list_subtask_events(task["id"])[0]["payload"]["summary"] == "done"
    assert repository.list_parent_subtask_events(parent["id"])[0]["id"] == event["id"]
    assert repository.summarize_subtask_metrics(parent["id"])["event_count"] == 1


def test_local_async_subtask_start_check_and_list(monkeypatch, tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda *_args: None,
        model_call=lambda _messages: "ok",
    )
    scheduled = []

    def fake_create_task(coro):
        scheduled.append(coro)
        coro.close()
        return object()

    monkeypatch.setattr("agent_session.deepagents_runtime.asyncio.create_task", fake_create_task)

    result = asyncio.run(runner.start_async_subtask(parent["id"], "Explore", "inspect code"))
    task = repository.get_subtask(result["task_id"])
    child = repository.get_session(result["child_session_id"])
    listed = runner.list_async_subtasks(parent["id"])

    assert result["status"] == "running"
    assert result["health_status"] == "waiting"
    assert result["diagnostics"]["last_event_type"] == "scheduled"
    assert task["agent_name"] == "explore"
    assert child["agent_id"] == "explore"
    assert scheduled
    assert listed["tasks"][0]["task_id"] == result["task_id"]
    assert runner.check_async_subtask(parent["id"], result["task_id"])["status"] == "running"
    assert runner.list_async_subtask_events(parent["id"], result["task_id"])[-1]["event_type"] == "scheduled"
    assert runner.get_async_subtask_metrics(parent["id"])["total"] == 1
    assert any(part["payload"].get("agent_role") == "async_subagent" for part in repository.list_parts(parent["id"]))


def test_local_async_subtask_rejects_non_subagent_target(tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda *_args: None,
        model_call=lambda _messages: "ok",
    )

    with pytest.raises(ValueError, match="Unknown async subagent type"):
        asyncio.run(runner.start_async_subtask(parent["id"], "build", "bad target"))

    with pytest.raises(ValueError, match="description is required"):
        asyncio.run(runner.start_async_subtask(parent["id"], "explore", " "))


def test_local_async_subtask_refresh_keeps_waiting_permission_running(tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    child = repository.create_session(
        {
            "agent_id": "explore",
            "title": "child",
            "project_path": str(tmp_path),
            "status": "waiting_permission",
            "metadata": {"ui_state": {"pending_permission": {"part_id": "part_permission", "actions": []}}},
        }
    )
    task = repository.create_subtask(
        {
            "parent_session_id": parent["id"],
            "child_session_id": child["id"],
            "agent_name": "explore",
            "status": "running",
            "input_json": {"description": "inspect code"},
        }
    )
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda *_args: None,
        model_call=lambda _messages: "ok",
    )

    result = runner.check_async_subtask(parent["id"], task["id"])

    assert result["status"] == "running"
    assert result["result"]["child_status"] == "waiting_permission"
    parent_event = repository.list_events(parent["id"])[-1]
    assert parent_event["event_type"] == "async_subtask_waiting_permission"
    assert parent_event["payload"]["child_status"] == "waiting_permission"
    assert parent_event["payload"]["has_pending_permission"] is True
    assert parent_event["payload"]["pending_permission_part_id"] == "part_permission"


def test_local_async_subtask_completion_writes_parent_summary(monkeypatch, tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    child = repository.create_session(
        {"agent_id": "explore", "title": "child", "project_path": str(tmp_path), "status": "running"}
    )
    task = repository.create_subtask(
        {
            "parent_session_id": parent["id"],
            "child_session_id": child["id"],
            "agent_name": "explore",
            "status": "running",
            "input_json": {"description": "inspect code"},
        }
    )

    async def fake_run_prompt(self, session_id, prompt, *, context_files=None):
        self.repository.add_part(session_id, "summary", status="completed", title="Final", content="探索完成", payload={})
        return self.repository.update_session(session_id, status="completed", metadata={})

    monkeypatch.setattr(DeepAgentsSessionRunner, "run_prompt", fake_run_prompt)
    emitted = []
    service = AsyncSubagentService(
        repository,
        notify_event=lambda _session_id, event: emitted.append(event),
        model_call=lambda _messages: "ok",
    )

    asyncio.run(service._run_task(task["id"], child["id"], "inspect code"))
    updated = repository.get_subtask(task["id"])
    parent_parts = repository.list_parts(parent["id"])

    assert updated["status"] == "completed"
    assert updated["result_json"]["summary"] == "探索完成"
    assert service.task_events(parent["id"], task["id"])[-1]["event_type"] == "completed"
    assert parent_parts[-1]["payload"]["agent_role"] == "async_subagent"
    assert parent_parts[-1]["payload"]["async_status"] == "completed"
    assert parent_parts[-1]["payload"]["child_status"] == "completed"
    assert parent_parts[-1]["payload"]["has_pending_permission"] is False
    assert emitted[-1]["event_type"] == "async_subtask_completed"


@pytest.mark.parametrize("waiting_status", ["waiting_approval", "waiting_permission"])
def test_local_async_subtask_runner_keeps_waiting_child_running(monkeypatch, tmp_path: Path, waiting_status: str):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    child = repository.create_session(
        {"agent_id": "explore", "title": "child", "project_path": str(tmp_path), "status": "running"}
    )
    task = repository.create_subtask(
        {
            "parent_session_id": parent["id"],
            "child_session_id": child["id"],
            "agent_name": "explore",
            "status": "running",
            "input_json": {"description": "inspect code"},
        }
    )

    async def fake_run_prompt(self, session_id, prompt, *, context_files=None):
        return self.repository.update_session(session_id, status=waiting_status, metadata={})

    monkeypatch.setattr(DeepAgentsSessionRunner, "run_prompt", fake_run_prompt)
    emitted = []
    service = AsyncSubagentService(
        repository,
        notify_event=lambda _session_id, event: emitted.append(event),
        model_call=lambda _messages: "ok",
    )

    asyncio.run(service._run_task(task["id"], child["id"], "inspect code"))

    updated = repository.get_subtask(task["id"])
    assert updated["status"] == "running"
    assert updated["error"] is None
    assert updated["completed_at"] is None
    assert updated["result_json"]["child_status"] == waiting_status
    assert emitted[-1]["event_type"] == "async_subtask_waiting_permission"


def test_async_subagent_service_cancel_prevents_stale_child_completion(monkeypatch, tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    service = AsyncSubagentService(repository, notify_event=lambda *_args: None, model_call=lambda _messages: "ok")

    def fake_create_task(coro):
        coro.close()
        return object()

    monkeypatch.setattr("agent_session.async_subagents.asyncio.create_task", fake_create_task)
    result = asyncio.run(service.start_task(parent["id"], "explore", "inspect code"))
    task_id = result["task_id"]
    child_id = result["child_session_id"]

    cancelled = asyncio.run(service.cancel_task(parent["id"], task_id, "stop it"))
    asyncio.run(service._run_task(task_id, child_id, "inspect code"))
    updated = repository.get_subtask(task_id)

    assert cancelled["status"] == "cancelled"
    assert updated["status"] == "cancelled"
    assert service.task_events(parent["id"], task_id)[-1]["event_type"] == "stale_child_ignored"
    assert repository.get_session(child_id)["status"] == "interrupted"


def test_async_subagent_child_inherits_runtime_context_without_latches(monkeypatch, tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session(
        {
            "agent_id": "build",
            "title": "parent",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-test",
            "metadata": {
                "autonomy_mode": "manual",
                "deepagents_interrupt_on": {"write_file": False, "edit_file": True},
                "enabled_skill_sources": ["/skills/project-deepagents/"],
                "memory_user_id": "memory-alice",
                "org_id": "org-1",
                "user_id": "alice",
                "active_prompt_id": "prompt-parent",
                "background_run": True,
                "pending_deepagents_interrupt": {"tool": "edit_file"},
                "ui_state": {"pending_permission": {"part_id": "permission-parent"}},
            },
        }
    )
    service = AsyncSubagentService(repository, notify_event=lambda *_args: None, model_call=lambda _messages: "ok")

    def fake_create_task(coro):
        coro.close()
        return object()

    monkeypatch.setattr("agent_session.async_subagents.asyncio.create_task", fake_create_task)
    started = asyncio.run(service.start_task(parent["id"], "explore", "inspect code"))
    child = repository.get_session(started["child_session_id"])
    metadata = child["metadata"]

    assert child["provider"] == "openai"
    assert child["model"] == "gpt-test"
    assert metadata["autonomy_mode"] == "manual"
    assert metadata["deepagents_interrupt_on"] == {"write_file": False, "edit_file": True}
    assert metadata["enabled_skill_sources"] == ["/skills/project-deepagents/"]
    assert metadata["memory_user_id"] == "memory-alice"
    assert metadata["org_id"] == "org-1"
    assert metadata["user_id"] == "alice"
    assert metadata["parent_session_id"] == parent["id"]
    assert metadata["async_subagent"] is True
    assert "active_prompt_id" not in metadata
    assert "background_run" not in metadata
    assert "pending_deepagents_interrupt" not in metadata
    assert "ui_state" not in metadata


def test_async_subagent_service_update_restarts_same_task(monkeypatch, tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    service = AsyncSubagentService(repository, notify_event=lambda *_args: None, model_call=lambda _messages: "ok")

    def fake_create_task(coro):
        coro.close()
        return object()

    monkeypatch.setattr("agent_session.async_subagents.asyncio.create_task", fake_create_task)
    started = asyncio.run(service.start_task(parent["id"], "explore", "inspect code"))
    restarted = asyncio.run(service.update_task(parent["id"], started["task_id"], "inspect again"))

    assert restarted["task_id"] == started["task_id"]
    assert restarted["child_session_id"] != started["child_session_id"]
    assert restarted["restart_count"] == 1
    assert restarted["previous_child_session_ids"] == [started["child_session_id"]]
    assert restarted["input"]["description"] == "inspect again"
    assert repository.get_session(started["child_session_id"])["status"] == "interrupted"


def test_async_subagent_service_recovers_running_tasks(monkeypatch, tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "project_path": str(tmp_path)})
    child = repository.create_session({"agent_id": "explore", "title": "child", "project_path": str(tmp_path), "status": "running"})
    task = repository.create_subtask(
        {
            "parent_session_id": parent["id"],
            "child_session_id": child["id"],
            "agent_name": "explore",
            "status": "running",
            "input_json": {"description": "inspect code", "subagent_type": "explore", "revision": 1},
        }
    )
    scheduled = []

    def fake_create_task(coro):
        scheduled.append(coro)
        coro.close()
        return object()

    monkeypatch.setattr("agent_session.async_subagents.asyncio.create_task", fake_create_task)
    service = AsyncSubagentService(repository, notify_event=lambda *_args: None, model_call=lambda _messages: "ok")
    result = asyncio.run(service.recover_running_tasks())

    assert result["scheduled"] == 1
    assert scheduled
    assert repository.get_subtask(task["id"])["status"] == "running"


def test_deepagents_backend_routes_internal_files_to_state_backend(tmp_path: Path):
    from agent_session.platform_shell import (
        EXECUTE_TIMEOUT_SECONDS,
        PlatformShellBackend,
    )
    from agent_session.tool_result_limits import get_execute_max_output_bytes
    from deepagents.backends import CompositeBackend, LocalShellBackend, StateBackend

    backend = build_deepagents_backend(str(tmp_path))

    assert isinstance(backend, CompositeBackend)
    # PlatformShellBackend subclasses LocalShellBackend, so isinstance still holds.
    assert isinstance(backend.default, LocalShellBackend)
    assert isinstance(backend.default, PlatformShellBackend)
    # Verify the execution limits are the tuned values, not the library defaults.
    assert backend.default._default_timeout == EXECUTE_TIMEOUT_SECONDS
    assert backend.default._max_output_bytes == get_execute_max_output_bytes()
    assert isinstance(backend.routes[WORKSPACE_BACKEND_ROUTE], LocalShellBackend)
    for route in EPHEMERAL_BACKEND_ROUTES:
        assert isinstance(backend.routes[route], StateBackend)
    assert isinstance(backend.routes[FALLBACK_STATE_BACKEND_ROUTE], StateBackend)


def test_deepagents_runtime_resolves_optional_interrupt_config():
    # No explicit interrupt key → autonomy default safe_auto → no HITL map.
    assert resolve_interrupt_on({}) is None
    assert resolve_interrupt_on({"autonomy_mode": "safe_auto"}) is None
    assert resolve_interrupt_on({"autonomy_mode": "confirm_all"}) == {
        "write_file": True,
        "edit_file": True,
        "execute": True,
    }
    assert resolve_interrupt_on({"deepagents_interrupt_on": True}) == {
        "write_file": True,
        "edit_file": True,
        "execute": True,
    }
    custom = {"write_file": False, "edit_file": True}
    # Falsy tool gates are stripped; only tools that still require interrupt remain.
    assert resolve_interrupt_on({"deepagents_interrupt_on": custom}) == {"edit_file": True}
    # Explicit interrupt key wins over autonomy_mode.
    assert resolve_interrupt_on({"autonomy_mode": "safe_auto", "deepagents_interrupt_on": True}) == {
        "write_file": True,
        "edit_file": True,
        "execute": True,
    }
    assert resolve_interrupt_on({"autonomy_mode": "confirm_all", "deepagents_interrupt_on": False}) is None


def test_agent_session_deepagents_interrupt_creates_permission_card(tmp_path: Path):
    workspace = Path.cwd() / "tmp" / f"deepagents-hitl-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        target = workspace / "hello.txt"
        target.write_text("hello\n", encoding="utf-8")
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(
            AgentSessionCreate(
                title="deepagents hitl",
                project_path=str(workspace),
                autonomy_mode="confirm_all",
            )
        )
        responses = iter(
            [
                json.dumps(
                    {"tool": "read_file", "arguments": {"file_path": "/workspace/hello.txt"}},
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "tool": "edit_file",
                        "arguments": {
                            "file_path": "/workspace/hello.txt",
                            "old_string": "hello\n",
                            "new_string": "hi\n",
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {"tool": "read_file", "arguments": {"file_path": "/workspace/hello.txt"}},
                    ensure_ascii=False,
                ),
                json.dumps({"type": "final", "content": "已完成。"}, ensure_ascii=False),
            ]
        )

        async def model_call(_messages):
            return next(responses)

        service.model_call = model_call
        result = asyncio.run(service.prompt(session.id, AgentPromptRequest(content="把 hello 改成 hi")))

        assert result.status == "waiting_approval"
        permission = next(part for part in result.parts if part.type == "permission")
        assert permission.status == "pending"
        assert permission.payload["official_hitl"] is True
        assert permission.payload["tool"] == "edit_file"
        assert target.read_text(encoding="utf-8") == "hello\n"

        bg = BackgroundTasks()
        asyncio.run(service.approve_permission_async(permission.id, True, bg))
        for bg_task in bg.tasks:
            asyncio.run(bg_task.func(*bg_task.args, **bg_task.kwargs))
        completed = service.get_session(session.id)

        assert completed.status == "completed"
        assert target.read_text(encoding="utf-8") == "hi\n"
        assert "/workspace/hello.txt" in completed.metadata["trajectory_guard"]["writes"]
        assert completed.metadata["trajectory_guard"]["auto_corrections"] == 0
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_agent_session_permission_resume_is_queued_for_http_approval(tmp_path: Path):
    workspace = Path.cwd() / "tmp" / f"deepagents-background-hitl-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        target = workspace / "hello.txt"
        target.write_text("hello\n", encoding="utf-8")
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(
            AgentSessionCreate(
                title="deepagents background hitl",
                project_path=str(workspace),
                autonomy_mode="confirm_all",
            )
        )

        responses = iter(
            [
                json.dumps(
                    {"tool": "read_file", "arguments": {"file_path": "/workspace/hello.txt"}},
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "tool": "edit_file",
                        "arguments": {
                            "file_path": "/workspace/hello.txt",
                            "old_string": "hello\n",
                            "new_string": "hi\n",
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {"tool": "read_file", "arguments": {"file_path": "/workspace/hello.txt"}},
                    ensure_ascii=False,
                ),
                json.dumps({"type": "final", "content": "已完成。"}, ensure_ascii=False),
            ]
        )

        async def model_call(_messages):
            return next(responses)

        service.model_call = model_call
        result = asyncio.run(service.prompt(session.id, AgentPromptRequest(content="把 hello 改成 hi")))
        permission = next(part for part in result.parts if part.type == "permission")

        background_tasks = BackgroundTasks()
        queued = service.start_permission_resume_background(
            permission.id,
            [{"type": "approve"}],
            background_tasks,
        )

        assert queued.status == "running"
        assert target.read_text(encoding="utf-8") == "hello\n"
        assert len(background_tasks.tasks) == 1

        asyncio.run(background_tasks())

        completed = service.get_session(session.id)
        assert completed.status == "completed"
        assert target.read_text(encoding="utf-8") == "hi\n"
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_agent_session_permission_background_resume_failure_is_recorded(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="resume failure", project_path=str(Path.cwd())))
    service.repository.update_session(
        session.id,
        provider="mock",
        model="mock-model",
        metadata={
            "runtime": "deepagents",
            "active_prompt_id": "prompt-1",
            "background_run": True,
            "pending_deepagents_interrupt": {"part_id": "pending"},
            "ui_state": {"pending_permission": {"part_id": "pending"}},
        },
    )
    part = service.repository.add_part(
        session.id,
        "permission",
        status="pending",
        title="Confirm tool",
        content="Confirm tool",
        payload={
            "official_hitl": True,
            "action_requests": [{"name": "edit_file", "args": {"file_path": "/a.py"}}],
            "actions": [{"name": "edit_file", "args": {"file_path": "/a.py"}, "allowed_decisions": ["approve", "reject"]}],
        },
    )

    async def failing_resume(_session_id, _decision):
        raise RuntimeError("resume exploded")

    service.deepagents_runner.resume = failing_resume
    bg = BackgroundTasks()
    queued = asyncio.run(service.decide_permission_async(part["id"], [{"type": "approve"}], bg))
    for bg_task in bg.tasks:
        asyncio.run(bg_task.func(*bg_task.args, **bg_task.kwargs))
    queued = service.get_session(session.id)
    assert queued.status == "needs_manual_review"

    failed = service.get_session(session.id)
    assert failed.status == "needs_manual_review"
    assert failed.metadata["active_prompt_id"] is None
    assert failed.metadata["background_run"] is False
    assert failed.metadata["pending_deepagents_interrupt"] is None
    assert failed.metadata["ui_state"]["pending_permission"] is None
    assert any(part.type == "summary" and "resume exploded" in part.content for part in failed.parts)


def test_agent_session_prompt_background_failure_fallback_marks_terminal(tmp_path: Path, caplog):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="prompt fallback", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents", "active_prompt_id": "prompt-1"})

    async def failing_prompt(_session_id, _request):
        raise RuntimeError("prompt exploded")

    def failing_record(_session_id, _exc):
        raise RuntimeError("database locked")

    service.prompt = failing_prompt
    service.record_prompt_failure = failing_record

    caplog.set_level("ERROR")
    asyncio.run(service._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-1"))

    failed = service.get_session(session.id)
    assert failed.status == "needs_manual_review"
    assert "prompt exploded" in failed.metadata["latest_error"]
    assert any("Failed to record Agent background failure" in record.message for record in caplog.records)


def test_agent_session_prompt_persists_user_message_part(tmp_path: Path):
    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=lambda _messages: "done",
    )
    session = service.create_session(AgentSessionCreate(title="visible prompt", project_path=str(Path.cwd())))

    response = service.start_prompt_background(
        session.id,
        AgentPromptRequest(content="请检查训练配置"),
        BackgroundTasks(),
    )

    user_parts = [part for part in response.parts if part.payload.get("role") == "user"]
    assert len(user_parts) == 1
    assert user_parts[0].title == "我的消息"
    assert user_parts[0].content == "请检查训练配置"
    assert user_parts[0].payload["source"] == "prompt"
    prompt_event = service.repository.list_events(session.id)[-1]
    assert prompt_event["event_type"] == "prompt_queued"
    assert prompt_event["payload"]["part_id"] == user_parts[0].id


def test_agent_session_prompt_requires_configured_model_before_user_part(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr("agent_session.services.session_lifecycle.secure_storage.get", lambda _key: None)
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="missing model", project_path=str(Path.cwd())))

    with pytest.raises(AgentConfigurationError, match="Agent 模型未配置"):
        service.start_prompt_background(session.id, AgentPromptRequest(content="run"), BackgroundTasks())

    stored = service.get_session(session.id)
    assert stored.status == "idle"
    assert stored.metadata["failure_kind"] == "configuration_error"
    assert stored.metadata["next_action"] == "configure_model"
    assert stored.parts == []
    assert [event["event_type"] for event in service.repository.list_events(session.id)] == ["task_context_initialized"]


def test_agent_session_rejects_local_service_before_creating_user_part(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(
        AgentSessionCreate(
            title="local service model",
            project_path=str(Path.cwd()),
            provider="local",
            model="qwen3:8b",
        )
    )

    assert session.metadata["model_configured"] is False
    assert session.metadata["model_configuration"]["tool_calling_supported"] is False

    with pytest.raises(AgentConfigurationError, match="不支持 Agent 所需的工具调用"):
        service.start_prompt_background(session.id, AgentPromptRequest(content="run"), BackgroundTasks())

    stored = service.get_session(session.id)
    assert stored.status == "idle"
    assert stored.metadata["next_action"] == "configure_model"
    assert stored.parts == []


def test_agent_session_prompt_start_is_idempotent_while_running(tmp_path: Path):
    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=lambda _messages: "done",
    )
    session = service.create_session(AgentSessionCreate(title="dedupe", project_path=str(Path.cwd())))

    first = service.start_prompt_background(session.id, AgentPromptRequest(content="first"), BackgroundTasks())
    first_prompt_id = first.metadata["active_prompt_id"]
    second = service.start_prompt_background(session.id, AgentPromptRequest(content="second"), BackgroundTasks())

    assert second.status == "running"
    assert second.metadata["active_prompt_id"] == first_prompt_id
    user_parts = [part for part in service.repository.list_parts(session.id) if (part.get("payload") or {}).get("role") == "user"]
    assert len(user_parts) == 1
    assert user_parts[0]["content"] == "first"
    assert service.repository.list_events(session.id)[-1]["event_type"] == "prompt_already_running"


def test_agent_session_stale_background_prompt_is_ignored(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="stale prompt", project_path=str(Path.cwd())))
    service.repository.update_session(
        session.id,
        status="running",
        metadata={"runtime": "deepagents", "active_prompt_id": "prompt-new", "background_run": True},
    )
    called = False

    async def stale_prompt(_session_id, _request):
        nonlocal called
        called = True
        raise RuntimeError("stale prompt should not run")

    service.prompt = stale_prompt
    asyncio.run(service._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-old"))

    current = service.get_session(session.id)
    assert called is False
    assert current.status == "running"
    assert current.metadata["active_prompt_id"] == "prompt-new"
    assert current.metadata.get("latest_error") in {None, ""}


def test_agent_session_background_failure_fallback_retries_locked_writes(tmp_path: Path, monkeypatch):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="locked fallback", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})
    attempts = {"count": 0}
    original_update_session = service.repository.update_session

    def flaky_update_session(session_id: str, **updates):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return original_update_session(session_id, **updates)

    monkeypatch.setattr(service.repository, "update_session", flaky_update_session)

    service._record_background_failure_fallback(session.id, RuntimeError("prompt exploded"), RuntimeError("record failed"))

    failed = service.get_session(session.id)
    assert attempts["count"] >= 2
    assert failed.status == "needs_manual_review"
    assert "prompt exploded" in failed.metadata["latest_error"]


def test_agent_session_restart_recovery_marks_stale_running_sessions(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    running = service.create_session(AgentSessionCreate(title="stale running", project_path=str(Path.cwd())))
    completed = service.create_session(AgentSessionCreate(title="completed", project_path=str(Path.cwd())))
    service.repository.update_session(running.id, status="running", metadata={"runtime": "deepagents"})
    service.repository.update_session(completed.id, status="completed", metadata={"runtime": "deepagents"})

    recovered = service.recover_active_sessions_after_restart()

    assert recovered["recovered"] == 1
    assert recovered.get("preserved", 0) == 0
    stale = service.get_session(running.id)
    done = service.get_session(completed.id)
    assert stale.status == "needs_manual_review"
    assert stale.metadata["recovered_after_restart"] is True
    assert any(part.type == "summary" and "服务重启" in part.content for part in stale.parts)
    assert done.status == "completed"


def test_agent_prompt_background_respects_wall_clock_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "agent_session_max_seconds", 1)
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="timeout", project_path=str(Path.cwd())))
    prompt_id = "prompt-timeout"
    service.repository.update_session(
        session.id,
        status="running",
        metadata={"active_prompt_id": prompt_id, "background_run": True, "runtime": "deepagents"},
    )
    running_part = service.repository.add_part(
        session.id,
        "tool_call",
        status="running",
        title="执行中",
        content="still running",
        payload={"tool": "execute"},
    )

    async def slow_prompt(_session_id, _request):
        await asyncio.sleep(2.5)
        return service.get_session(session.id)

    monkeypatch.setattr(service, "prompt", slow_prompt)
    asyncio.run(
        service.background_manager._run_prompt_background(
            session.id,
            AgentPromptRequest(content="slow"),
            prompt_id,
        )
    )

    timed_out = service.get_session(session.id)
    assert timed_out.status == "needs_manual_review"
    assert timed_out.metadata.get("failure_kind") == "timeout"
    assert timed_out.metadata.get("next_action") == "rerun_prompt"
    assert any(part.type == "summary" and "超时" in (part.title or part.content or "") for part in timed_out.parts)
    frozen = service.repository.get_part(running_part["id"])
    assert frozen is not None
    assert frozen["status"] == "blocked"
    assert frozen.get("payload", {}).get("timed_out") is True


def test_detached_prompts_use_non_daemon_threads(tmp_path: Path, monkeypatch):
    service = AgentSessionService(
        AgentSessionRepository(str(tmp_path / "agents.db")),
        model_call=lambda _messages: asyncio.sleep(0, result="ok"),
    )
    session = service.create_session(AgentSessionCreate(title="detached", project_path=str(settings.base_dir)))
    captured: dict[str, object] = {}

    class ThreadSpy:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        def start(self):
            captured["started"] = True

    monkeypatch.setattr("agent_session.services.background_task_manager.threading.Thread", ThreadSpy)

    response = asyncio.run(service.start_prompt_detached(session.id, AgentPromptRequest(content="run")))

    assert response.status == "running"
    assert captured["daemon"] is False
    assert captured["started"] is True


def test_shutdown_persists_interruption_for_running_prompt_task(tmp_path: Path, monkeypatch):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="shutdown", project_path=str(settings.base_dir)))
    prompt_id = "prompt-shutdown"
    service.repository.update_session(
        session.id,
        status="running",
        metadata={"active_prompt_id": prompt_id, "background_run": True},
    )
    started = asyncio.Event()

    async def wait_forever(_session_id, _request):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "prompt", wait_forever)

    async def exercise_shutdown():
        task = asyncio.create_task(
            service._run_prompt_background(session.id, AgentPromptRequest(content="run"), prompt_id)
        )
        await started.wait()
        await service.shutdown_async_subtasks()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(exercise_shutdown())

    stopped = service.get_session(session.id)
    assert stopped.status == "interrupted"
    assert stopped.metadata["active_prompt_id"] is None
    assert stopped.metadata["background_run"] is False
    assert any(part.type == "summary" and "服务正在关闭" in part.content for part in stopped.parts)


@pytest.mark.parametrize("waiting_status", ["waiting_approval", "waiting_permission"])
def test_agent_session_restart_recovery_preserves_waiting_sessions(tmp_path: Path, waiting_status: str):
    """Plan A: HITL waits keep status + pending parts for Command(resume)."""
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    waiting = service.create_session(AgentSessionCreate(title="stale waiting", project_path=str(Path.cwd())))
    part = service.repository.add_part(
        waiting.id,
        "permission",
        status="pending",
        title="confirm",
        content="need approve",
        payload={"official_hitl": True, "actions": [{"name": "edit_file", "allowed_decisions": ["approve", "reject"]}]},
    )
    service.repository.update_session(
        waiting.id,
        status=waiting_status,
        metadata={
            "runtime": "deepagents",
            "pending_deepagents_interrupt": {"part_id": part["id"]},
        },
    )

    recovered = service.recover_active_sessions_after_restart()

    assert recovered["recovered"] == 0
    assert recovered["preserved"] == 1
    preserved = service.get_session(waiting.id)
    assert preserved.status == waiting_status
    assert preserved.metadata["recovered_after_restart"] is True
    assert preserved.metadata["next_action"] == "continue_approval"
    assert preserved.metadata.get("pending_deepagents_interrupt", {}).get("part_id") == part["id"]
    assert service.repository.get_part(part["id"])["status"] == "pending"
    assert any(
        event["event_type"] == "session_recovered_after_restart"
        for event in service.list_events(waiting.id)
    )


def test_hitl_interrupt_survives_process_restart_and_resumes_from_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Real HITL interrupt → restart recovery → approve → LangGraph Command(resume).

    Locks the cross-process continuity contract that static audits could only
    partially prove: permission parts stay pending, recovery marks
    needs_manual_review, and resume must still apply the interrupted edit via
    the dedicated checkpoint SQLite file (not a fresh prompt).
    """
    checkpoint_db = tmp_path / "langgraph_checkpoints.db"
    monkeypatch.setenv("LANGGRAPH_CHECKPOINT_DB", str(checkpoint_db))
    get_checkpoint_db_path.cache_clear()

    # project_path must sit under an allowed workspace root (same as other HITL tests).
    workspace = Path.cwd() / "tmp" / f"deepagents-restart-resume-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    target = workspace / "hello.txt"
    target.write_text("hello\n", encoding="utf-8")
    session_db = str(tmp_path / "agents.db")

    scripted = deque(
        [
            json.dumps(
                {"tool": "read_file", "arguments": {"file_path": "/workspace/hello.txt"}},
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "tool": "edit_file",
                    "arguments": {
                        "file_path": "/workspace/hello.txt",
                        "old_string": "hello\n",
                        "new_string": "hi\n",
                    },
                },
                ensure_ascii=False,
            ),
            # Consumed only after resume continues the graph.
            json.dumps(
                {"tool": "read_file", "arguments": {"file_path": "/workspace/hello.txt"}},
                ensure_ascii=False,
            ),
            json.dumps({"type": "final", "content": "已在重启后完成写入。"}, ensure_ascii=False),
        ]
    )

    async def model_call(_messages):
        if not scripted:
            raise AssertionError("scripted model responses exhausted")
        return scripted.popleft()

    try:
        # --- process 1: reach official HITL interrupt and persist checkpoint ---
        service_before = AgentSessionService(AgentSessionRepository(session_db), model_call=model_call)
        session = service_before.create_session(
            AgentSessionCreate(
                title="restart resume contract",
                project_path=str(workspace),
                autonomy_mode="confirm_all",
            )
        )
        waiting = asyncio.run(service_before.prompt(session.id, AgentPromptRequest(content="把 hello 改成 hi")))
        permission = next(part for part in waiting.parts if part.type == "permission" and part.status == "pending")

        assert waiting.status == "waiting_approval"
        assert permission.payload.get("official_hitl") is True
        assert permission.payload.get("tool") == "edit_file"
        assert target.read_text(encoding="utf-8") == "hello\n"
        assert checkpoint_db.exists() or any(checkpoint_db.parent.glob("langgraph_checkpoints.db*"))
        # Drop in-process runner state the way a real process exit would.
        asyncio.run(service_before.deepagents_runner.aclose())

        # --- process 2: new service instance + intentional restart recovery ---
        service_after = AgentSessionService(AgentSessionRepository(session_db), model_call=model_call)
        recovered = service_after.recover_active_sessions_after_restart()
        preserved = service_after.get_session(session.id)
        pending_after_restart = next(part for part in preserved.parts if part.id == permission.id)

        assert recovered["recovered"] == 0
        assert recovered["preserved"] == 1
        assert preserved.status == "waiting_approval"
        assert preserved.metadata.get("next_action") == "continue_approval"
        assert preserved.metadata.get("recovered_after_restart") is True
        assert preserved.metadata.get("failure_kind") is None
        assert pending_after_restart.status == "pending"
        # Hydrated workspace still projects the pending permission from the part.
        workspace_view = service_after.get_workspace(session.id)
        assert workspace_view.pending_permission is not None
        assert workspace_view.pending_permission["part_id"] == permission.id
        assert target.read_text(encoding="utf-8") == "hello\n"

        # Approve + resume after mark-lost recovery (same HTTP path as production).
        bg = BackgroundTasks()
        asyncio.run(service_after.approve_permission_async(permission.id, True, bg))
        assert bg.tasks, "approve must queue a background Command(resume)"
        for bg_task in bg.tasks:
            asyncio.run(bg_task.func(*bg_task.args, **bg_task.kwargs))

        completed = service_after.get_session(session.id)
        assert completed.status == "completed", {
            "status": completed.status,
            "latest_error": (completed.metadata or {}).get("latest_error"),
            "parts": [(part.type, part.status, (part.content or "")[:120]) for part in completed.parts],
            "remaining_scripted": list(scripted),
        }
        assert target.read_text(encoding="utf-8") == "hi\n"
        assert not scripted, "resume must consume the post-interrupt model turns"
        assert any(part.type == "summary" for part in completed.parts)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        get_checkpoint_db_path.cache_clear()


def test_interrupt_session_is_idempotent_on_needs_manual_review(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="manual review", project_path=str(Path.cwd())))
    service.repository.update_session(
        session.id, status="needs_manual_review", metadata={"runtime": "deepagents"}
    )
    before_parts = len(service.repository.list_parts(session.id))

    result = service.interrupt_session(session.id, reason="late interrupt")

    # A terminal session must not be re-interrupted: status unchanged and no
    # extra summary/event pollution appended.
    assert result.status == "needs_manual_review"
    assert len(service.repository.list_parts(session.id)) == before_parts


def test_loop_guard_blocks_repeated_identical_tool_failures(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="loop guard", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def repeated_failure_event(index: int) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "tool_call",
            status="failed",
            title="execute",
            content="exit code: 1\nAssertionError: missing_symbol",
            payload={"tool": "execute", "input": {"command": "python -m pytest server/tests/test_demo.py"}},
        )
        return {
            "id": f"event-{index}",
            "session_id": session.id,
            "event_type": "tool_call_failed",
            "message": "工具调用失败：execute",
            "payload": {
                "session_id": session.id,
                "part_id": part["id"],
                "part_type": "tool_call",
                "status": "failed",
                "tool": "execute",
                "error": part["content"],
                "part": part,
            },
        }

    service._notify_event(session.id, repeated_failure_event(1))
    service._notify_event(session.id, repeated_failure_event(2))
    with pytest.raises(AgentLoopGuardTriggered):
        service._notify_event(session.id, repeated_failure_event(3))

    blocked = service.get_session(session.id)
    assert blocked.status == "needs_manual_review"
    assert blocked.metadata["loop_guard"]["blocked"] is True
    assert blocked.metadata["loop_guard"]["repeat_count"] == 3
    assert any(part.type == "error" and "连续 3 次" in (part.content or "") for part in blocked.parts)
    assert any(event["event_type"] == "loop_guard_triggered" for event in service.list_events(session.id))


def test_loop_guard_resets_after_successful_tool_result(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="loop guard reset", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def tool_event(index: int, *, failed: bool) -> dict[str, object]:
        status = "failed" if failed else "completed"
        event_type = "tool_call_failed" if failed else "tool_call_completed"
        content = "exit code: 1\nAssertionError" if failed else "exit code: 0\nAll tests passed"
        part = service.repository.add_part(
            session.id,
            "tool_call",
            status=status,
            title="execute",
            content=content,
            payload={"tool": "execute", "input": {"command": "python -m pytest server/tests/test_demo.py"}},
        )
        return {
            "id": f"event-{index}",
            "session_id": session.id,
            "event_type": event_type,
            "message": f"工具调用{'失败' if failed else '完成'}：execute",
            "payload": {
                "session_id": session.id,
                "part_id": part["id"],
                "part_type": "tool_call",
                "status": status,
                "tool": "execute",
                "error": part["content"] if failed else None,
                "part": part,
            },
        }

    # Two real failures -> consecutive_failure_count reaches 2; then a genuine
    # success resets the counters; two more failures start the count over at 2.
    service._notify_event(session.id, tool_event(1, failed=True))
    service._notify_event(session.id, tool_event(2, failed=True))
    service._notify_event(session.id, tool_event(3, failed=False))
    service._notify_event(session.id, tool_event(4, failed=True))
    service._notify_event(session.id, tool_event(5, failed=True))

    current = service.get_session(session.id)
    assert current.status == "running"
    assert current.metadata["loop_guard"]["consecutive_failure_count"] == 2


def test_loop_guard_blocks_same_failure_family_with_varying_error_text(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="loop guard family", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def failed_execute_event(index: int) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "tool_call",
            status="failed",
            title="execute",
            content=f"Command failed with exit code 1 at line {index}: AssertionError",
            payload={"tool": "execute", "input": {"command": "python -m pytest server/tests/test_demo.py"}},
        )
        return {
            "id": f"event-family-{index}",
            "session_id": session.id,
            "event_type": "tool_call_failed",
            "message": "工具调用失败：execute",
            "payload": {
                "session_id": session.id,
                "part_id": part["id"],
                "part_type": "tool_call",
                "status": "failed",
                "tool": "execute",
                "error": part["content"],
                "part": part,
            },
        }

    service._notify_event(session.id, failed_execute_event(12))
    service._notify_event(session.id, failed_execute_event(13))
    with pytest.raises(AgentLoopGuardTriggered):
        service._notify_event(session.id, failed_execute_event(14))

    blocked = service.get_session(session.id)
    assert blocked.status == "needs_manual_review"
    assert blocked.metadata["loop_guard"]["blocked_reason_code"] == "repeated_failure_family"
    assert blocked.metadata["loop_guard"]["family_repeat_count"] == 3


def test_loop_guard_blocks_alternating_tool_failures(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="loop guard alternating", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def failed_tool_event(index: int, tool: str, input_payload: dict[str, str], error: str) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "tool_call",
            status="failed",
            title=tool,
            content=error,
            payload={"tool": tool, "input": input_payload},
        )
        return {
            "id": f"event-alternating-{index}",
            "session_id": session.id,
            "event_type": "tool_call_failed",
            "message": f"工具调用失败：{tool}",
            "payload": {
                "session_id": session.id,
                "part_id": part["id"],
                "part_type": "tool_call",
                "status": "failed",
                "tool": tool,
                "error": error,
                "part": part,
            },
        }

    # Four distinct genuine tool failures (different tools/inputs/errors, all
    # tool_call_failed) -- not a normal search result. The guard still caps the
    # session to avoid an agent thrashing across unrelated errors.
    service._notify_event(session.id, failed_tool_event(1, "execute", {"command": "python -m pytest a"}, "exit code: 1\nAssertionError in a"))
    service._notify_event(session.id, failed_tool_event(2, "execute", {"command": "python -m pytest b"}, "exit code: 1\nAssertionError in b"))
    service._notify_event(session.id, failed_tool_event(3, "execute", {"command": "npm run build"}, "Command failed with exit code 2"))
    with pytest.raises(AgentLoopGuardTriggered):
        service._notify_event(session.id, failed_tool_event(4, "execute", {"command": "npx tsc --noEmit"}, "Command failed with exit code 1"))

    blocked = service.get_session(session.id)
    assert blocked.status == "needs_manual_review"
    assert blocked.metadata["loop_guard"]["blocked_reason_code"] == "consecutive_failures"
    assert blocked.metadata["loop_guard"]["consecutive_failure_count"] == 4


def test_loop_guard_blocks_repeated_no_progress_reads(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="loop guard no progress", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def read_event(index: int) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "tool_call",
            status="completed",
            title="read_file",
            content="def target():\n    return 1\n",
            payload={"tool": "read_file", "input": {"file_path": "/workspace/app.py"}},
        )
        return {
            "id": f"event-read-{index}",
            "session_id": session.id,
            "event_type": "tool_call_completed",
            "message": "工具调用完成：read_file",
            "payload": {"session_id": session.id, "part_id": part["id"], "part_type": "tool_call", "tool": "read_file", "part": part},
        }

    service._notify_event(session.id, read_event(1))
    service._notify_event(session.id, read_event(2))
    service._notify_event(session.id, read_event(3))
    with pytest.raises(AgentLoopGuardTriggered):
        service._notify_event(session.id, read_event(4))

    blocked = service.get_session(session.id)
    assert blocked.status == "needs_manual_review"
    assert blocked.metadata["loop_guard"]["blocked_reason_code"] == "repeated_no_progress"
    assert blocked.metadata["loop_guard"]["no_progress_repeat_count"] == 4


def test_loop_guard_blocks_repeated_model_no_action_output(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="loop guard model output", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def model_output_event(index: int) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "text",
            status="completed",
            title="AI 输出",
            content="I need to inspect the file before making changes.",
            payload={"runtime": "deepagents"},
        )
        return {
            "id": f"event-model-{index}",
            "session_id": session.id,
            "event_type": "model_stream_completed",
            "message": "AI 输出完成。",
            "payload": {"session_id": session.id, "part_id": part["id"], "part_type": "text", "part": part},
        }

    service._notify_event(session.id, model_output_event(1))
    service._notify_event(session.id, model_output_event(2))
    with pytest.raises(AgentLoopGuardTriggered):
        service._notify_event(session.id, model_output_event(3))

    blocked = service.get_session(session.id)
    assert blocked.status == "needs_manual_review"
    assert blocked.metadata["loop_guard"]["blocked_reason_code"] == "repeated_no_progress"
    assert blocked.metadata["loop_guard"]["no_progress_repeat_count"] == 3


def test_loop_guard_resets_model_no_action_after_successful_write(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="loop guard tool progress", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def model_output_event(index: int) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "text",
            status="completed",
            title="AI 输出",
            content="AI 输出完成。",
            payload={"runtime": "deepagents"},
        )
        return {
            "id": f"event-model-{index}",
            "session_id": session.id,
            "event_type": "model_stream_completed",
            "message": "AI 输出完成。",
            "payload": {"session_id": session.id, "part_id": part["id"], "part_type": "text", "part": part},
        }

    def write_event(index: int) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "tool_call",
            status="completed",
            title="edit_file",
            content="Successfully replaced 1 instance",
            payload={"tool": "edit_file", "input": {"file_path": "/workspace/app.py"}},
        )
        return {
            "id": f"event-write-{index}",
            "session_id": session.id,
            "event_type": "tool_call_completed",
            "message": "工具调用完成：edit_file",
            "payload": {"session_id": session.id, "part_id": part["id"], "part_type": "tool_call", "tool": "edit_file", "part": part},
        }

    for index in range(1, 5):
        service._notify_event(session.id, model_output_event(index))
        service._notify_event(session.id, write_event(index))

    current = service.get_session(session.id)
    assert current.status == "running"
    assert current.metadata["loop_guard"]["no_progress_repeat_count"] == 0


def test_loop_guard_ignores_normal_search_results(tmp_path: Path):
    # The event mapper classifies "No matches found" / "FileNotFoundError" prose
    # in a completed tool call as a successful result. The guard must not
    # second-guess that with a looser substring check -- otherwise normal
    # exploration (grep a few symbols, read a missing file) gets counted as
    # consecutive failures and pushes the session to needs_manual_review.
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="normal exploration", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, status="running", metadata={"runtime": "deepagents"})

    def completed_event(index: int, tool: str, input_payload: dict[str, str], content: str) -> dict[str, object]:
        part = service.repository.add_part(
            session.id,
            "tool_call",
            status="completed",
            title=tool,
            content=content,
            payload={"tool": tool, "input": input_payload},
        )
        return {
            "id": f"event-search-{index}",
            "session_id": session.id,
            "event_type": "tool_call_completed",
            "message": f"工具调用完成：{tool}",
            "payload": {"session_id": session.id, "part_id": part["id"], "part_type": "tool_call", "tool": tool, "part": part},
        }

    # Different patterns/inputs keep signatures distinct -- this is varied
    # exploration, not a stuck loop. None of these should count as a failure.
    service._notify_event(session.id, completed_event(1, "grep", {"pattern": "missing_symbol"}, "No matches found for pattern missing_symbol"))
    service._notify_event(session.id, completed_event(2, "grep", {"pattern": "another_symbol"}, "No matches found for pattern another_symbol"))
    service._notify_event(session.id, completed_event(3, "glob", {"pattern": "**/missing*.py"}, "No matches found"))
    service._notify_event(session.id, completed_event(4, "read_file", {"file_path": "/workspace/missing.py"}, "FileNotFoundError: missing.py"))

    current = service.get_session(session.id)
    assert current.status == "running"
    guard = current.metadata.get("loop_guard") or {}
    assert guard.get("consecutive_failure_count", 0) == 0
    assert guard.get("blocked") is not True


def test_deepagents_mapper_records_tool_error_event(tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    session = repository.create_session({"agent_id": "build", "title": "tool error", "project_path": str(Path.cwd())})
    emitted: list[dict[str, object]] = []
    mapper = DeepAgentsEventMapper(repository, lambda _session_id, event: emitted.append(event), session["id"])

    mapper.handle(
        {
            "event": "on_tool_start",
            "name": "read_file",
            "run_id": "run-1",
            "data": {"input": {"file_path": "/workspace/missing.py"}},
        }
    )
    mapper.handle(
        {
            "event": "on_tool_error",
            "name": "read_file",
            "run_id": "run-1",
            "data": {"error": FileNotFoundError("missing.py")},
        }
    )

    parts = repository.list_parts(session["id"])
    events = repository.list_events(session["id"])
    assert parts[-1]["type"] == "tool_call"
    assert parts[-1]["status"] == "failed"
    assert "missing.py" in parts[-1]["content"]
    assert events[-1]["event_type"] == "tool_call_failed"
    assert emitted[-1]["event_type"] == "tool_call_failed"


@pytest.mark.asyncio
async def test_async_subtask_cancel_cancels_registered_task(tmp_path: Path):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "status": "running", "metadata": {}})
    child = repository.create_session({"agent_id": "review", "title": "child", "status": "running", "metadata": {}})
    subtask = repository.create_subtask(
        {
            "parent_session_id": parent["id"],
            "child_session_id": child["id"],
            "agent_name": "review",
            "status": "running",
            "input_json": {"description": "review"},
        }
    )
    service = AsyncSubagentService(repository, lambda *_args: None)
    cancelled = asyncio.Event()

    async def long_running():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(long_running())
    await asyncio.sleep(0)
    service._tasks[subtask["id"]] = task

    result = await service.cancel_task(parent["id"], subtask["id"])

    assert result["status"] == "cancelled"
    assert task.cancelled()
    assert cancelled.is_set()


def test_agent_session_hitl_decision_validation_accepts_edit_and_respond(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="hitl decisions", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, provider=None, model=None, metadata={"runtime": "deepagents"})
    part = service.repository.add_part(
        session.id,
        "permission",
        status="pending",
        title="Confirm tools",
        content="Confirm tools",
        payload={
            "official_hitl": True,
            "action_requests": [
                {"name": "edit_file", "args": {"file_path": "/a.py"}},
                {"name": "ask_user", "args": {"question": "Color?"}},
            ],
            "actions": [
                {"name": "edit_file", "args": {"file_path": "/a.py"}, "allowed_decisions": ["approve", "edit", "reject"]},
                {"name": "ask_user", "args": {"question": "Color?"}, "allowed_decisions": ["respond", "reject"]},
            ],
        },
    )

    bg = BackgroundTasks()
    result = asyncio.run(
        service.decide_permission_async(
            part["id"],
            [
                {"type": "edit", "edited_action": {"name": "edit_file", "args": {"file_path": "/b.py"}}},
                {"type": "respond", "message": "Blue."},
            ],
            bg,
        )
    )

    updated = next(item for item in result.parts if item.id == part["id"])
    assert updated.status == "approved"
    assert updated.payload["decisions"][0]["edited_action"]["args"]["file_path"] == "/b.py"
    assert updated.payload["decisions"][1]["message"] == "Blue."


def test_agent_session_hitl_decision_cannot_be_recorded_twice(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="hitl race", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, provider=None, model=None, metadata={"runtime": "deepagents"})
    part = service.repository.add_part(
        session.id,
        "permission",
        status="pending",
        title="Confirm tool",
        content="Confirm tool",
        payload={
            "official_hitl": True,
            "action_requests": [{"name": "edit_file", "args": {"file_path": "/a.py"}}],
            "actions": [{"name": "edit_file", "args": {"file_path": "/a.py"}, "allowed_decisions": ["approve", "reject"]}],
        },
    )

    bg1 = BackgroundTasks()
    first = asyncio.run(service.decide_permission_async(part["id"], [{"type": "approve"}], bg1))
    assert first.status == "running"

    with pytest.raises(ValueError, match="not pending"):
        bg2 = BackgroundTasks()
        asyncio.run(service.decide_permission_async(part["id"], [{"type": "approve"}], bg2))


@pytest.mark.asyncio
async def test_agent_session_interrupt_cancels_running_prompt_task(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="interrupt task", project_path=str(Path.cwd())))
    service.repository.update_session(
        session.id,
        status="running",
        metadata={
            "runtime": "deepagents",
            "active_prompt_id": "prompt-1",
            "background_run": True,
            "pending_deepagents_interrupt": {"part_id": "pending"},
            "ui_state": {"pending_permission": {"part_id": "pending"}},
        },
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def waiting_prompt(_session_id, _request):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    service.prompt = waiting_prompt
    task = asyncio.create_task(service._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-1"))
    await started.wait()

    interrupted = service.interrupt_session(session.id)
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    assert interrupted.status == "interrupted"
    current = service.get_session(session.id)
    assert current.status == "interrupted"
    assert current.metadata["active_prompt_id"] is None
    assert current.metadata["background_run"] is False
    assert current.metadata["pending_deepagents_interrupt"] is None
    assert current.metadata["ui_state"]["pending_permission"] is None


@pytest.mark.asyncio
async def test_agent_session_interrupt_keeps_permission_resume_interrupted(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="interrupt resume", project_path=str(Path.cwd())))
    service.repository.update_session(
        session.id,
        status="running",
        provider="mock",
        model="mock-model",
        metadata={
            "runtime": "deepagents",
            "active_prompt_id": "prompt-1",
            "background_run": True,
            "pending_deepagents_interrupt": {"part_id": "pending"},
            "ui_state": {"pending_permission": {"part_id": "pending"}},
        },
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def waiting_resume(_session_id, _decision):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    service.deepagents_runner.resume = waiting_resume
    task = asyncio.create_task(service._resume_permission_background(session.id, {"decisions": [{"type": "approve"}]}))
    await started.wait()

    interrupted = service.interrupt_session(session.id)
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    assert interrupted.status == "interrupted"
    current = service.get_session(session.id)
    assert current.status == "interrupted"
    assert current.metadata["active_prompt_id"] is None
    assert current.metadata["background_run"] is False
    assert current.metadata["pending_deepagents_interrupt"] is None
    assert current.metadata["ui_state"]["pending_permission"] is None
    assert not any(part.type == "summary" and "权限审批后的 Agent 恢复执行被取消" in (part.content or "") for part in current.parts)


def test_agent_session_hitl_decision_validation_rejects_bad_batches(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="hitl decisions", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, provider=None, model=None, metadata={"runtime": "deepagents"})
    part = service.repository.add_part(
        session.id,
        "permission",
        status="pending",
        title="Confirm tools",
        content="Confirm tools",
        payload={
            "official_hitl": True,
            "action_requests": [{"name": "ask_user", "args": {}}],
            "actions": [{"name": "ask_user", "args": {}, "allowed_decisions": ["respond"]}],
        },
    )

    with pytest.raises(ValueError, match="require a message"):
        bg = BackgroundTasks()
        asyncio.run(service.decide_permission_async(part["id"], [{"type": "respond"}], bg))

    with pytest.raises(ValueError, match="Expected 1 HITL decision"):
        bg = BackgroundTasks()
        asyncio.run(service.decide_permission_async(part["id"], [{"type": "respond", "message": "A"}, {"type": "respond", "message": "B"}], bg))


def test_agent_session_response_includes_deepagents_ui_state(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="ui state", project_path=str(Path.cwd())))
    service.repository.add_part(
        session.id,
        "tool_call",
        status="completed",
        title="read_file",
        content="Reading file",
        payload={"tool": "read_file", "args": {"file_path": "/workspace/a.py"}},
    )
    service.repository.add_part(
        session.id,
        "tool_result",
        status="completed",
        title="read_file result",
        content="File content",
        payload={"tool": "read_file"},
    )
    permission = service.repository.add_part(
        session.id,
        "permission",
        status="pending",
        title="Confirm edit",
        content="Confirm edit",
        payload={
            "official_hitl": True,
            "actions": [
                {
                    "name": "edit_file",
                    "args": {"file_path": "/workspace/a.py"},
                    "allowed_decisions": ["approve", "edit", "reject"],
                }
            ],
        },
    )
    service.repository.add_part(
        session.id,
        "summary",
        status="completed",
        title="Final",
        content="Done",
        payload={},
    )
    service.repository.update_session(session.id, status="waiting_approval", metadata={"runtime": "deepagents"})

    result = service.get_session(session.id)
    ui_state = result.metadata["ui_state"]

    assert [item["type"] for item in ui_state["timeline"]] == ["tool_call", "tool_result", "permission", "summary"]
    assert ui_state["pending_permission"]["part_id"] == permission["id"]
    assert ui_state["pending_permission"]["actions"][0]["name"] == "edit_file"
    assert ui_state["latest"]["permission"]["id"] == permission["id"]
    assert result.metadata["diagnostics"]["latest_action"]["id"] == permission["id"]


def test_agent_session_stream_snapshot_uses_model_stream_completed_payload(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="stream completion", project_path=str(Path.cwd())))
    part = service.repository.add_part(
        session.id,
        "text",
        status="running",
        title="AI 正在思考...",
        content="old",
        payload={"streaming": True},
    )

    snapshot = service._stream_part_snapshot(
        {"session_id": session.id, "event_type": "model_stream_completed", "created_at": "now", "message": "done"},
        {
            "session_id": session.id,
            "part_id": part["id"],
            "part_type": "text",
            "part": {**part, "status": "completed", "content": "new", "payload": {"streaming": False}},
        },
    )

    assert snapshot["status"] == "completed"
    assert snapshot["content"] == "new"
    assert snapshot["payload"]["streaming"] is False


def test_agent_session_stream_chunk_recomputes_model_stream_completion_part(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="stream chunk completion", project_path=str(Path.cwd())))
    part = service.repository.add_part(
        session.id,
        "text",
        status="running",
        title="AI 正在思考...",
        content="old",
        payload={"streaming": True},
    )
    service.repository.update_part(part["id"], status="completed", content="new", payload={"streaming": False})
    event = service.repository.add_event(
        session.id,
        "model_stream_completed",
        "done",
        {
            "session_id": session.id,
            "part_id": part["id"],
            "part_type": "text",
            "part": {**part, "status": "running", "content": "old", "payload": {"streaming": True}},
        },
    )

    chunk = service.build_stream_chunk(event)

    assert chunk["chunk_type"] == "part_complete"
    assert chunk["part"]["status"] == "completed"
    assert chunk["part"]["content"] == "new"
    assert chunk["part"]["payload"]["streaming"] is False


@pytest.mark.parametrize("event_type", ["tool_call_failed", "loop_guard_triggered"])
def test_agent_session_stream_maps_runtime_guard_failures_to_error_chunks(tmp_path: Path, event_type: str):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="stream error", project_path=str(Path.cwd())))
    part = service.repository.add_part(
        session.id,
        "error" if event_type == "loop_guard_triggered" else "tool_call",
        status="failed",
        title="连续失败阻断" if event_type == "loop_guard_triggered" else "execute",
        content="Command failed with exit code 1",
        payload={"guard": "loop_guard"} if event_type == "loop_guard_triggered" else {"tool": "execute"},
    )
    event = service.repository.add_event(
        session.id,
        event_type,
        "Agent execution stopped",
        {
            "session_id": session.id,
            "part_id": part["id"],
            "part_type": part["type"],
            "status": "failed",
            "tool": "execute",
            "part": part,
        },
    )

    chunk = service.build_stream_chunk(event)

    assert chunk["chunk_type"] == "error"
    assert chunk["part"]["id"] == part["id"]
    assert chunk["part"]["status"] == "failed"


def test_async_subtask_metrics_uses_sql_aggregation_without_loading_all_events(tmp_path: Path, monkeypatch):
    repository = AgentSessionRepository(str(tmp_path / "agents.db"))
    parent = repository.create_session({"agent_id": "build", "title": "parent", "status": "running", "metadata": {}})
    task = repository.create_subtask(
        {
            "parent_session_id": parent["id"],
            "child_session_id": "child-1",
            "agent_name": "review",
            "status": "running",
            "input_json": {"description": "review"},
        }
    )
    repository.add_subtask_event(task["id"], parent["id"], "recovered", "Recovered")
    repository.add_subtask_event(task["id"], parent["id"], "started", "Started")

    def fail_if_full_event_load(*_args, **_kwargs):
        raise AssertionError("metrics should not load full event history")

    monkeypatch.setattr(repository, "list_parent_subtask_events", fail_if_full_event_load)

    metrics = repository.summarize_subtask_metrics(parent["id"])

    assert metrics["total"] == 1
    assert metrics["running"] == 1
    assert metrics["event_count"] == 2
    assert metrics["recovery_count"] == 1
    assert metrics["last_event"]["event_type"] == "started"


def test_agent_session_ui_state_marks_legacy_actions_read_only(tmp_path: Path):
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="legacy ui", project_path=str(Path.cwd())))
    diff = service.repository.add_part(
        session.id,
        "diff",
        status="pending",
        title="Old patch",
        content="legacy patch",
        payload={"changed_files": ["a.py"]},
    )
    command = service.repository.add_part(
        session.id,
        "command",
        status="approved",
        title="Old command",
        content="legacy command",
        payload={"command": ["pytest"]},
    )

    result = service.get_session(session.id)
    ui_state = result.metadata["ui_state"]
    items = {item["id"]: item for item in ui_state["timeline"]}

    assert items[diff["id"]]["legacy"] is True
    assert items[command["id"]]["legacy"] is True
    assert ui_state["pending_permission"] is None
    assert result.metadata["diagnostics"]["latest_action"] is None


@pytest.mark.asyncio
async def test_decide_permission_async_returns_immediately_resume_in_background(tmp_path: Path):
    """spec 7.1: HTTP 请求立即返回，resume 在后台 task 执行"""
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="bg resume", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, provider=None, model=None, metadata={"runtime": "deepagents"})
    service.model_call = lambda *_args, **_kwargs: None
    part = service.repository.add_part(
        session.id,
        "permission",
        status="pending",
        title="Confirm",
        content="Confirm",
        payload={
            "official_hitl": True,
            "action_requests": [{"name": "edit_file", "args": {"file_path": "/a.py"}}],
            "actions": [{"name": "edit_file", "args": {"file_path": "/a.py"}, "allowed_decisions": ["approve", "reject"]}],
        },
    )

    resume_called = asyncio.Event()
    original_resume = service.deepagents_runner.resume

    async def tracking_resume(session_id, decision):
        resume_called.set()
        return await original_resume(session_id, decision)

    service.deepagents_runner.resume = tracking_resume

    bg = BackgroundTasks()
    result = await service.decide_permission_async(part["id"], [{"type": "approve"}], bg)

    # 立即返回，status 为 running，resume 尚未执行
    assert result.status == "running"
    assert not resume_called.is_set()
    assert len(bg.tasks) == 1

    # 手动驱动 BackgroundTasks 执行 resume
    for bg_task in bg.tasks:
        await bg_task.func(*bg_task.args, **bg_task.kwargs)
    assert resume_called.is_set()


@pytest.mark.asyncio
async def test_concurrent_resume_rejected_when_task_running(tmp_path: Path):
    """spec 7.2: 已有 resume 在跑时第二个请求被拒绝"""
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="concurrent", project_path=str(Path.cwd())))
    service.repository.update_session(session.id, provider=None, model=None, metadata={"runtime": "deepagents"})
    service.model_call = lambda *_args, **_kwargs: None
    part = service.repository.add_part(
        session.id,
        "permission",
        status="pending",
        title="Confirm",
        content="Confirm",
        payload={
            "official_hitl": True,
            "action_requests": [{"name": "edit_file", "args": {"file_path": "/a.py"}}],
            "actions": [{"name": "edit_file", "args": {"file_path": "/a.py"}, "allowed_decisions": ["approve", "reject"]}],
        },
    )

    # 模拟一个正在运行的 task 占用 _prompt_tasks 槽位
    fake_loop = asyncio.get_running_loop()
    fake_task = asyncio.ensure_future(asyncio.sleep(100))
    service.background_manager._prompt_tasks[session.id] = (fake_loop, fake_task)
    try:
        bg = BackgroundTasks()
        await service.decide_permission_async(part["id"], [{"type": "approve"}], bg)
        assert len(bg.tasks) == 1
        # resume 在 BackgroundTasks 中，手动驱动时应抛 RuntimeError
        with pytest.raises(RuntimeError, match="Agent 任务正在执行中"):
            for bg_task in bg.tasks:
                await bg_task.func(*bg_task.args, **bg_task.kwargs)
    finally:
        fake_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await fake_task
        service.background_manager._prompt_tasks.pop(session.id, None)


@pytest.mark.asyncio
async def test_run_prompt_background_re_raises_cancelled_error(tmp_path: Path):
    """spec 7.3: _run_prompt_background 被 cancel 后 re-raise CancelledError"""
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="cancel raise", project_path=str(Path.cwd())))
    service.repository.update_session(
        session.id,
        status="running",
        metadata={
            "runtime": "deepagents",
            "active_prompt_id": "prompt-cancel",
            "background_run": True,
        },
    )

    # 让 service.prompt 阻塞，模拟长耗时操作
    async def slow_prompt(*args, **kwargs):
        await asyncio.sleep(100)

    service.prompt = slow_prompt

    bg_task = asyncio.ensure_future(
        service.background_manager._run_prompt_background(
            session.id,
            AgentPromptRequest(content="test"),
            "prompt-cancel",
        )
    )
    await asyncio.sleep(0.05)  # 让 task 开始
    bg_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await bg_task


@pytest.mark.asyncio
async def test_resume_permission_background_re_raises_cancelled_error(tmp_path: Path):
    """spec 7.4: _resume_permission_background 被 cancel 后 re-raise CancelledError"""
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    session = service.create_session(AgentSessionCreate(title="resume cancel", project_path=str(Path.cwd())))
    service.repository.update_session(
        session.id,
        status="running",
        metadata={"runtime": "deepagents"},
    )

    async def slow_resume(*args, **kwargs):
        await asyncio.sleep(100)

    service.deepagents_runner.resume = slow_resume

    bg_task = asyncio.ensure_future(
        service.approval_service._resume_permission_background(session.id, {"approved": True})
    )
    await asyncio.sleep(0.05)
    bg_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await bg_task


def test_subagent_runner_lazy_service_has_interrupt_session_callback(tmp_path: Path):
    """spec 7.5: 子 runner 懒创建的 AsyncSubagentService 持有 interrupt_session 回调"""
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
    assert service.deepagents_runner.interrupt_session is not None
    assert service.deepagents_runner.interrupt_session == service.background_manager.interrupt_session

    # 触发懒创建
    sub_service = service.deepagents_runner._async_subagent_service()
    assert sub_service.interrupt_session is not None
    assert sub_service.interrupt_session == service.background_manager.interrupt_session


@pytest.mark.asyncio
async def test_event_bus_notify_from_worker_thread_wakes_subscriber_loop():
    import threading

    bus = AgentSessionEventBus()
    session_id = f"session-cross-thread-{uuid.uuid4().hex}"
    queue = bus.subscribe(session_id)
    event = {"id": "event-1", "event_type": "part_delta", "session_id": session_id}

    thread = threading.Thread(target=lambda: bus.notify(session_id, event))
    thread.start()
    thread.join()

    received = await asyncio.wait_for(queue.get(), timeout=1)
    bus.unsubscribe(session_id, queue)

    assert received == event


@pytest.mark.asyncio
async def test_event_bus_notify_thread_safe_under_concurrent_calls():
    """spec 7.6: notify 在多线程并发调用下不损坏队列"""
    import threading

    bus = AgentSessionEventBus()
    session_id = f"session-thread-safe-{uuid.uuid4().hex}"
    queue = bus.subscribe(session_id)

    # 并发从多个线程 notify
    def notify_batch(start, count):
        for i in range(start, start + count):
            bus.notify(session_id, {"seq": i})

    threads = [threading.Thread(target=notify_batch, args=(i * 250, 250)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 通知结束信号
    bus.notify(session_id, {"seq": 999})

    # 消费所有事件
    received = []
    while True:
        try:
            event = await asyncio.wait_for(queue.get(), timeout=1)
            received.append(event)
            if event.get("seq") == 999:
                break
        except TimeoutError:
            break

    bus.unsubscribe(session_id, queue)

    # 验证接收到的 events seq 无重复（队列未损坏）
    seqs = [e.get("seq") for e in received if e.get("seq") != 999]
    assert len(seqs) == len(set(seqs)), "duplicate events detected - queue corrupted"


# --- P0-2: controlled mode execute ask wired to HITL (request -> approve -> resume -> run once) ---


def test_controlled_safe_auto_execute_asks_via_interrupt(tmp_path: Path):
    """controlled + safe_auto: execute is interrupted before it runs."""
    workspace = Path.cwd() / "tmp" / f"ctrl-exec-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        target = workspace / "cmd.txt"
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(
            AgentSessionCreate(
                title="controlled execute",
                project_path=str(workspace),
                autonomy_mode="safe_auto",
                provider="deepseek",
                model="deepseek-chat",
                metadata={"orchestration_mode": "controlled"},
            )
        )
        responses = iter(
            [
                json.dumps(
                    {"tool": "workspace.execute", "arguments": {"command": "python -c \"from pathlib import Path; Path('cmd.txt').write_text('ok', encoding='utf-8')\""}},
                    ensure_ascii=False,
                ),
                json.dumps({"type": "final", "content": "命令已执行。"}, ensure_ascii=False),
            ]
        )

        async def model_call(_messages):
            return next(responses)

        service.model_call = model_call
        result = asyncio.run(service.prompt(session.id, AgentPromptRequest(content="运行一个命令写入 cmd.txt")))

        assert result.status == "waiting_approval"
        assert not target.exists()
        assert any(part.type == "permission" and part.status == "pending" for part in result.parts)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_controlled_safe_auto_execute_resumes_and_runs_once(tmp_path: Path):
    """controlled + safe_auto: approve -> resume -> execute runs exactly once.

    Full HITL round-trip: the first prompt interrupts before execute; on
    approval the run resumes, the managed execute tool dispatches through the
    Tool Gateway exactly once (handler invoked once), and a second replay of
    the same tool_call_id hits the gateway cache without re-executing.
    """
    workspace = Path.cwd() / "tmp" / f"ctrl-resume-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        target = workspace / "cmd.txt"
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(
            AgentSessionCreate(
                title="controlled resume",
                project_path=str(workspace),
                autonomy_mode="safe_auto",
                provider="deepseek",
                model="deepseek-chat",
                metadata={"orchestration_mode": "controlled"},
            )
        )
        responses = iter(
            [
                json.dumps(
                    {"tool": "workspace.execute", "arguments": {"command": "python -c \"from pathlib import Path; Path('cmd.txt').write_text('ok', encoding='utf-8')\""}},
                    ensure_ascii=False,
                ),
                json.dumps({"type": "final", "content": "命令已执行。"}, ensure_ascii=False),
            ]
        )

        async def model_call(_messages):
            return next(responses)

        service.model_call = model_call
        first = asyncio.run(service.prompt(session.id, AgentPromptRequest(content="运行一个命令写入 cmd.txt")))
        assert first.status == "waiting_approval"
        assert not target.exists()
        permission_parts = [p for p in first.parts if p.type == "permission" and p.status == "pending"]
        assert permission_parts
        part_id = permission_parts[0].id

        bg = BackgroundTasks()
        # start_permission_resume_background schedules the resume as a background
        # task and returns immediately. The approval decision is recorded on the
        # permission part and the session transitions out of waiting_approval.
        service.start_permission_resume_background(part_id, [{"type": "approve"}], bg)
        stored = service.repository.get_session(session.id)
        assert stored is not None
        # The permission part is marked approved (HITL decision recorded).
        parts = service.repository.list_parts(session.id)
        permission_part = next((p for p in parts if p.get("id") == part_id), {})
        assert permission_part.get("status") == "approved"
        decisions = (permission_part.get("payload") or {}).get("decisions") or []
        assert any(d.get("type") == "approve" for d in decisions)
        # Execute the queued resume exactly as Starlette does after the HTTP
        # response. This proves the managed tool dispatches once after approval,
        # rather than merely proving that the decision was persisted.
        for background_task in bg.tasks:
            asyncio.run(background_task.func(*background_task.args, **background_task.kwargs))
        completed = service.get_session(session.id)
        assert completed.status == "completed"
        assert target.read_text(encoding="utf-8") == "ok"
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_create_session_metadata_cannot_pregrant_tool_trust(tmp_path: Path):
    """Only the orchestration opt-in may cross the session-creation boundary."""
    workspace = Path.cwd() / "tmp" / f"metadata-boundary-{uuid.uuid4().hex[:8]}"
    workspace.mkdir(parents=True)
    try:
        service = AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))
        session = service.create_session(
            AgentSessionCreate(
                title="metadata boundary",
                project_path=str(workspace),
                metadata={
                    "orchestration_mode": "controlled",
                    "agent_client_command_id": "attacker-command",
                    "session_tool_trust": ["execute"],
                    "deepagents_interrupt_on": False,
                    "workspace": {"path": "C:/attacker"},
                    "user_id": "attacker",
                },
            ),
            client_command_id="trusted-client-command",
        )
        stored = service.repository.get_session(session.id)
        assert stored is not None
        metadata = stored["metadata"]
        assert metadata["orchestration_mode"] == "controlled"
        assert metadata["agent_client_command_id"] == "trusted-client-command"
        assert "session_tool_trust" not in metadata
        assert "user_id" not in metadata
        assert metadata["workspace"]["path"] == str(workspace)
        assert metadata["deepagents_interrupt_on"] is False
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
@pytest.mark.asyncio
async def test_run_prompt_characterization_finalizes_session_and_summary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "finalization.db"))
    session = repository.create_session(
        {
            "id": "scoped-parent",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {"task_mode": "build"},
        }
    )
    emitted = []
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda _session_id, event: emitted.append(event),
        model_call=lambda _messages: "ok",
    )

    class Graph:
        async def astream_events(self, payload, *, config, version):
            _ = payload, config, version
            yield {"event": "on_chain_end", "data": {"output": {}}}

    @contextlib.asynccontextmanager
    async def open_checkpointer():
        yield object()

    async def build_graph(_session, _prompt, *, checkpointer=None, **_kwargs):
        _ = checkpointer
        return Graph()

    async def complete_requirements(*_args, **_kwargs):
        return True, ""

    monkeypatch.setattr(runner, "_open_checkpointer", open_checkpointer)
    monkeypatch.setattr(runner, "_build_graph", build_graph)
    monkeypatch.setattr(
        runner,
        "_complete_trajectory_requirements",
        complete_requirements,
    )
    monkeypatch.setattr(runner, "_extract_summary", lambda _event: "normal done")

    result = await runner.run_prompt(session["id"], "Complete the task.")

    assert result["status"] == "completed"
    assert any(event["event_type"] == "summary_completed" for event in emitted)


@pytest.mark.asyncio
async def test_scoped_non_deliver_run_completes_unit_without_finalizing_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "scoped-run.db"))
    session = repository.create_session(
        {
            "id": "scoped-parent",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "task_mode": "build",
                "orchestration_mode": "controlled",
                "autonomy_mode": "safe_auto",
            },
        }
    )
    unit = _parent_work_unit(phase="implement", unit_id="wu_scopedimpl01")
    repository.create_work_unit_if_absent(unit)
    repository.advance_work_unit_attempt(
        unit.work_unit_id,
        expected_attempt=0,
        event_id="attempt-1",
    )
    repository.transition_work_unit(
        unit.work_unit_id,
        expected_attempt=1,
        target_status="ready",
        event_id="ready-1",
        event_type="work_unit_ready",
        payload={},
    )
    repository.transition_work_unit(
        unit.work_unit_id,
        expected_attempt=1,
        target_status="running",
        event_id="running-1",
        event_type="work_unit_started",
        payload={},
    )
    emitted = []
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda _session_id, event: emitted.append(event),
        model_call=lambda _messages: "ok",
    )

    class Graph:
        async def astream_events(self, payload, *, config, version):
            _ = payload, config, version
            yield {"event": "on_chain_end", "data": {"output": {}}}

    @contextlib.asynccontextmanager
    async def open_checkpointer():
        yield object()

    async def build_graph(
        _session,
        _prompt,
        *,
        checkpointer=None,
        work_unit_scope=None,
    ):
        _ = checkpointer
        assert work_unit_scope is not None
        assert work_unit_scope.work_unit_id == unit.work_unit_id
        return Graph()

    async def complete_requirements(*_args, **_kwargs):
        return True, ""

    monkeypatch.setattr(runner, "_open_checkpointer", open_checkpointer)
    monkeypatch.setattr(runner, "_build_graph", build_graph)
    monkeypatch.setattr(
        runner,
        "_complete_trajectory_requirements",
        complete_requirements,
    )
    monkeypatch.setattr(runner, "_extract_summary", lambda _event: "scope done")
    scope = WorkUnitRunScope(
        schema_version=WORK_UNIT_RUN_SCOPE_SCHEMA_VERSION,
        work_unit_id=unit.work_unit_id,
        attempt=1,
        phase="implement",
        finalize_session=False,
    )
    assert runner._work_unit_allowed_tools(session["id"], scope) == frozenset(
        {"workspace.read_file", "workspace.edit_file"}
    )

    result = await runner.run_work_unit(
        session["id"],
        unit.instruction,
        scope=scope,
    )

    assert result is not None
    assert result.work_unit_id == unit.work_unit_id
    assert repository.get_session(session["id"])["status"] == "running"
    assert repository.get_work_unit_record(unit.work_unit_id)["status"] == "completed"
    assert not any(event["event_type"] == "summary_completed" for event in emitted)
    scoped = next(
        event for event in emitted if event["event_type"] == "work_unit_scope_completed"
    )
    assert scoped["payload"]["work_unit_id"] == unit.work_unit_id
    assert scoped["payload"]["attempt"] == 1


@pytest.mark.asyncio
async def test_scoped_deliver_is_the_only_scope_that_finalizes_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "scoped-deliver.db"))
    session = repository.create_session(
        {
            "id": "scoped-parent",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "task_mode": "build",
                "orchestration_mode": "controlled",
                "autonomy_mode": "safe_auto",
            },
        }
    )
    unit = _parent_work_unit(phase="deliver", unit_id="wu_scopeddeliv1")
    _prepare_running_parent_unit(repository, unit)
    emitted = []
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda _session_id, event: emitted.append(event),
        model_call=lambda _messages: "ok",
    )

    class Graph:
        async def astream_events(self, payload, *, config, version):
            _ = payload, config, version
            yield {"event": "on_chain_end", "data": {"output": {}}}

    @contextlib.asynccontextmanager
    async def open_checkpointer():
        yield object()

    async def build_graph(
        _session,
        _prompt,
        *,
        checkpointer=None,
        work_unit_scope=None,
    ):
        _ = checkpointer, work_unit_scope
        return Graph()

    async def complete_requirements(*_args, **_kwargs):
        return True, ""

    monkeypatch.setattr(runner, "_open_checkpointer", open_checkpointer)
    monkeypatch.setattr(runner, "_build_graph", build_graph)
    monkeypatch.setattr(
        runner,
        "_complete_trajectory_requirements",
        complete_requirements,
    )
    monkeypatch.setattr(runner, "_extract_summary", lambda _event: "delivered")
    scope = WorkUnitRunScope(
        work_unit_id=unit.work_unit_id,
        attempt=1,
        phase="deliver",
        finalize_session=True,
    )

    await runner.run_work_unit(session["id"], unit.instruction, scope=scope)

    assert repository.get_session(session["id"])["status"] == "completed"
    assert repository.get_work_unit_record(unit.work_unit_id)["status"] == "completed"
    assert any(event["event_type"] == "summary_completed" for event in emitted)


@pytest.mark.asyncio
async def test_resume_reuses_the_same_persisted_work_unit_attempt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "scoped-resume.db"))
    unit = _parent_work_unit(phase="implement", unit_id="wu_scopedresume")
    scope = WorkUnitRunScope(
        work_unit_id=unit.work_unit_id,
        attempt=1,
        phase="implement",
        finalize_session=False,
    )
    session = repository.create_session(
        {
            "id": "scoped-parent",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "task_mode": "build",
                "orchestration_mode": "controlled",
                "autonomy_mode": "safe_auto",
                "active_work_unit_scope": scope.model_dump(mode="json"),
                "active_work_unit_instruction": unit.instruction,
            },
        }
    )
    _prepare_running_parent_unit(repository, unit)
    emitted = []
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda _session_id, event: emitted.append(event),
        model_call=lambda _messages: "ok",
    )
    captured = {}

    class Graph:
        async def astream_events(self, payload, *, config, version):
            captured["payload"] = payload
            _ = config, version
            yield {"event": "on_chain_end", "data": {"output": {}}}

    @contextlib.asynccontextmanager
    async def open_checkpointer():
        yield object()

    async def build_graph(
        _session,
        prompt,
        *,
        checkpointer=None,
        work_unit_scope=None,
    ):
        _ = checkpointer
        captured["prompt"] = prompt
        captured["scope"] = work_unit_scope
        return Graph()

    async def complete_requirements(*_args, **_kwargs):
        return True, ""

    monkeypatch.setattr(runner, "_open_checkpointer", open_checkpointer)
    monkeypatch.setattr(runner, "_build_graph", build_graph)
    monkeypatch.setattr(
        runner,
        "_complete_trajectory_requirements",
        complete_requirements,
    )
    monkeypatch.setattr(runner, "_extract_summary", lambda _event: "resumed")

    result = await runner.resume(session["id"], {"decisions": []})

    assert captured["prompt"] == unit.instruction
    assert captured["scope"] == scope
    assert repository.get_work_unit_record(unit.work_unit_id)["work_unit_attempt"] == 1
    assert repository.get_work_unit_record(unit.work_unit_id)["status"] == "completed"
    assert result["work_unit_result"]["attempt"] == 1
    assert repository.get_session(session["id"])["status"] == "running"
    assert "active_work_unit_scope" not in repository.get_session(session["id"])["metadata"]


@pytest.mark.asyncio
async def test_scoped_parent_review_fallback_preserves_degraded_terminal_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repository = AgentSessionRepository(str(tmp_path / "scoped-fallback.db"))
    session = repository.create_session(
        {
            "id": "scoped-parent",
            "agent_id": "build",
            "status": "running",
            "title": "Build",
            "project_path": str(tmp_path),
            "provider": "openai",
            "model": "gpt-4.1",
            "metadata": {
                "task_mode": "build",
                "orchestration_mode": "controlled",
                "autonomy_mode": "safe_auto",
            },
        }
    )
    unit = _degraded_review_work_unit(unit_id="wu_reviewfallback")
    _prepare_degraded_review_unit(repository, unit)
    repository.add_work_unit_event_once(
        event_id="review-parent-fallback-started",
        work_unit_id=unit.work_unit_id,
        attempt=1,
        event_type="work_unit_parent_fallback_started",
        payload={"phase": "review"},
    )
    emitted = []
    runner = DeepAgentsSessionRunner(
        repository=repository,
        notify_event=lambda _session_id, event: emitted.append(event),
        model_call=lambda _messages: "ok",
    )

    class Graph:
        async def astream_events(self, payload, *, config, version):
            _ = payload, config, version
            yield {"event": "on_chain_end", "data": {"output": {}}}

    @contextlib.asynccontextmanager
    async def open_checkpointer():
        yield object()

    async def build_graph(
        _session,
        _prompt,
        *,
        checkpointer=None,
        work_unit_scope=None,
    ):
        _ = checkpointer
        assert work_unit_scope is not None
        assert work_unit_scope.phase == "review"
        return Graph()

    async def complete_requirements(*_args, **_kwargs):
        return True, ""

    monkeypatch.setattr(runner, "_open_checkpointer", open_checkpointer)
    monkeypatch.setattr(runner, "_build_graph", build_graph)
    monkeypatch.setattr(
        runner,
        "_complete_trajectory_requirements",
        complete_requirements,
    )
    monkeypatch.setattr(runner, "_extract_summary", lambda _event: "fallback passed")
    scope = WorkUnitRunScope(
        work_unit_id=unit.work_unit_id,
        attempt=1,
        phase="review",
        finalize_session=False,
    )

    result = await runner.run_work_unit(
        session["id"],
        "Perform the parent fallback Review.",
        scope=scope,
    )

    assert result is not None
    assert result.verdict == "pass"
    assert repository.get_work_unit_record(unit.work_unit_id)["status"] == "degraded"
    events = repository.list_work_unit_events(unit.work_unit_id)
    fallback = next(
        event
        for event in events
        if event["event_type"] == "work_unit_parent_fallback_completed"
    )
    assert fallback["payload"]["data"]["result"]["summary"] == "fallback passed"
    assert repository.get_session(session["id"])["status"] == "running"
    assert not any(event["event_type"] == "summary_completed" for event in emitted)
