from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import suppress
from copy import deepcopy
from datetime import datetime
from typing import Any

from .agent_registry import AgentRegistry
from .async_subagent_policy import (
    resolve_async_subagent_target,
    resolve_work_unit_subagent_target,
    work_unit_child_tool_intersection,
)
from .execution_context import AgentDefinition
from .permission import default_deepagents_permission_metadata
from .repository import AgentSessionRepository, WorkUnitStateConflict
from .runtime_contract import resolve_runtime_provider
from .status import (
    ASYNC_SUBTASK_STATUSES,
    ASYNC_SUBTASK_TERMINAL_STATUSES,
    FAILED_SESSION_STATUSES,
    WAITING_SESSION_STATUSES,
)
from .work_unit import (
    WORK_UNIT_RESULT_SCHEMA_VERSION,
    WorkUnit,
    WorkUnitResult,
    parse_work_unit,
    parse_work_unit_result,
)

logger = logging.getLogger(__name__)

CHILD_WAITING_STATUSES = WAITING_SESSION_STATUSES
CHILD_FAILURE_STATUSES = FAILED_SESSION_STATUSES

NotifyEvent = Callable[[str, dict[str, Any]], None]
InterruptSession = Callable[[str, str | None], Any]
ModelCall = Callable[[list[dict[str, str]]], Awaitable[str]]

INHERITED_CHILD_METADATA_KEYS = {
    "autonomy_mode",
    "deepagents_interrupt_on",
    "enabled_skill_sources",
    "memory_user_id",
    "org_id",
    "user_id",
    "workspace",
    "task_mode",
}


def _now() -> str:
    return datetime.now().isoformat()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _elapsed_ms(start: Any, end: Any) -> int | None:
    start_dt = _parse_time(start)
    end_dt = _parse_time(end)
    if not start_dt or not end_dt:
        return None
    return max(0, int((end_dt - start_dt).total_seconds() * 1000))


