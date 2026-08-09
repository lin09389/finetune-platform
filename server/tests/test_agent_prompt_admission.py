from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from agent_session.models import AgentPromptRequest, AgentSessionCreate
from agent_session.repository import (
    AgentSessionRepository,
    PromptLeasePayloadConflict,
)
from agent_session.service import AgentSessionService
from fastapi import BackgroundTasks

from core.storage import run_schema_migrations


class _FirstReadBarrierRepository(AgentSessionRepository):
    """Hold the first session read so separate service locks overlap."""

    def __init__(self, db_path: str, barrier: Barrier) -> None:
        self._first_read_barrier = barrier
        self._wait_for_first_read = True
        super().__init__(db_path)

    def get_session(self, session_id: str):
        if self._wait_for_first_read:
            self._wait_for_first_read = False
            self._first_read_barrier.wait(timeout=5)
        return super().get_session(session_id)


def _utc(*, seconds: int = 0) -> datetime:
    return datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=seconds)


def _session_db(tmp_path: Path) -> tuple[str, str]:
    db_path = str(tmp_path / "prompt-admission.db")
    repository = AgentSessionRepository(db_path)
    session = repository.create_session(
        AgentSessionCreate(title="prompt admission", project_path=str(tmp_path)).model_dump()
    )
    return db_path, session["id"]


def test_prompt_lease_migration_is_idempotent_and_has_session_scope(tmp_path: Path) -> None:
    db_path = str(tmp_path / "migration.db")

    first = run_schema_migrations(db_path)
    second = run_schema_migrations(db_path)

    assert first["failed"] == []
    assert second["failed"] == []
    assert second["applied"] == 0

    with sqlite3.connect(db_path) as connection:
        versions = {
            row[0]
            for row in connection.execute(
                "SELECT version FROM migration_runs WHERE status = 'ok'"
            )
        }
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(agent_prompt_leases)")
        }
        indexes = {
            row[1]
            for row in connection.execute("PRAGMA index_list(agent_prompt_leases)")
        }

    assert "019" in versions
    assert {
        "session_id",
        "prompt_id",
        "command_id",
        "owner_instance_id",
        "state",
        "payload_digest",
        "attempt",
        "acquired_at",
        "renewed_at",
        "expires_at",
    } <= columns
    assert "idx_agent_prompt_leases_expiry" in indexes


def test_prompt_lease_acquire_is_idempotent_and_conflicts_fail_closed(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    payload = {"content": "inspect", "provider": "openai", "model": "gpt-test"}

    first = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        payload=payload,
        now=_utc(),
        lease_seconds=30,
    )
    duplicate = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1-retry",
        command_id="command-1",
        owner_instance_id="instance-2",
        payload=payload,
        now=_utc(seconds=1),
        lease_seconds=30,
    )

    assert first["status"] == "acquired"
    assert duplicate["status"] == "idempotent"
    assert duplicate["lease"]["prompt_id"] == "prompt-1"
    assert duplicate["lease"]["owner_instance_id"] == "instance-1"

    with pytest.raises(PromptLeasePayloadConflict, match="payload"):
        repository.acquire_prompt_lease(
            session_id=session_id,
            prompt_id="prompt-1-conflict",
            command_id="command-1",
            owner_instance_id="instance-2",
            payload={"content": "delete"},
            now=_utc(seconds=1),
            lease_seconds=30,
        )


def test_live_competing_owner_gets_stable_busy_result(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        payload={"content": "inspect"},
        now=_utc(),
        lease_seconds=30,
    )

    result = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-2",
        command_id="command-2",
        owner_instance_id="instance-2",
        payload={"content": "another"},
        now=_utc(seconds=1),
        lease_seconds=30,
    )

    assert result["status"] == "busy"
    assert result["reason_code"] == "prompt_lease_busy"
    assert result["lease"]["prompt_id"] == "prompt-1"


def test_terminal_lease_can_be_reused_before_original_expiry(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        payload={"content": "first"},
        now=_utc(),
        lease_seconds=30,
    )
    repository.release_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        attempt=1,
        state="completed",
        now=_utc(seconds=1),
    )

    next_lease = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-2",
        command_id="command-2",
        owner_instance_id="instance-2",
        payload={"content": "second"},
        now=_utc(seconds=2),
        lease_seconds=30,
    )

    assert next_lease["status"] == "acquired"
    assert next_lease["lease"]["prompt_id"] == "prompt-2"
    assert next_lease["lease"]["attempt"] == 1


def test_expired_lease_is_reclaimed_and_old_owner_cannot_release_new_owner(
    tmp_path: Path,
) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-old",
        command_id="command-old",
        owner_instance_id="instance-old",
        payload={"content": "inspect"},
        now=_utc(),
        lease_seconds=5,
    )

    reclaimed = repository.reclaim_expired_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-new",
        command_id="command-new",
        owner_instance_id="instance-new",
        payload={"content": "inspect again"},
        now=_utc(seconds=5),
        lease_seconds=30,
    )
    late_release = repository.release_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-old",
        command_id="command-old",
        owner_instance_id="instance-old",
        attempt=1,
        state="completed",
        now=_utc(seconds=6),
    )

    assert reclaimed["status"] == "reclaimed"
    assert reclaimed["lease"]["attempt"] == 2
    assert late_release["status"] == "stale"
    current = repository.get_prompt_lease(session_id)
    assert current["prompt_id"] == "prompt-new"
    assert current["owner_instance_id"] == "instance-new"
    assert current["state"] == "active"


