from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from agent_runtime.repository import (
    AgentRuntimeRepository,
    RuntimeIdentityConflict,
    RuntimeOutboxConflict,
    RuntimeSequenceConflict,
)
from agent_session.repository import AgentSessionRepository

from core.storage import run_schema_migrations


def _repositories(tmp_path: Path) -> tuple[AgentSessionRepository, AgentRuntimeRepository, str]:
    db_path = str(tmp_path / "agent-runtime.db")
    sessions = AgentSessionRepository(db_path)
    session = sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi runtime",
            "metadata": {},
        }
    )
    assert session["id"] == "session-1"
    return sessions, AgentRuntimeRepository(db_path), db_path


def _public_event() -> dict[str, object]:
    return {
        "event_type": "turn.accepted",
        "message": "Turn accepted",
        "payload": {
            "summary": "Inspect C:/Users/private/project",
            "token": "must-not-be-persisted",
            "nested": {"authorization": "Bearer must-not-be-persisted"},
        },
    }


def test_task_2_migration_is_017_idempotent_and_constrained(tmp_path: Path) -> None:
    db_path = str(tmp_path / "migration.db")
    first = run_schema_migrations(db_path)
    second = run_schema_migrations(db_path)

    assert first["failed"] == []
    assert second["failed"] == []
    assert second["applied"] == 0

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        versions = {
            row[0] for row in conn.execute("SELECT version FROM migration_runs WHERE status = 'ok'")
        }
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_runtime_journal)")}
        outbox_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(agent_runtime_public_outbox)")
        }
        foreign_keys = conn.execute("PRAGMA foreign_key_list(agent_runtime_journal)").fetchall()

    assert "017" in versions
    assert {
        "agent_runtime_bindings",
        "agent_runtime_operations",
        "agent_runtime_journal",
        "agent_runtime_model_requests",
        "agent_runtime_queue",
        "agent_runtime_invocations",
        "agent_runtime_approvals",
        "agent_runtime_workbench_projection",
        "agent_runtime_public_outbox",
        "agent_runtime_snapshots",
    } <= tables
    assert {"session_id", "sequence", "frame_id", "payload_digest"} <= columns
    assert "payload_digest" in outbox_columns
    assert any(row[2] == "agent_sessions" for row in foreign_keys)


def test_same_command_identity_is_idempotent_but_payload_conflict_fails_closed(
    tmp_path: Path,
) -> None:
    _, repository, _ = _repositories(tmp_path)

    first = repository.accept_command(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        idempotency_key="idempotency-1",
        operation_type="runtime.start_turn",
        payload={"prompt": "inspect"},
        session_status="running",
        public_event=_public_event(),
    )
    replay = repository.accept_command(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        idempotency_key="idempotency-1",
        operation_type="runtime.start_turn",
        payload={"prompt": "inspect"},
        session_status="running",
        public_event=_public_event(),
    )

    assert first.operation["operation_id"] == replay.operation["operation_id"]
    assert first.journal["sequence"] == replay.journal["sequence"]
    assert replay.duplicate is True
    assert len(repository.list_journal("session-1")) == 1
    assert len(repository.list_public_outbox("session-1")) == 1

    with pytest.raises(RuntimeIdentityConflict):
        repository.accept_command(
            session_id="session-1",
            frame_id="frame-1",
            operation_id="operation-1",
            idempotency_key="idempotency-1",
            operation_type="runtime.start_turn",
            payload={"prompt": "different"},
            session_status="running",
            public_event=_public_event(),
        )

    with pytest.raises(RuntimeIdentityConflict):
        repository.accept_command(
            session_id="session-1",
            frame_id="frame-2",
            operation_id="operation-2",
            idempotency_key="idempotency-1",
            operation_type="runtime.start_turn",
            payload={"prompt": "different"},
            public_event=_public_event(),
        )


def test_journal_sequence_is_gap_free_and_explicit_sequence_is_checked(tmp_path: Path) -> None:
    _, repository, _ = _repositories(tmp_path)

    repository.append_runtime_event(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        event_type="turn.started",
        payload={"turn_id": "turn-1"},
        sequence=0,
    )
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="frame-2",
        operation_id="operation-1",
        event_type="turn.completed",
        payload={"turn_id": "turn-1"},
        sequence=1,
    )

    with pytest.raises(RuntimeSequenceConflict):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id="frame-3",
            operation_id="operation-1",
            event_type="gap",
            payload={},
            sequence=3,
        )
    with pytest.raises(RuntimeSequenceConflict):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id="frame-1",
            operation_id="operation-1",
            event_type="turn.started",
            payload={"turn_id": "turn-1"},
            sequence=1,
        )
    assert [row["sequence"] for row in repository.list_journal("session-1")] == [0, 1]