class AsyncSubagentService:
    def __init__(
        self,
        repository: AgentSessionRepository,
        notify_event: NotifyEvent,
        *,
        model_call: ModelCall | None = None,
        interrupt_session: InterruptSession | None = None,
        max_concurrency: int = 2,
    ):
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._tasks_lock = asyncio.Lock()
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._work_unit_semaphore: asyncio.Semaphore | None = None
        self._work_unit_semaphore_loop: asyncio.AbstractEventLoop | None = None
        self.repository = repository
        self.notify_event = notify_event
        self.model_call = model_call
        self.interrupt_session = interrupt_session
        self.max_concurrency = max(1, max_concurrency)
        self.agent_registry = AgentRegistry()

    def set_model_call(self, model_call: ModelCall | None) -> None:
        self.model_call = model_call

    async def start_task(self, parent_session_id: str, subagent_type: str, description: str) -> dict[str, Any]:
        parent = self._require_parent(parent_session_id)
        self._reject_pi_legacy_control(parent)
        description = description.strip()
        if not description:
            raise ValueError("Async subagent description is required")
        target = self._resolve_async_subagent(str(parent.get("agent_id") or ""), subagent_type)
        task = self.repository.create_subtask(
            {
                "parent_session_id": parent_session_id,
                "agent_name": target.id,
                "status": "pending",
                "input_json": {"description": description, "subagent_type": target.id, "revision": 1},
                "result_json": {},
                "previous_child_session_ids": [],
            }
        )
        self._record_subtask_event(task, "created", f"{target.name} 子任务已创建。", notify_parent=False)
        child = self._create_child_session(parent, target, task["id"], 1)
        task = self.repository.update_subtask(
            task["id"],
            child_session_id=child.get("id"),
            status="running",
            started_at=_now(),
            error=None,
        )
        self._publish_parent_part(parent_session_id, task, "running", f"{target.name} 子任务已启动。", "async_subtask_started")
        scheduled = await self._schedule_task(task["id"], str(child.get("id")), description)
        self._record_subtask_event(
            task,
            "scheduled" if scheduled else "schedule_skipped",
            "异步子任务已进入本地调度器。",
            notify_parent=False,
        )
        return self.task_response(task)

    async def start_work_unit(
        self,
        work_unit: WorkUnit,
        *,
        attempt: int,
    ) -> dict[str, Any]:
        """Start one orchestrator-owned read-only WorkUnit revision."""

        if not isinstance(work_unit, WorkUnit):
            raise TypeError("work_unit must be a validated WorkUnit")
        if attempt < 1 or attempt > work_unit.budget.max_attempts:
            raise ValueError("WorkUnit attempt is outside its durable budget")
        parent = self._require_parent(work_unit.parent_session_id)
        self._reject_pi_legacy_control(parent)
        if str(parent.get("agent_id") or "") != "build":
            raise ValueError("typed child WorkUnits require a Build parent")
        target = resolve_work_unit_subagent_target(self.agent_registry, work_unit)
        allowed_tools = work_unit_child_tool_intersection(target, work_unit)

        record = self.repository.create_work_unit_if_absent(work_unit)
        current_attempt = int(record.get("work_unit_attempt") or 0)
        if current_attempt == attempt - 1:
            record = self.repository.advance_work_unit_attempt(
                work_unit.work_unit_id,
                expected_attempt=current_attempt,
                event_id=self._work_unit_event_id(
                    work_unit.work_unit_id,
                    attempt,
                    "attempt_started",
                ),
            )
        elif current_attempt != attempt:
            raise WorkUnitStateConflict(
                "requested WorkUnit attempt does not match durable state"
            )

        status = str(record.get("status") or "")
        if status == "retrying" and current_attempt == attempt:
            raise WorkUnitStateConflict(
                "a failed WorkUnit attempt cannot be restarted without a new revision"
            )
        if status == "planned":
            record = self.repository.transition_work_unit(
                work_unit.work_unit_id,
                expected_attempt=attempt,
                target_status="ready",
                event_id=self._work_unit_event_id(
                    work_unit.work_unit_id,
                    attempt,
                    "ready",
                ),
                event_type="work_unit_ready",
                payload={"phase": work_unit.phase},
            )
            status = "ready"
        if status not in {"ready", "retrying", "running"}:
            raise WorkUnitStateConflict(
                f"WorkUnit cannot start from status {status!r}"
            )

        child_session_id = str(record.get("child_session_id") or "")
        if not child_session_id:
            child = self._create_work_unit_child_session(
                parent,
                target,
                work_unit,
                attempt=attempt,
                allowed_tools=allowed_tools,
            )
            child_session_id = str(child.get("id") or "")
            record = self.repository.bind_work_unit_child_once(
                work_unit.work_unit_id,
                attempt=attempt,
                child_session_id=child_session_id,
                event_id=self._work_unit_event_id(
                    work_unit.work_unit_id,
                    attempt,
                    "child_bound",
                    child_session_id,
                ),
            )

        if str(record.get("status") or "") != "running":
            record = self.repository.transition_work_unit(
                work_unit.work_unit_id,
                expected_attempt=attempt,
                target_status="running",
                event_id=self._work_unit_event_id(
                    work_unit.work_unit_id,
                    attempt,
                    "started",
                ),
                event_type="work_unit_started",
                payload={
                    "phase": work_unit.phase,
                    "owner": work_unit.owner,
                },
                expected_child_session_id=child_session_id,
            )
        prompt = self._work_unit_prompt(work_unit, attempt=attempt)
        await self._schedule_work_unit(
            work_unit.work_unit_id,
            child_session_id,
            prompt,
            attempt=attempt,
        )
        return record

    def check_task(self, parent_session_id: str, task_id: str) -> dict[str, Any]:
        task = self._require_task(parent_session_id, task_id)
        task = self._refresh_from_child(task)
        task = self.repository.update_subtask(task["id"], last_checked_at=_now())
        return self.task_response(task, include_result=True)

    def list_tasks(self, parent_session_id: str, status_filter: str | None = None) -> dict[str, Any]:
        self._require_parent(parent_session_id)
        normalized = self._normalize_filter(status_filter)
        tasks = [
            self._refresh_from_child(task)
            for task in self.repository.list_subtasks(parent_session_id, normalized)
        ]
        return {
            "tasks": [self.task_response(task, include_result=True) for task in tasks],
            "status_filter": normalized,
        }

    async def cancel_task(self, parent_session_id: str, task_id: str, reason: str | None = None) -> dict[str, Any]:
        task = self._require_task(parent_session_id, task_id)
        self._reject_pi_legacy_control(self._require_parent(parent_session_id))
        if task.get("status") in ASYNC_SUBTASK_TERMINAL_STATUSES:
            return self.task_response(task, include_result=True)

        message = reason or "用户取消了异步子任务。"
        child_session_id = str(task.get("child_session_id") or "")
        if child_session_id:
            self._interrupt_child(child_session_id, message)
        await self._cancel_registered_task(task_id)
        result_json = dict(task.get("result_json") or {})
        result_json.update({"summary": message, "child_status": "interrupted"})
        updated = self.repository.update_subtask(
            task["id"],
            status="cancelled",
            error=message,
            result_json=result_json,
            cancelled_at=_now(),
            completed_at=_now(),
        )
        self._publish_parent_part(parent_session_id, updated, "cancelled", message, "async_subtask_cancelled")
        return self.task_response(updated, include_result=True)

    async def cancel_work_unit(
        self,
        parent_session_id: str,
        work_unit_id: str,
        *,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Cancel the current durable revision of one typed WorkUnit."""

        record = self.repository.get_work_unit_record(work_unit_id)
        if record is None or record.get("parent_session_id") != parent_session_id:
            raise ValueError("typed WorkUnit does not belong to the parent session")
        self._reject_pi_legacy_control(self._require_parent(parent_session_id))
        if str(record.get("status") or "") in {
            "completed",
            "degraded",
            "cancelled",
        }:
            return record

        child_session_id = str(record.get("child_session_id") or "")
        message = (reason or "Parent Build cancelled the WorkUnit graph.").strip()
        if child_session_id:
            self._interrupt_child(child_session_id, message)
        await self._cancel_registered_task(work_unit_id)
        attempt = int(record.get("work_unit_attempt") or 0)
        return self.repository.transition_work_unit(
            work_unit_id,
            expected_attempt=attempt,
            target_status="cancelled",
            event_id=self._work_unit_event_id(
                work_unit_id,
                attempt,
                "cancelled",
                child_session_id or None,
            ),
            event_type="work_unit_cancelled",
            payload={"reason_code": "parent_cancelled", "summary": message},
            expected_child_session_id=child_session_id or None,
        )

    async def update_task(self, parent_session_id: str, task_id: str, description: str) -> dict[str, Any]:
        task = self._require_task(parent_session_id, task_id)
        parent = self._require_parent(parent_session_id)
        self._reject_pi_legacy_control(parent)
        description = description.strip()
        if not description:
            raise ValueError("Async subagent description is required")
        target = self._resolve_async_subagent(str(parent.get("agent_id") or ""), str(task.get("agent_name") or ""))

        old_child_id = str(task.get("child_session_id") or "")
        if old_child_id and task.get("status") not in ASYNC_SUBTASK_TERMINAL_STATUSES:
            self._interrupt_child(old_child_id, "异步子任务已重启，旧子会话停止。")
            await self._cancel_registered_task(task_id)

        previous = list(task.get("previous_child_session_ids") or [])
        if old_child_id:
            previous.append(old_child_id)
        revision = int((task.get("input_json") or {}).get("revision") or 1) + 1
        child = self._create_child_session(parent, target, task["id"], revision)
        updated = self.repository.update_subtask(
            task["id"],
            child_session_id=child.get("id"),
            status="running",
            input_json={"description": description, "subagent_type": target.id, "revision": revision},
            result_json={"summary": "异步子任务已重启。", "recovered": False},
            error=None,
            restart_count=int(task.get("restart_count") or 0) + 1,
            previous_child_session_ids=previous,
            started_at=_now(),
            completed_at=None,
            cancelled_at=None,
        )
        self._publish_parent_part(parent_session_id, updated, "running", f"{target.name} 子任务已重启。", "async_subtask_restarted")
        scheduled = await self._schedule_task(updated["id"], str(child.get("id")), description)
        self._record_subtask_event(
            updated,
            "scheduled" if scheduled else "schedule_skipped",
            "重启后的异步子任务已进入本地调度器。",
            notify_parent=False,
        )
        return self.task_response(updated, include_result=True)

    async def recover_running_tasks(self) -> dict[str, Any]:
        scheduled = 0
        synchronized = 0
        for task in self.repository.list_all_subtasks(statuses={"pending", "running"}):
            parent = self.repository.get_session(str(task.get("parent_session_id") or ""))
            if parent is not None and self._is_pi_build_session(parent):
                # Keep historical rows queryable, but never let restart recovery
                # turn them back into executable legacy subagent work.
                synchronized += 1
                continue
            refreshed = self._refresh_from_child(task)
            if refreshed.get("status") in ASYNC_SUBTASK_TERMINAL_STATUSES:
                self._record_subtask_event(refreshed, "recovery_skipped", "异步子任务已是终态，恢复流程跳过。", notify_parent=False)
                synchronized += 1
                continue
            child_session_id = str(refreshed.get("child_session_id") or "")
            description = str((refreshed.get("input_json") or {}).get("description") or "")
            if not child_session_id or not description:
                failed = self.repository.update_subtask(
                    refreshed["id"],
                    status="failed",
                    error="Async subtask cannot be recovered because child session or description is missing.",
                    completed_at=_now(),
                )
                self._record_subtask_event(failed, "recovery_failed", "异步子任务缺少 child session 或描述，无法恢复。", notify_parent=False)
                synchronized += 1
                continue
            if await self._schedule_task(refreshed["id"], child_session_id, description, recovered=True):
                self._record_subtask_event(refreshed, "recovered", "异步子任务已在服务启动时重新调度。", payload={"recovered": True})
                scheduled += 1
        return {"scheduled": scheduled, "synchronized": synchronized}

    def task_events(self, parent_session_id: str, task_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        self._require_task(parent_session_id, task_id)
        events = self.repository.list_subtask_events(task_id)
        return events[-limit:] if limit else events

    def parent_events(self, parent_session_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        self._require_parent(parent_session_id)
        events = self.repository.list_parent_subtask_events(parent_session_id)
        return events[-limit:] if limit else events

    def metrics(self, parent_session_id: str) -> dict[str, Any]:
        self._require_parent(parent_session_id)
        return self.repository.summarize_subtask_metrics(parent_session_id)

    async def shutdown(self) -> None:
        async with self._tasks_lock:
            tasks = list(self._tasks.values())
            self._tasks.clear()
        for task in tasks:
            if hasattr(task, "cancel"):
                task.cancel()
        awaitables = [task for task in tasks if hasattr(task, "__await__")]
        if awaitables:
            await asyncio.gather(*awaitables, return_exceptions=True)

    async def _cancel_registered_task(self, task_id: str) -> None:
        async with self._tasks_lock:
            task = self._tasks.pop(task_id, None)
        if task is None or not hasattr(task, "cancel") or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _schedule_task(self, task_id: str, child_session_id: str, description: str, *, recovered: bool = False) -> bool:
        async with self._tasks_lock:
            running = self._tasks.get(task_id)
            if running and hasattr(running, "done") and not running.done():
                return False
            task = asyncio.create_task(self._run_task(task_id, child_session_id, description, recovered=recovered))
            self._tasks[task_id] = task
            if hasattr(task, "add_done_callback"):
                task.add_done_callback(
                    lambda done: self._tasks.pop(task_id, None) if self._tasks.get(task_id) is done else None
                )
            return True

    async def _schedule_work_unit(
        self,
        work_unit_id: str,
        child_session_id: str,
        prompt: str,
        *,
        attempt: int,
        recovered: bool = False,
    ) -> bool:
        async with self._tasks_lock:
            running = self._tasks.get(work_unit_id)
            if running and hasattr(running, "done") and not running.done():
                return False
            task = asyncio.create_task(
                self._run_work_unit(
                    work_unit_id,
                    child_session_id,
                    prompt,
                    attempt=attempt,
                    recovered=recovered,
                )
            )
            self._tasks[work_unit_id] = task
            if hasattr(task, "add_done_callback"):
                task.add_done_callback(
                    lambda done: self._tasks.pop(work_unit_id, None)
                    if self._tasks.get(work_unit_id) is done
                    else None
                )
            return True

    async def _run_task(self, task_id: str, child_session_id: str, description: str, *, recovered: bool = False) -> None:
        semaphore = self._semaphore_for_loop()
        async with semaphore:
            task = self.repository.get_subtask(task_id)
            if not task or task.get("child_session_id") != child_session_id or task.get("status") != "running":
                if task:
                    self._record_subtask_event(
                        task,
                        "stale_child_ignored",
                        "旧 child session 结果已忽略。",
                        payload={"child_session_id": child_session_id},
                        notify_parent=False,
                    )
                return
            self._record_subtask_event(task, "started", "异步子任务开始执行。", payload={"recovered": recovered}, notify_parent=False)
            try:
                from .deepagents_runtime import DeepAgentsSessionRunner

                child_runner = DeepAgentsSessionRunner(
                    repository=self.repository,
                    notify_event=self.notify_event,
                    model_call=self.model_call,
                    async_subagent_service=None,
                    interrupt_session=self.interrupt_session,
                )
                result = await child_runner.run_prompt(child_session_id, description)
                fresh = self.repository.get_subtask(task_id)
                if not fresh or fresh.get("child_session_id") != child_session_id or fresh.get("status") != "running":
                    if fresh:
                        self._record_subtask_event(
                            fresh,
                            "stale_child_ignored",
                            "旧 child session 完成结果已忽略。",
                            payload={"child_session_id": child_session_id},
                            notify_parent=False,
                        )
                    return
                child_status = str(result.get("status") or "")
                summary = self._latest_summary(child_session_id) or f"子任务状态：{child_status}"
                result_json = {
                    "summary": summary,
                    "child_status": child_status,
                    "child_session_id": child_session_id,
                    "recovered": recovered,
                }
                if child_status in CHILD_WAITING_STATUSES:
                    updated = self.repository.update_subtask(
                        task_id,
                        status="running",
                        result_json=result_json,
                        error=None,
                    )
                    self._publish_parent_part(
                        str(updated.get("parent_session_id") or ""),
                        updated,
                        "running",
                        summary,
                        "async_subtask_waiting_permission",
                    )
                    return

                status = "completed" if child_status == "completed" else "failed"
                updated = self.repository.update_subtask(
                    task_id,
                    status=status,
                    result_json=result_json,
                    error=None if status == "completed" else summary,
                    completed_at=_now(),
                )
                event_type = "async_subtask_completed" if status == "completed" else "async_subtask_failed"
                self._publish_parent_part(str(updated.get("parent_session_id") or ""), updated, status, summary, event_type)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                fresh = self.repository.get_subtask(task_id)
                if not fresh or fresh.get("child_session_id") != child_session_id or fresh.get("status") != "running":
                    if fresh:
                        self._record_subtask_event(
                            fresh,
                            "stale_child_ignored",
                            "旧 child session 异常结果已忽略。",
                            payload={"child_session_id": child_session_id},
                            notify_parent=False,
                        )
                    return
                updated = self.repository.update_subtask(task_id, status="failed", error=str(exc)[:1200], completed_at=_now())
                self._publish_parent_part(
                    str(updated.get("parent_session_id") or ""),
                    updated,
                    "failed",
                    f"异步子任务失败：{str(exc)[:400]}",
                    "async_subtask_failed",
                )

    async def _run_work_unit(
        self,
        work_unit_id: str,
        child_session_id: str,
        prompt: str,
        *,
        attempt: int,
        recovered: bool = False,
    ) -> None:
        semaphore = self._work_unit_semaphore_for_loop()
        async with semaphore:
            record = self.repository.get_work_unit_record(work_unit_id)
            if not self._work_unit_revision_is_current(
                record,
                attempt=attempt,
                child_session_id=child_session_id,
            ):
                self._record_stale_work_unit_result(
                    work_unit_id,
                    attempt=attempt,
                    child_session_id=child_session_id,
                )
                return
            work_unit = parse_work_unit(
                dict((record.get("input_json") or {}).get("work_unit") or {})
            )
            try:
                from .deepagents_runtime import DeepAgentsSessionRunner

                child_runner = DeepAgentsSessionRunner(
                    repository=self.repository,
                    notify_event=self.notify_event,
                    model_call=self.model_call,
                    async_subagent_service=None,
                    interrupt_session=self.interrupt_session,
                )
                child = await child_runner.run_prompt(child_session_id, prompt)
                fresh = self.repository.get_work_unit_record(work_unit_id)
                if not self._work_unit_revision_is_current(
                    fresh,
                    attempt=attempt,
                    child_session_id=child_session_id,
                ):
                    self._record_stale_work_unit_result(
                        work_unit_id,
                        attempt=attempt,
                        child_session_id=child_session_id,
                    )
                    return
                child_status = str(child.get("status") or "")
                if child_status != "completed":
                    reason_code = (
                        "authority_violation"
                        if child_status in CHILD_WAITING_STATUSES
                        else "child_failed"
                    )
                    self._record_work_unit_failure(
                        work_unit,
                        attempt=attempt,
                        child_session_id=child_session_id,
                        reason_code=reason_code,
                        summary=f"Read-only child ended with status {child_status or 'unknown'}.",
                    )
                    return
                try:
                    result = self._parse_work_unit_result_from_child(
                        child_session_id,
                        work_unit=work_unit,
                        attempt=attempt,
                    )
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    self._record_work_unit_failure(
                        work_unit,
                        attempt=attempt,
                        child_session_id=child_session_id,
                        reason_code="invalid_result",
                        summary=f"Child returned an invalid WorkUnitResult: {str(exc)[:400]}",
                    )
                    return
                event_id = self._work_unit_event_id(
                    work_unit_id,
                    attempt,
                    "completed",
                    child_session_id,
                )
                self.repository.transition_work_unit(
                    work_unit_id,
                    expected_attempt=attempt,
                    target_status="completed",
                    event_id=event_id,
                    event_type="work_unit_completed",
                    payload={
                        "phase": work_unit.phase,
                        "verdict": result.verdict,
                        "recovered": recovered,
                    },
                    result=result,
                    expected_child_session_id=child_session_id,
                )
                self._publish_parent_work_unit_event(
                    work_unit,
                    event_id=event_id,
                    event_type="work_unit_completed",
                    attempt=attempt,
                    payload={
                        "phase": work_unit.phase,
                        "verdict": result.verdict,
                        "recovered": recovered,
                    },
                )
            except asyncio.CancelledError:
                raise
            except WorkUnitStateConflict:
                self._record_stale_work_unit_result(
                    work_unit_id,
                    attempt=attempt,
                    child_session_id=child_session_id,
                )
            except Exception as exc:
                self._record_work_unit_failure(
                    work_unit,
                    attempt=attempt,
                    child_session_id=child_session_id,
                    reason_code="child_runtime_error",
                    summary=f"Read-only child failed: {str(exc)[:400]}",
                )

    def _semaphore_for_loop(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self.max_concurrency)
            self._semaphore_loop = loop
        return self._semaphore

    def _work_unit_semaphore_for_loop(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if (
            self._work_unit_semaphore is None
            or self._work_unit_semaphore_loop is not loop
        ):
            self._work_unit_semaphore = asyncio.Semaphore(2)
            self._work_unit_semaphore_loop = loop
        return self._work_unit_semaphore

    def _create_child_session(self, parent: dict[str, Any], target: AgentDefinition, task_id: str, revision: int) -> dict[str, Any]:
        parent_metadata = dict(parent.get("metadata") or {})
        return self.repository.create_session(
            {
                "chat_session_id": parent.get("chat_session_id"),
                "agent_id": target.id,
                "status": "running",
                "title": f"{target.name} async task",
                "project_path": parent.get("project_path"),
                "provider": parent.get("provider"),
                "model": parent.get("model"),
                "metadata": {
                    **default_deepagents_permission_metadata(),
                    **self._child_inherited_metadata(parent_metadata),
                    "parent_session_id": parent.get("id"),
                    "async_task_id": task_id,
                    "async_task_revision": revision,
                    "async_subagent": True,
                },
            }
        )

    def _create_work_unit_child_session(
        self,
        parent: dict[str, Any],
        target: AgentDefinition,
        work_unit: WorkUnit,
        *,
        attempt: int,
        allowed_tools: tuple[str, ...],
    ) -> dict[str, Any]:
        child_session_id = self._work_unit_child_session_id(
            work_unit.work_unit_id,
            attempt,
        )
        parent_metadata = dict(parent.get("metadata") or {})
        projection = {
            "schema_version": "agent.execution.phase_projection.v1",
            "phase": work_unit.phase,
            "routing_mode": "controlled",
            "application": "next_runtime_contract",
            "allowed_tools": list(allowed_tools),
            "denied_tools": [],
            "blocked_reasons": [],
            "goal_plan_scope_hints": [
                scope.path for scope in work_unit.file_scopes
            ],
            "tightening_proof": {
                "phase_boundary_driver": "typed_work_unit.v1",
                "work_unit_authority": "read_only",
                "nested_delegation": False,
            },
            "runtime_bound": False,
        }
        metadata = {
            **self._child_inherited_metadata(parent_metadata),
            **default_deepagents_permission_metadata("read_only"),
            "orchestration_mode": "controlled",
            "phase_boundary_driver": "typed_work_unit.v1",
            "phase_tool_projection": projection,
            "parent_session_id": parent.get("id"),
            "work_unit_id": work_unit.work_unit_id,
            "work_unit_attempt": attempt,
            "plan_fingerprint": work_unit.plan_fingerprint,
            "work_unit_owner": work_unit.owner,
            "work_unit_file_scopes": [
                scope.model_dump(mode="json") for scope in work_unit.file_scopes
            ],
            "work_unit_tool_projection": work_unit.tool_projection.model_dump(
                mode="json"
            ),
            "async_subagent": True,
            "typed_work_unit": True,
        }
        existing = self.repository.get_session(child_session_id)
        if existing is not None:
            existing_metadata = dict(existing.get("metadata") or {})
            if (
                existing.get("agent_id") != target.id
                or existing.get("project_path") != parent.get("project_path")
                or existing_metadata.get("work_unit_id") != work_unit.work_unit_id
                or existing_metadata.get("work_unit_attempt") != attempt
            ):
                raise WorkUnitStateConflict(
                    "deterministic child session ID has conflicting content"
                )
            return existing
        try:
            return self.repository.create_session(
                {
                    "id": child_session_id,
                    "chat_session_id": parent.get("chat_session_id"),
                    "agent_id": target.id,
                    "status": "running",
                    "title": f"{target.name} WorkUnit {work_unit.title}",
                    "project_path": parent.get("project_path"),
                    "provider": parent.get("provider"),
                    "model": parent.get("model"),
                    "metadata": metadata,
                }
            )
        except sqlite3.IntegrityError:
            concurrent = self.repository.get_session(child_session_id)
            if concurrent is None:
                raise
            return concurrent

    def _record_work_unit_failure(
        self,
        work_unit: WorkUnit,
        *,
        attempt: int,
        child_session_id: str,
        reason_code: str,
        summary: str,
    ) -> None:
        payload = {
            "reason_code": reason_code,
            "summary": summary,
            "phase": work_unit.phase,
        }
        try:
            if attempt < work_unit.budget.max_attempts:
                event_id = self._work_unit_event_id(
                    work_unit.work_unit_id,
                    attempt,
                    "retrying",
                    child_session_id,
                )
                self.repository.transition_work_unit(
                    work_unit.work_unit_id,
                    expected_attempt=attempt,
                    target_status="retrying",
                    event_id=event_id,
                    event_type="work_unit_retrying",
                    payload=payload,
                    expected_child_session_id=child_session_id,
                )
                self._publish_parent_work_unit_event(
                    work_unit,
                    event_id=event_id,
                    event_type="work_unit_retrying",
                    attempt=attempt,
                    payload=payload,
                )
                return
            degraded_result = WorkUnitResult(
                schema_version=WORK_UNIT_RESULT_SCHEMA_VERSION,
                work_unit_id=work_unit.work_unit_id,
                attempt=attempt,
                verdict="degraded",
                summary=summary,
                diagnostic=payload,
            )
            event_id = self._work_unit_event_id(
                work_unit.work_unit_id,
                attempt,
                "degraded",
                child_session_id,
            )
            self.repository.transition_work_unit(
                work_unit.work_unit_id,
                expected_attempt=attempt,
                target_status="degraded",
                event_id=event_id,
                event_type="work_unit_degraded",
                payload=payload,
                result=degraded_result,
                expected_child_session_id=child_session_id,
            )
            self._publish_parent_work_unit_event(
                work_unit,
                event_id=event_id,
                event_type="work_unit_degraded",
                attempt=attempt,
                payload=payload,
            )
        except WorkUnitStateConflict:
            self._record_stale_work_unit_result(
                work_unit.work_unit_id,
                attempt=attempt,
                child_session_id=child_session_id,
            )

    def _publish_parent_work_unit_event(
        self,
        work_unit: WorkUnit,
        *,
        event_id: str,
        event_type: str,
        attempt: int,
        payload: dict[str, Any],
    ) -> None:
        self.notify_event(
            work_unit.parent_session_id,
            {
                "id": event_id,
                "session_id": work_unit.parent_session_id,
                "event_type": event_type,
                "message": f"WorkUnit {work_unit.title}: {event_type}",
                "payload": {
                    "session_id": work_unit.parent_session_id,
                    "work_unit_id": work_unit.work_unit_id,
                    "attempt": attempt,
                    "plan_fingerprint": work_unit.plan_fingerprint,
                    **payload,
                },
            },
        )

    def _record_stale_work_unit_result(
        self,
        work_unit_id: str,
        *,
        attempt: int,
        child_session_id: str,
    ) -> None:
        try:
            self.repository.add_work_unit_event_once(
                event_id=self._work_unit_event_id(
                    work_unit_id,
                    attempt,
                    "stale_result",
                    child_session_id,
                ),
                work_unit_id=work_unit_id,
                attempt=attempt,
                event_type="work_unit_stale_result_ignored",
                payload={"child_session_id": child_session_id},
            )
        except WorkUnitStateConflict:
            logger.debug(
                "Ignored stale WorkUnit result for missing or incompatible %s",
                work_unit_id,
            )

    def _parse_work_unit_result_from_child(
        self,
        child_session_id: str,
        *,
        work_unit: WorkUnit,
        attempt: int,
    ) -> WorkUnitResult:
        last_error: Exception | None = None
        for part in reversed(self.repository.list_parts(child_session_id)):
            if part.get("type") not in {"summary", "text"}:
                continue
            content = str(part.get("content") or "").strip()
            if not content:
                continue
            try:
                raw = self._extract_json_object(content)
                result = parse_work_unit_result(raw)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                last_error = exc
                continue
            if (
                result.work_unit_id != work_unit.work_unit_id
                or result.attempt != attempt
            ):
                raise ValueError("WorkUnitResult identity or attempt is stale")
            return result
        raise ValueError("child did not produce a valid WorkUnitResult") from last_error

    @staticmethod
    def _extract_json_object(content: str) -> object:
        candidate = content.strip()
        if candidate.startswith("```") and candidate.endswith("```"):
            lines = candidate.splitlines()
            candidate = "\n".join(lines[1:-1]).strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            decoder = json.JSONDecoder()
            for index, character in enumerate(candidate):
                if character != "{":
                    continue
                try:
                    value, _end = decoder.raw_decode(candidate[index:])
                except json.JSONDecodeError:
                    continue
                return value
            raise

    @staticmethod
    def _work_unit_revision_is_current(
        record: dict[str, Any] | None,
        *,
        attempt: int,
        child_session_id: str,
    ) -> bool:
        return bool(
            record
            and int(record.get("work_unit_attempt") or 0) == attempt
            and str(record.get("child_session_id") or "") == child_session_id
            and str(record.get("status") or "") == "running"
        )

    @staticmethod
    def _work_unit_child_session_id(
        work_unit_id: str,
        attempt: int,
    ) -> str:
        digest = hashlib.sha256(
            f"{work_unit_id}\x00{attempt}".encode()
        ).hexdigest()
        return f"ags_wu_{digest[:32]}"

    @staticmethod
    def _work_unit_event_id(
        work_unit_id: str,
        attempt: int,
        event_type: str,
        child_session_id: str | None = None,
    ) -> str:
        digest = hashlib.sha256(
            (
                f"{work_unit_id}\x00{attempt}\x00{event_type}\x00"
                f"{child_session_id or ''}"
            ).encode()
        ).hexdigest()
        return f"wue_{digest}"

    @staticmethod
    def _work_unit_prompt(
        work_unit: WorkUnit,
        *,
        attempt: int,
    ) -> str:
        scopes = ", ".join(scope.path for scope in work_unit.file_scopes)
        verification = json.dumps(
            [
                item.model_dump(mode="json")
                for item in work_unit.verification_requirements
            ],
            ensure_ascii=False,
        )
        artifacts = json.dumps(
            [item.model_dump(mode="json") for item in work_unit.expected_artifacts],
            ensure_ascii=False,
        )
        return (
            "Complete this read-only WorkUnit. Do not modify files, execute "
            "commands, request approval, or delegate another agent.\n"
            f"WorkUnit ID: {work_unit.work_unit_id}\n"
            f"Attempt: {attempt}\n"
            f"Phase: {work_unit.phase}\n"
            f"Read-only scope: {scopes}\n"
            f"Instruction: {work_unit.instruction}\n"
            f"Verification requirements: {verification}\n"
            f"Expected safe artifacts: {artifacts}\n"
            "Your final response must be one JSON object matching "
            "agent.work_unit.result.v1 with work_unit_id and attempt unchanged. "
            "Include verdict, summary, findings, evidence_refs, artifact_refs, "
            "recommended_next_phase, and diagnostic. Do not include hidden reasoning."
        )

    @staticmethod
    def _child_inherited_metadata(parent_metadata: dict[str, Any]) -> dict[str, Any]:
        return {
            key: deepcopy(parent_metadata[key])
            for key in INHERITED_CHILD_METADATA_KEYS
            if key in parent_metadata
        }

    def _require_parent(self, parent_session_id: str) -> dict[str, Any]:
        parent = self.repository.get_session(parent_session_id)
        if not parent:
            raise ValueError("Parent agent session not found")
        return parent

    @staticmethod
    def _is_pi_build_session(session: dict[str, Any]) -> bool:
        metadata = session.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        try:
            provider = resolve_runtime_provider(metadata)
        except ValueError:
            return True
        return (
            provider == "pi"
            and str(session.get("agent_id") or "build") == "build"
            and str(metadata.get("task_mode") or "build").strip().lower() == "build"
        )

    @classmethod
    def _reject_pi_legacy_control(cls, session: dict[str, Any]) -> None:
        if cls._is_pi_build_session(session):
            raise ValueError("Pi sessions do not support legacy subagent control")

    def _require_task(self, parent_session_id: str, task_id: str) -> dict[str, Any]:
        task = self.repository.get_subtask(task_id.strip())
        if not task or task.get("parent_session_id") != parent_session_id:
            raise ValueError("Async subagent task not found")
        return task

    def _resolve_async_subagent(self, parent_agent_id: str, subagent_type: str) -> AgentDefinition:
        return resolve_async_subagent_target(self.agent_registry, parent_agent_id, subagent_type)

    def _refresh_from_child(self, task: dict[str, Any]) -> dict[str, Any]:
        if task.get("status") not in {"pending", "running"} or not task.get("child_session_id"):
            return task
        child = self.repository.get_session(str(task.get("child_session_id")))
        child_status = str((child or {}).get("status") or "")
        if child_status == "completed":
            summary = self._latest_summary(str(task.get("child_session_id"))) or "异步子任务已完成。"
            updated = self.repository.update_subtask(
                task["id"],
                status="completed",
                result_json={"summary": summary, "child_status": child_status},
                completed_at=_now(),
            )
            self._record_subtask_event(updated, "completed", summary)
            return updated
        if child_status in CHILD_WAITING_STATUSES:
            summary = self._latest_summary(str(task.get("child_session_id"))) or f"子任务状态：{child_status}"
            result_json = dict(task.get("result_json") or {})
            result_json.update({"summary": summary, "child_status": child_status})
            updated = self.repository.update_subtask(task["id"], status="running", result_json=result_json, error=None)
            self._record_subtask_event(updated, "waiting_permission", summary)
            return updated
        if child_status in CHILD_FAILURE_STATUSES:
            summary = self._latest_summary(str(task.get("child_session_id"))) or f"子任务状态：{child_status}"
            updated = self.repository.update_subtask(
                task["id"],
                status="failed",
                result_json={"summary": summary, "child_status": child_status},
                error=summary,
                completed_at=_now(),
            )
            self._record_subtask_event(updated, "failed", summary)
            return updated
        return task

    def _interrupt_child(self, child_session_id: str, reason: str) -> None:
        if self.interrupt_session is not None:
            self.interrupt_session(child_session_id, reason)
            return
        child = self.repository.get_session(child_session_id)
        if child and str(child.get("status") or "") not in {"completed", "failed", "interrupted"}:
            metadata = dict(child.get("metadata") or {})
            metadata["interrupt_requested"] = True
            metadata["interrupted_at"] = _now()
            self.repository.update_session(child_session_id, status="interrupted", metadata=metadata)

    def _publish_parent_part(self, parent_session_id: str, task: dict[str, Any], status: str, content: str, event_type: str) -> None:
        if not parent_session_id:
            return
        short_event_type = event_type.removeprefix("async_subtask_")
        self._record_subtask_event(task, short_event_type, content, status=status, notify_parent=False)
        child_state = self._child_state_payload(task)
        payload = {
            "runtime": "deepagents",
            "task_id": task.get("id"),
            "child_session_id": task.get("child_session_id"),
            "agent_name": task.get("agent_name"),
            "agent_role": "async_subagent",
            "async_status": status,
            **child_state,
            "health_status": self._health_status(task),
            "chunk_type": "async_task",
        }
        part = self.repository.add_part(
            parent_session_id,
            "summary",
            status="failed" if status == "failed" else ("completed" if status in {"completed", "cancelled"} else "running"),
            title=f"异步子任务：{task.get('agent_name')}",
            content=content,
            payload=payload,
        )
        event = self.repository.add_event(
            parent_session_id,
            event_type,
            content,
            {
                "session_id": parent_session_id,
                "part_id": part.get("id"),
                "part_type": "summary",
                "status": part.get("status"),
                "summary": content,
                "part": part,
                **payload,
            },
        )
        self.notify_event(parent_session_id, event)

    def _record_subtask_event(
        self,
        task: dict[str, Any],
        event_type: str,
        message: str,
        *,
        status: str | None = None,
        payload: dict[str, Any] | None = None,
        notify_parent: bool = True,
    ) -> dict[str, Any]:
        parent_session_id = str(task.get("parent_session_id") or "")
        event = self.repository.add_subtask_event(
            str(task.get("id") or ""),
            parent_session_id,
            event_type,
            message,
            child_session_id=task.get("child_session_id"),
            status=status or task.get("status"),
            payload={
                "agent_name": task.get("agent_name"),
                "restart_count": task.get("restart_count") or 0,
                "health_status": self._health_status(task),
                **self._child_state_payload(task),
                **(payload or {}),
            },
        )
        if notify_parent and parent_session_id:
            child_state = self._child_state_payload(task)
            parent_event = self.repository.add_event(
                parent_session_id,
                f"async_subtask_{event_type}",
                message,
                {
                    "session_id": parent_session_id,
                    "task_id": task.get("id"),
                    "child_session_id": task.get("child_session_id"),
                    "agent_name": task.get("agent_name"),
                    "agent_role": "async_subagent",
                    "async_status": status or task.get("status"),
                    **child_state,
                    "health_status": self._health_status(task),
                    "chunk_type": "async_task",
                    "subtask_event": event,
                    "summary": message,
                },
            )
            self.notify_event(parent_session_id, parent_event)
        return event

    def _child_state_payload(self, task: dict[str, Any]) -> dict[str, Any]:
        child_session_id = str(task.get("child_session_id") or "")
        result = task.get("result_json") or {}
        child = self.repository.get_session(child_session_id) if child_session_id else None
        child_status = str((child or {}).get("status") or result.get("child_status") or "")
        metadata = dict((child or {}).get("metadata") or {})
        ui_state = metadata.get("ui_state") if isinstance(metadata.get("ui_state"), dict) else {}
        pending_permission = ui_state.get("pending_permission") if isinstance(ui_state, dict) else None
        pending_permission_part_id = (
            pending_permission.get("part_id")
            if isinstance(pending_permission, dict)
            else None
        )
        has_pending_permission = bool(pending_permission) or child_status in CHILD_WAITING_STATUSES
        return {
            "child_status": child_status or None,
            "has_pending_permission": has_pending_permission,
            "pending_permission_part_id": pending_permission_part_id,
        }

    def _latest_summary(self, session_id: str) -> str:
        for part in reversed(self.repository.list_parts(session_id)):
            if part.get("type") == "summary" and part.get("content"):
                return str(part.get("content"))
        return ""

    @staticmethod
    def _normalize_filter(status_filter: str | None) -> str:
        normalized = (status_filter or "all").strip().lower()
        if normalized not in ASYNC_SUBTASK_STATUSES | {"all"}:
            raise ValueError(f"Invalid async task status filter: {status_filter}")
        return normalized

    def task_response(self, task: dict[str, Any], *, include_result: bool = False) -> dict[str, Any]:
        result = task.get("result_json") or {}
        if not include_result and task.get("status") not in ASYNC_SUBTASK_TERMINAL_STATUSES:
            result = {}
        events = self.repository.list_subtask_events(str(task.get("id") or ""))
        tail_events = events[-20:] if include_result else []
        diagnostics = self._task_diagnostics(task, events)
        child_state = self._child_state_payload(task)
        return {
            "task_id": task.get("id"),
            "parent_session_id": task.get("parent_session_id"),
            "child_session_id": task.get("child_session_id"),
            "previous_child_session_ids": task.get("previous_child_session_ids") or [],
            "agent_name": task.get("agent_name"),
            "status": task.get("status"),
            "input": task.get("input_json") or {},
            "result": result,
            "error": task.get("error"),
            "restart_count": int(task.get("restart_count") or 0),
            "created_at": task.get("created_at"),
            "updated_at": task.get("updated_at"),
            "started_at": task.get("started_at"),
            "completed_at": task.get("completed_at"),
            "cancelled_at": task.get("cancelled_at"),
            "last_checked_at": task.get("last_checked_at"),
            "diagnostics": diagnostics,
            "events": tail_events,
            "duration_ms": self._duration_ms(task),
            "queue_wait_ms": _elapsed_ms(task.get("created_at"), task.get("started_at")),
            "health_status": self._health_status(task),
            **child_state,
        }

    def _task_diagnostics(self, task: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
        child_session_id = str(task.get("child_session_id") or "")
        child = self.repository.get_session(child_session_id) if child_session_id else None
        last = events[-1] if events else None
        warnings: list[str] = []
        status = str(task.get("status") or "")
        if status == "failed" and task.get("error"):
            warnings.append(str(task.get("error")))
        if status in {"pending", "running"} and not child_session_id:
            warnings.append("缺少 child session，任务可能无法执行。")
        return {
            "last_event_type": (last or {}).get("event_type"),
            "last_event_at": (last or {}).get("created_at"),
            "recovery_count": sum(1 for event in events if event.get("event_type") == "recovered"),
            "restart_count": int(task.get("restart_count") or 0),
            "child_status": (child or {}).get("status"),
            "registry_state": self._registry_state(str(task.get("id") or "")),
            "warnings": warnings,
        }

    def _registry_state(self, task_id: str) -> str:
        task = self._tasks.get(task_id)
        if task is None:
            return "idle"
        if hasattr(task, "done") and task.done():
            return "done"
        return "scheduled"

    @staticmethod
    def _duration_ms(task: dict[str, Any]) -> int | None:
        start = task.get("started_at") or task.get("created_at")
        end = task.get("completed_at") or task.get("cancelled_at")
        if not end and task.get("status") in {"pending", "running"}:
            end = _now()
        return _elapsed_ms(start, end)

    @staticmethod
    def _health_status(task: dict[str, Any]) -> str:
        status = str(task.get("status") or "")
        if status == "completed":
            return "ok"
        if status == "cancelled":
            return "cancelled"
        if status == "failed":
            return "failed"
        if status in {"pending", "running"}:
            return "waiting"
        return "attention"
