from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_runtime.repository import AgentRuntimeRepository
from agent_session.repository import AgentSessionRepository
from agent_session.services.event_broadcast import EventBroadcastService

from core.db_manager import get_db_pool


def _repository(tmp_path: Path) -> tuple[AgentSessionRepository, AgentRuntimeRepository, str]:
    db_path = str(tmp_path / "agent-runtime-uow.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi runtime",
            "metadata": {},
        }
    )
    return sessions, AgentRuntimeRepository(db_path), db_path


def _write(repository: AgentRuntimeRepository):
    return repository.accept_command(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        idempotency_key="idempotency-1",
        operation_type="runtime.start_turn",
        payload={"prompt": "inspect"},
        session_status="waiting_approval",
        model_request={
            "request_id": "request-1",
            "turn_id": "turn-1",
            "model_ref": "build-default",
            "messages": [{"role": "user", "content": "inspect"}],
        },
        queue={
            "queue_entry_id": "queue-1",
            "command_id": "steering-1",
            "kind": "steering",
            "text": "focus on tests",
        },
        invocation={
            "invocation_id": "invocation-1",
            "tool_call_id": "call-1",
            "turn_id": "turn-1",
            "canonical_tool_name": "workspace.read_file",
            "arguments": {"path": "README.md"},
            "idempotency_key": "invocation-key-1",
            "status": "pending_approval",
        },
        approval={
            "approval_id": "approval-1",
            "invocation_id": "invocation-1",
            "tool_call_id": "call-1",
            "decision": "pending",
        },
        workbench_projection={
            "status": "waiting_approval",
            "pending_invocation_id": "invocation-1",
        },
        public_event={
            "event_type": "approval.pending",
            "message": "Approval required",
            "payload": {
                "summary": "Approval required for a read-only invocation",
                "invocation_id": "invocation-1",
            },
        },
    )


def test_one_uow_connection_commits_all_runtime_authority_and_calls_publisher_after_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, repository, db_path = _repository(tmp_path)
    pool = get_db_pool(db_path)
    acquired: list[object] = []
    original_acquire = pool._acquire_connection

    def observe_acquire():
        connection = original_acquire()
        acquired.append(connection)
        return connection

    monkeypatch.setattr(pool, "_acquire_connection", observe_acquire)
    published: list[list[dict[str, object]]] = []

    with repository.unit_of_work(on_commit=lambda rows: published.append(rows)) as uow:
        connection = uow.connection
        result = uow.accept_command(
            session_id="session-1",
            frame_id="frame-1",
            operation_id="operation-1",
            idempotency_key="idempotency-1",
            operation_type="runtime.start_turn",
            payload={"prompt": "inspect"},
            session_status="running",
            workbench_projection={"status": "running"},
            public_event={
                "event_type": "turn.started",
                "message": "Turn started",
                "payload": {"summary": "started"},
            },
        )
        assert uow.connection is connection
        assert acquired == [connection]

    assert result.duplicate is False
    assert uow.committed is True
    assert published and published[0][0]["id"] == result.outbox["id"]
    persisted_session = sessions.get_session("session-1")
    assert persisted_session["status"] == "running"
    assert persisted_session["metadata"]["current_phase"] == "running"
    assert persisted_session["metadata"]["state"]["current_phase"] == "running"
    assert repository.get_operation("session-1", "operation-1") is not None
    assert len(repository.list_journal("session-1")) == 1
    assert repository.get_workbench_projection("session-1")["sequence"] == 0
    assert len(repository.list_public_outbox("session-1")) == 1