def test_expired_owner_cannot_release_before_takeover(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    acquired = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-old",
        command_id="command-old",
        owner_instance_id="instance-old",
        payload={"content": "late"},
        now=_utc(),
        lease_seconds=5,
    )

    late_release = repository.release_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-old",
        command_id="command-old",
        owner_instance_id="instance-old",
        attempt=acquired["lease"]["attempt"],
        state="completed",
        now=_utc(seconds=5),
    )

    assert late_release["status"] == "expired"
    assert repository.get_prompt_lease(session_id)["state"] == "active"


def test_two_service_instances_do_not_admit_two_prompts(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    barrier = Barrier(2)
    repository_one = _FirstReadBarrierRepository(db_path, barrier)
    repository_two = _FirstReadBarrierRepository(db_path, barrier)
    service_one = AgentSessionService(repository_one, model_call=lambda _messages: "done")
    service_two = AgentSessionService(repository_two, model_call=lambda _messages: "done")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                service.start_prompt_background,
                session_id,
                AgentPromptRequest(content=f"prompt-{index}"),
                BackgroundTasks(),
            )
            for index, service in enumerate((service_one, service_two), start=1)
        ]
        responses = [future.result(timeout=10) for future in futures]

    user_parts = [
        part
        for part in repository_one.list_parts(session_id)
        if (part.get("payload") or {}).get("role") == "user"
    ]
    assert len(user_parts) == 1
    assert sum(response.metadata.get("active_prompt_id") == user_parts[0]["payload"]["prompt_id"] for response in responses) >= 1
    assert any(
        event["event_type"] == "prompt_already_running"
        and event["payload"].get("reason_code") == "prompt_lease_busy"
        for event in repository_one.list_events(session_id)
    )


def test_renew_release_and_cancel_are_owner_and_state_cas_operations(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    acquired = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        payload={"content": "long"},
        now=_utc(),
        lease_seconds=5,
    )
    attempt = acquired["lease"]["attempt"]

    renewed = repository.renew_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        attempt=attempt,
        now=_utc(seconds=1),
        lease_seconds=10,
    )
    wrong_owner = repository.renew_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-2",
        attempt=attempt,
        now=_utc(seconds=2),
        lease_seconds=10,
    )
    cancelled = repository.cancel_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        now=_utc(seconds=3),
    )
    late_release = repository.release_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        attempt=attempt,
        state="completed",
        now=_utc(seconds=4),
    )

    assert renewed["status"] == "renewed"
    assert renewed["lease"]["expires_at"] == "2026-08-09T12:00:11.000000Z"
    assert wrong_owner["status"] == "stale"
    assert cancelled["status"] == "cancelled"
    assert late_release["status"] == "stale"
    assert repository.get_prompt_lease(session_id)["state"] == "cancelled"


def test_expiry_boundary_is_closed_and_renewal_cannot_extend_expired_owner(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    acquired = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        payload={"content": "boundary"},
        now=_utc(),
        lease_seconds=5,
    )
    result = repository.renew_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-1",
        attempt=acquired["lease"]["attempt"],
        now=_utc(seconds=5),
        lease_seconds=5,
    )

    assert result["status"] == "expired"


def test_same_command_is_idempotent_through_service_and_conflicting_payload_fails(
    tmp_path: Path,
) -> None:
    db_path, session_id = _session_db(tmp_path)
    service = AgentSessionService(
        AgentSessionRepository(db_path),
        model_call=lambda _messages: "done",
    )
    first = service.start_prompt_background(
        session_id,
        AgentPromptRequest(content="same", command_id="command-1"),
        BackgroundTasks(),
    )
    duplicate = service.start_prompt_background(
        session_id,
        AgentPromptRequest(content="same", command_id="command-1"),
        BackgroundTasks(),
    )

    assert first.metadata["active_prompt_id"] == duplicate.metadata["active_prompt_id"]
    assert duplicate.metadata["prompt_admission_status"] == "idempotent"
    assert len(
        [
            part
            for part in service.repository.list_parts(session_id)
            if (part.get("payload") or {}).get("role") == "user"
        ]
    ) == 1
    with pytest.raises(PromptLeasePayloadConflict):
        service.start_prompt_background(
            session_id,
            AgentPromptRequest(content="different", command_id="command-1"),
            BackgroundTasks(),
        )


def test_expired_same_command_is_idempotent_and_never_replayed(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    repository = AgentSessionRepository(db_path)
    first = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-1",
        command_id="command-1",
        owner_instance_id="instance-old",
        payload={"content": "once"},
        now=_utc(),
        lease_seconds=5,
    )

    duplicate = repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-retry",
        command_id="command-1",
        owner_instance_id="instance-new",
        payload={"content": "once"},
        now=_utc(seconds=5),
        lease_seconds=30,
    )

    assert duplicate["status"] == "idempotent"
    assert duplicate["lease"] == first["lease"]
    assert repository.get_prompt_lease(session_id)["owner_instance_id"] == "instance-old"