def test_duplicate_runtime_frame_rejects_changed_side_effect_facts(tmp_path: Path) -> None:
    _, repository, _ = _repositories(tmp_path)
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        event_type="turn.started",
        payload={"turn_id": "turn-1"},
        session_status="running",
        workbench_projection={"status": "running"},
        public_event={
            "event_type": "turn.started",
            "message": "Turn started",
            "payload": {"summary": "started"},
        },
    )

    with pytest.raises(RuntimeIdentityConflict):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id="frame-1",
            operation_id="operation-1",
            event_type="turn.started",
            payload={"turn_id": "turn-1"},
            session_status="completed",
            workbench_projection={"status": "completed"},
            public_event={
                "event_type": "turn.completed",
                "message": "Turn completed",
                "payload": {"summary": "completed"},
            },
        )

    assert len(repository.list_journal("session-1")) == 1
    assert len(repository.list_public_outbox("session-1")) == 1


def test_public_payload_is_redacted_and_outbox_delivery_is_leased_once(tmp_path: Path) -> None:
    _, repository, _ = _repositories(tmp_path)
    repository.accept_command(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        idempotency_key="idempotency-1",
        operation_type="runtime.start_turn",
        payload={"prompt": "inspect"},
        public_event=_public_event(),
    )

    outbox = repository.list_public_outbox("session-1")
    assert len(outbox) == 1
    dumped = str(outbox[0]["payload"])
    assert "must-not-be-persisted" not in dumped
    assert "C:/Users/private" not in dumped
    assert "[REDACTED_PATH]" in dumped

    claimed = repository.claim_public_outbox(
        session_id="session-1",
        consumer_id="consumer-1",
        lease_seconds=60,
    )
    assert len(claimed) == 1
    assert claimed[0]["attempts"] == 1
    assert (
        repository.claim_public_outbox(
            session_id="session-1",
            consumer_id="consumer-2",
            lease_seconds=60,
        )
        == []
    )
    assert (
        repository.mark_public_outbox_delivered(claimed[0]["id"], consumer_id="consumer-1") is True
    )
    assert (
        repository.mark_public_outbox_delivered(claimed[0]["id"], consumer_id="consumer-1") is False
    )
    assert (
        repository.claim_public_outbox(
            session_id="session-1",
            consumer_id="consumer-2",
            lease_seconds=60,
        )
        == []
    )


def test_corrupt_outbox_payload_is_not_claimed_or_broadcastable(tmp_path: Path) -> None:
    _, repository, db_path = _repositories(tmp_path)
    repository.accept_command(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        idempotency_key="idempotency-1",
        operation_type="runtime.start_turn",
        payload={"prompt": "inspect"},
        public_event=_public_event(),
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE agent_runtime_public_outbox SET payload_json = ?",
            ('{"summary":"tampered"}',),
        )

    with pytest.raises(RuntimeOutboxConflict, match="digest mismatch"):
        repository.claim_public_outbox(consumer_id="consumer-1", session_id="session-1")

    with sqlite3.connect(db_path) as conn:
        status = conn.execute(
            "SELECT status FROM agent_runtime_public_outbox"
        ).fetchone()[0]
    assert status == "pending"


def test_two_repository_instances_compete_on_one_sqlite_authority(tmp_path: Path) -> None:
    _, first_repository, db_path = _repositories(tmp_path)
    second_repository = AgentRuntimeRepository(db_path)

    def accept(repository: AgentRuntimeRepository):
        return repository.accept_command(
            session_id="session-1",
            frame_id="same-frame",
            operation_id="same-operation",
            idempotency_key="same-idempotency",
            operation_type="runtime.start_turn",
            payload={"prompt": "one accepted command"},
            public_event={
                "event_type": "turn.accepted",
                "message": "accepted",
                "payload": {"summary": "accepted"},
            },
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(accept, (first_repository, second_repository)))

    assert {result.journal["sequence"] for result in results} == {0}
    assert sum(not result.duplicate for result in results) == 1
    assert len(first_repository.list_journal("session-1")) == 1
    assert len(first_repository.list_public_outbox("session-1")) == 1