def test_unsupported_session_status_fails_closed_and_rolls_back(tmp_path: Path) -> None:
    sessions, repository, _ = _repository(tmp_path)

    with pytest.raises(ValueError, match="unsupported atomic session status"):
        repository.accept_command(
            session_id="session-1",
            frame_id="frame-invalid-status",
            operation_id="operation-invalid-status",
            idempotency_key="idempotency-invalid-status",
            operation_type="runtime.start_turn",
            payload={"prompt": "inspect"},
            session_status="made_up",
            public_event={
                "event_type": "turn.started",
                "message": "Turn started",
                "payload": {},
            },
        )

    assert sessions.get_session("session-1")["status"] == "idle"
    assert repository.list_journal("session-1") == []
    assert repository.list_public_outbox("session-1") == []


@pytest.mark.parametrize(
    "failure_step",
    [
        "operation",
        "journal",
        "model_request",
        "session_status",
        "queue",
        "invocation",
        "approval",
        "projection",
        "outbox",
    ],
)
def test_failure_after_each_authority_write_rolls_back_everything(
    tmp_path: Path, failure_step: str
) -> None:
    sessions, repository, db_path = _repository(tmp_path)
    published: list[list[dict[str, object]]] = []

    def inject(step: str) -> None:
        if step == failure_step:
            raise RuntimeError(f"injected after {step}")

    with pytest.raises(RuntimeError, match=failure_step), repository.unit_of_work(
        failure_injector=inject,
        on_commit=lambda rows: published.append(rows),
    ) as uow:
        uow.accept_command(
            session_id="session-1",
            frame_id="frame-1",
            operation_id="operation-1",
            idempotency_key="idempotency-1",
            operation_type="runtime.start_turn",
            payload={"prompt": "inspect"},
            session_status="running",
            model_request={
                "request_id": "request-1",
                "turn_id": "turn-1",
                "model_ref": "build-default",
                "messages": [{"role": "user", "content": "inspect"}],
            },
            queue={
                "queue_entry_id": "queue-1",
                "command_id": "steering-1",
                "kind": "steering",
                "text": "focus on tests",
            },
            invocation={
                "invocation_id": "invocation-1",
                "tool_call_id": "call-1",
                "turn_id": "turn-1",
                "canonical_tool_name": "workspace.read_file",
                "arguments": {"path": "README.md"},
                "idempotency_key": "invocation-key-1",
                "status": "pending_approval",
            },
            approval={
                "approval_id": "approval-1",
                "invocation_id": "invocation-1",
                "tool_call_id": "call-1",
                "decision": "pending",
            },
            workbench_projection={"status": "running"},
            public_event={
                "event_type": "turn.started",
                "message": "Turn started",
                "payload": {"summary": "started"},
            },
        )

    assert published == []
    assert sessions.get_session("session-1")["status"] == "idle"
    assert repository.get_operation("session-1", "operation-1") is None
    assert repository.list_journal("session-1") == []
    assert repository.list_model_requests("session-1") == []
    assert repository.list_queue("session-1") == []
    assert repository.list_invocations("session-1") == []
    assert repository.list_approvals("session-1") == []
    assert repository.get_workbench_projection("session-1") is None
    assert repository.list_public_outbox("session-1") == []


def test_exception_in_uow_body_never_publishes_or_leaves_partial_authority(tmp_path: Path) -> None:
    sessions, repository, _ = _repository(tmp_path)
    published: list[list[dict[str, object]]] = []

    with pytest.raises(ValueError, match="caller failure"), repository.unit_of_work(
        on_commit=lambda rows: published.append(rows)
    ) as uow:
        uow.accept_command(
            session_id="session-1",
            frame_id="frame-1",
            operation_id="operation-1",
            idempotency_key="idempotency-1",
            operation_type="runtime.start_turn",
            payload={"prompt": "inspect"},
            session_status="running",
            public_event={
                "event_type": "turn.started",
                "message": "Turn started",
                "payload": {"summary": "started"},
            },
        )
        raise ValueError("caller failure")

    assert published == []
    assert sessions.get_session("session-1")["status"] == "idle"
    assert repository.list_journal("session-1") == []
    assert repository.list_public_outbox("session-1") == []


