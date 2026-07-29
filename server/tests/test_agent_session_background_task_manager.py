"""BackgroundTaskManagerService 专属最小回归：任务登记、取消、清理与异常路径。

集成级别的完整链路（HITL、超时终态、重启恢复等）仍由
test_agent_session_deepagents_runtime.py 覆盖；本文件只针对
agent_session/services/background_task_manager.py 的任务簿记边界。
"""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
from agent_session.models import AgentPromptRequest, AgentSessionCreate
from agent_session.repository import AgentSessionRepository
from agent_session.service import AgentSessionService


def _make_service(tmp_path: Path) -> AgentSessionService:
    return AgentSessionService(AgentSessionRepository(str(tmp_path / "agents.db")))


def _mark_running(service: AgentSessionService, session_id: str, prompt_id: str) -> None:
    service.repository.update_session(
        session_id,
        status="running",
        metadata={"runtime": "deepagents", "active_prompt_id": prompt_id, "background_run": True},
    )


@pytest.mark.asyncio
async def test_run_prompt_background_registers_task_and_cleans_up(tmp_path: Path):
    """任务登记：运行中 _prompt_tasks 有记录，完成后任务与 start lock 均被清理。"""
    service = _make_service(tmp_path)
    manager = service.background_manager
    session = service.create_session(AgentSessionCreate(title="register", project_path=str(Path.cwd())))
    _mark_running(service, session.id, "prompt-1")
    manager._session_start_lock(session.id)
    started = asyncio.Event()
    release = asyncio.Event()

    async def waiting_prompt(_session_id, _request):
        started.set()
        await release.wait()

    service.prompt = waiting_prompt
    task = asyncio.create_task(manager._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-1"))
    await asyncio.wait_for(started.wait(), timeout=2)

    assert session.id in manager._prompt_tasks
    assert manager._has_running_prompt_task(session.id) is True

    release.set()
    await asyncio.wait_for(task, timeout=2)

    assert session.id not in manager._prompt_tasks
    assert manager._has_running_prompt_task(session.id) is False
    assert session.id not in manager._session_start_locks
    current = service.get_session(session.id)
    assert current.metadata["active_prompt_id"] is None


@pytest.mark.asyncio
async def test_stale_prompt_id_skips_execution_without_side_effects(tmp_path: Path):
    """任务登记守卫：prompt_id 与 active_prompt_id 不一致时不执行 prompt。"""
    service = _make_service(tmp_path)
    manager = service.background_manager
    session = service.create_session(AgentSessionCreate(title="stale", project_path=str(Path.cwd())))
    _mark_running(service, session.id, "prompt-new")
    called = False

    async def stale_prompt(_session_id, _request):
        nonlocal called
        called = True
        raise RuntimeError("stale prompt should not run")

    service.prompt = stale_prompt
    await manager._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-old")

    assert called is False
    assert session.id not in manager._prompt_tasks
    current = service.get_session(session.id)
    assert current.status == "running"
    assert current.metadata["active_prompt_id"] == "prompt-new"


@pytest.mark.asyncio
async def test_cancel_prompt_task_cancels_and_persists_interruption(tmp_path: Path):
    """取消：_cancel_prompt_task 触发 CancelledError，会话持久化为 interrupted。"""
    service = _make_service(tmp_path)
    manager = service.background_manager

    # 未登记的 session 取消是安全 no-op。
    manager._cancel_prompt_task("missing-session")

    session = service.create_session(AgentSessionCreate(title="cancel", project_path=str(Path.cwd())))
    _mark_running(service, session.id, "prompt-1")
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
    task = asyncio.create_task(manager._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-1"))
    await asyncio.wait_for(started.wait(), timeout=2)

    manager._cancel_prompt_task(session.id)
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    assert session.id not in manager._prompt_tasks
    current = service.get_session(session.id)
    assert current.status == "interrupted"
    assert current.metadata["active_prompt_id"] is None
    assert current.metadata["background_run"] is False


@pytest.mark.asyncio
async def test_shutdown_prompt_tasks_interrupts_and_rejects_new_prompts(tmp_path: Path):
    """清理：shutdown 持久化中断、取消任务，并拒绝新的后台 prompt。"""
    service = _make_service(tmp_path)
    manager = service.background_manager
    session = service.create_session(AgentSessionCreate(title="shutdown", project_path=str(Path.cwd())))
    _mark_running(service, session.id, "prompt-1")
    started = asyncio.Event()

    async def wait_forever(_session_id, _request):
        started.set()
        await asyncio.Event().wait()

    service.prompt = wait_forever
    task = asyncio.create_task(manager._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-1"))
    await asyncio.wait_for(started.wait(), timeout=2)

    result = await manager.shutdown_prompt_tasks(timeout_seconds=2)
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    assert result["interrupted"] == 1
    stopped = service.get_session(session.id)
    assert stopped.status == "interrupted"
    assert any(part.type == "summary" and "服务正在关闭" in part.content for part in stopped.parts)
    with pytest.raises(RuntimeError, match="shutting down"):
        manager.start_prompt_background(session.id, AgentPromptRequest(content="again"), None)


@pytest.mark.asyncio
async def test_prompt_exception_records_failure_and_clears_registry(tmp_path: Path):
    """异常路径：prompt 抛错走 record_prompt_failure 并清理任务登记。"""
    service = _make_service(tmp_path)
    manager = service.background_manager
    session = service.create_session(AgentSessionCreate(title="failure", project_path=str(Path.cwd())))
    _mark_running(service, session.id, "prompt-1")

    async def failing_prompt(_session_id, _request):
        raise RuntimeError("prompt exploded")

    service.prompt = failing_prompt
    await manager._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-1")

    assert session.id not in manager._prompt_tasks
    failed = service.get_session(session.id)
    assert failed.status == "needs_manual_review"
    assert failed.metadata["failure_kind"] == "runtime_error"
    assert "prompt exploded" in failed.metadata["latest_error"]
    assert any(part.type == "summary" and "prompt exploded" in part.content for part in failed.parts)


@pytest.mark.asyncio
async def test_failure_recording_failure_uses_minimal_fallback(tmp_path: Path, caplog):
    """异常路径：标准失败记录也失败时，走最小 fallback 写入终态。"""
    service = _make_service(tmp_path)
    manager = service.background_manager
    session = service.create_session(AgentSessionCreate(title="fallback", project_path=str(Path.cwd())))
    _mark_running(service, session.id, "prompt-1")

    async def failing_prompt(_session_id, _request):
        raise RuntimeError("prompt exploded")

    def failing_record(_session_id, _exc):
        raise RuntimeError("database locked")

    service.prompt = failing_prompt
    service.record_prompt_failure = failing_record

    caplog.set_level("ERROR")
    await manager._run_prompt_background(session.id, AgentPromptRequest(content="run"), "prompt-1")

    failed = service.get_session(session.id)
    assert failed.status == "needs_manual_review"
    assert "prompt exploded" in failed.metadata["latest_error"]
    assert any("Failed to record Agent background failure" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_await_with_session_timeout_labels_wall_clock_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """异常路径：超出 wall-clock 预算时抛出带 AGENT_SESSION_MAX_SECONDS 标注的超时。"""
    manager = _make_service(tmp_path).background_manager
    monkeypatch.setattr(manager, "_session_max_seconds", lambda: 0.05)

    with pytest.raises(TimeoutError, match=r"prompt exceeded wall-clock limit .*AGENT_SESSION_MAX_SECONDS"):
        await manager._await_with_session_timeout(asyncio.sleep(1), label="prompt")