def test_conflicting_command_and_idempotency_identity_fails_closed(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    service = AgentSessionService(
        AgentSessionRepository(db_path),
        model_call=lambda _messages: "done",
    )

    with pytest.raises(ValueError, match="same prompt"):
        service.start_prompt_background(
            session_id,
            AgentPromptRequest(
                content="ambiguous",
                command_id="command-1",
                idempotency_key="command-2",
            ),
            BackgroundTasks(),
        )


def test_active_metadata_without_durable_lease_is_not_execution_authority(tmp_path: Path) -> None:
    service = AgentSessionService(AgentSessionRepository(str(tmp_path / "metadata-only.db")))
    session = service.create_session(AgentSessionCreate(title="metadata-only"))
    service.repository.update_session(
        session.id,
        status="running",
        metadata={"active_prompt_id": "prompt-1", "background_run": True},
    )

    assert service.background_manager._is_active_prompt(session.id, "prompt-1") is False


def test_scheduling_failure_terminalizes_lease_after_admission(tmp_path: Path) -> None:
    class _ExplodingBackgroundTasks:
        def add_task(self, *_args, **_kwargs):
            raise RuntimeError("scheduler unavailable")

    db_path, session_id = _session_db(tmp_path)
    service = AgentSessionService(
        AgentSessionRepository(db_path),
        model_call=lambda _messages: "done",
    )

    with pytest.raises(RuntimeError, match="scheduler unavailable"):
        service.start_prompt_background(
            session_id,
            AgentPromptRequest(content="schedule me"),
            _ExplodingBackgroundTasks(),
        )

    lease = service.repository.get_prompt_lease(session_id)
    session = service.repository.get_session(session_id)
    assert lease["state"] == "released"
    assert session["metadata"]["active_prompt_id"] is None
    assert len(service.repository.list_parts(session_id)) == 1


def test_background_completion_releases_lease_as_completed(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    service = AgentSessionService(
        AgentSessionRepository(db_path),
        model_call=lambda _messages: "done",
    )
    tasks = BackgroundTasks()
    service.start_prompt_background(
        session_id,
        AgentPromptRequest(content="complete"),
        tasks,
    )

    async def complete(_session_id: str, _request: AgentPromptRequest):
        service.state_machine.mark_completed(_session_id)
        return service.get_session(_session_id)

    service.prompt = complete
    asyncio.run(tasks.tasks[0]())

    assert service.repository.get_prompt_lease(session_id)["state"] == "completed"
    assert service.repository.get_session(session_id)["metadata"]["active_prompt_id"] is None


def test_late_old_owner_cancellation_cannot_interrupt_reclaimed_prompt(tmp_path: Path) -> None:
    db_path, session_id = _session_db(tmp_path)
    service = AgentSessionService(
        AgentSessionRepository(db_path),
        model_call=lambda _messages: "done",
    )
    lease_now = datetime.now(UTC)
    old_lease = service.repository.acquire_prompt_lease(
        session_id=session_id,
        prompt_id="prompt-old",
        command_id="command-old",
        owner_instance_id=service.background_manager._owner_instance_id,
        payload={"content": "old"},
        now=lease_now,
        lease_seconds=5,
    )
    service.repository.update_session(
        session_id,
        status="running",
        metadata={"active_prompt_id": "prompt-old", "background_run": True},
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_prompt(_session_id: str, _request: AgentPromptRequest):
        started.set()
        await release.wait()

    service.prompt = blocked_prompt

    async def cancelled_old_owner() -> None:
        old_task = asyncio.create_task(
            service.background_manager._run_prompt_background(
                session_id,
                AgentPromptRequest(content="old"),
                str(old_lease["lease"]["prompt_id"]),
                str(old_lease["lease"]["command_id"]),
                int(old_lease["lease"]["attempt"]),
            )
        )
        await started.wait()
        reclaimed = service.repository.reclaim_expired_prompt_lease(
            session_id=session_id,
            prompt_id="prompt-new",
            command_id="command-new",
            owner_instance_id="instance-new",
            payload={"content": "new"},
            now=lease_now + timedelta(seconds=5),
            lease_seconds=30,
        )
        service.repository.update_session(
            session_id,
            status="running",
            metadata={"active_prompt_id": "prompt-new", "background_run": True},
        )
        old_task.cancel()
        await asyncio.gather(old_task, return_exceptions=True)
        return reclaimed

    reclaimed = asyncio.run(cancelled_old_owner())

    current = service.repository.get_prompt_lease(session_id)
    assert reclaimed["lease"]["prompt_id"] == "prompt-new"
    assert current["prompt_id"] == "prompt-new"
    assert current["state"] == "active"
    current_session = service.repository.get_session(session_id)
    assert current_session["status"] == "running"
    assert current_session["metadata"]["active_prompt_id"] == "prompt-new"