def test_commit_failure_rolls_back_and_never_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, repository, db_path = _repository(tmp_path)
    pool = get_db_pool(db_path)
    pool.close_all()
    pool = get_db_pool(db_path)
    original_create = pool._create_connection

    class CommitFailingConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self.connection = connection

        def commit(self) -> None:
            raise sqlite3.OperationalError("injected commit failure")

        def __getattr__(self, name: str):
            return getattr(self.connection, name)

    monkeypatch.setattr(
        pool,
        "_create_connection",
        lambda: CommitFailingConnection(original_create()),
    )
    published: list[list[dict[str, object]]] = []

    with (
        pytest.raises(sqlite3.OperationalError, match="injected commit failure"),
        repository.unit_of_work(on_commit=lambda rows: published.append(rows)) as uow,
    ):
        uow.accept_command(
            session_id="session-1",
            frame_id="frame-1",
            operation_id="operation-1",
            idempotency_key="idempotency-1",
            operation_type="runtime.start_turn",
            payload={"prompt": "inspect"},
            session_status="running",
            public_event={
                "event_type": "turn.started",
                "message": "Turn started",
                "payload": {"summary": "started"},
            },
        )

    assert published == []
    assert sessions.get_session("session-1")["status"] == "idle"
    assert repository.get_operation("session-1", "operation-1") is None
    assert repository.list_journal("session-1") == []
    assert repository.list_public_outbox("session-1") == []


def test_connection_aware_runtime_path_does_not_call_legacy_repository_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repository, _ = _repository(tmp_path)
    legacy_write_called = False

    def fail_legacy_write(*_args, **_kwargs):
        nonlocal legacy_write_called
        legacy_write_called = True
        raise AssertionError("legacy repository write was used")

    monkeypatch.setattr(
        "agent_session.repository.AgentSessionRepository.update_session", fail_legacy_write
    )
    _write(repository)
    assert legacy_write_called is False


def test_broadcaster_publishes_only_claimed_outbox_without_creating_legacy_event() -> None:
    published: list[dict[str, object]] = []

    class Bus:
        def notify(self, session_id: str, event: dict[str, object]) -> None:
            assert session_id == "session-1"
            published.append(event)

    class LegacyRepository:
        def add_event(self, *_args, **_kwargs):
            raise AssertionError("runtime outbox publication must not add a legacy event")

    broadcaster = EventBroadcastService(
        SimpleNamespace(_event_bus=Bus(), repository=LegacyRepository())
    )
    outbox = {
        "id": "outbox-1",
        "session_id": "session-1",
        "sequence": 2,
        "projection_sequence": 2,
        "event_type": "approval.pending",
        "message": "Approval required",
        "payload": {"summary": "safe"},
        "created_at": "2026-08-02T04:00:00.000000Z",
        "status": "leased",
    }

    event = broadcaster.publish_committed_runtime_outbox(outbox)

    assert event["committed"] is True
    assert event["id"] == "outbox-1"
    assert published == [event]
    with pytest.raises(ValueError, match="leased"):
        broadcaster.publish_committed_runtime_outbox({**outbox, "status": "pending"})


def test_broadcaster_drain_uses_outbox_lease_and_marks_delivery(tmp_path: Path) -> None:
    _, repository, _ = _repository(tmp_path)
    _write(repository)
    published: list[dict[str, object]] = []

    class Bus:
        def notify(self, _session_id: str, event: dict[str, object]) -> None:
            published.append(event)

    broadcaster = EventBroadcastService(SimpleNamespace(_event_bus=Bus()))

    assert (
        broadcaster.drain_committed_runtime_outbox(
            repository, consumer_id="consumer-1", session_id="session-1"
        )
        == 1
    )
    assert len(published) == 1
    assert repository.list_public_outbox("session-1", statuses={"delivered"})
    assert (
        broadcaster.drain_committed_runtime_outbox(
            repository, consumer_id="consumer-2", session_id="session-1"
        )
        == 0
    )
