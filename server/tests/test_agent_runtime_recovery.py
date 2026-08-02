from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from agent_runtime.reducer import (
    ReducerConflict,
    classify_recovery,
    initial_runtime_state,
    reduce_event,
    replay_events,
    state_digest,
)
from agent_runtime.repository import AgentRuntimeRepository, RuntimeSnapshotConflict
from agent_session.repository import AgentSessionRepository

from core.db_manager import get_db_pool


def _event(
    sequence: int,
    event_type: str,
    payload: dict[str, object],
    event_id: str | None = None,
) -> dict[str, object]:
    return {
        "event_id": event_id or f"event-{sequence}",
        "frame_id": event_id or f"frame-{sequence}",
        "session_id": "session-1",
        "operation_id": "operation-1",
        "sequence": sequence,
        "event_type": event_type,
        "payload": payload,
    }


def _events() -> list[dict[str, object]]:
    return [
        _event(0, "turn.started", {"turn_id": "turn-1"}),
        _event(
            1,
            "assistant.message_stored",
            {"message_id": "message-1", "content": "I found the file."},
        ),
        _event(
            2,
            "invocation.requested",
            {
                "invocation_id": "invocation-1",
                "canonical_tool_name": "workspace.read_file",
                "retry_safe": True,
            },
        ),
        _event(
            3,
            "provider.stream_interrupted",
            {"reason": "connection_lost"},
        ),
        _event(4, "turn.completed", {"turn_id": "turn-1"}),
    ]


def test_reducer_is_strict_about_sequences_and_exact_duplicates_are_harmless() -> None:
    state = initial_runtime_state("session-1")
    first = _event(0, "turn.started", {"turn_id": "turn-1"})
    state = reduce_event(state, first)
    assert reduce_event(state, first) == state

    with pytest.raises(ReducerConflict, match="conflict"):
        reduce_event(
            state,
            _event(0, "turn.started", {"turn_id": "different"}, event_id="other"),
        )
    with pytest.raises(ReducerConflict, match="gap"):
        reduce_event(state, _event(2, "turn.completed", {"turn_id": "turn-1"}))


def test_full_replay_equals_snapshot_plus_tail_replay() -> None:
    events = _events()
    full = replay_events(events, session_id="session-1")
    prefix = replay_events(events[:3], session_id="session-1")
    tail = replay_events(events[3:], initial_state=prefix, session_id="session-1")

    assert full == tail
    assert state_digest(full) == state_digest(tail)
    assert full["sequence"] == 4
    assert full["recovery"]["provider_stream"] == "interrupted"
    assert full["assistant_messages"] == ["message-1"]


def test_recovery_classification_records_all_required_restart_semantics() -> None:
    assert classify_recovery(provider_stream_interrupted=True)["classification"] == "interrupted"
    assert classify_recovery(assistant_message_stored=True)["classification"] == "can_continue"
    assert (
        classify_recovery(
            invocation_id="read-1", invocation_kind="read_only", invocation_outcome="unknown"
        )["classification"]
        == "bounded_retry_candidate"
    )
    assert (
        classify_recovery(
            invocation_id="write-1", invocation_kind="mutating", invocation_outcome="unknown"
        )["classification"]
        == "needs_manual_review"
    )
    assert (
        classify_recovery(invocation_id="approval-1", pending_approval=True)["classification"]
        == "resume_same_invocation"
    )
    assert (
        classify_recovery(steering_id="steer-1", steering_state="accepted_not_consumed")[
            "classification"
        ]
        == "resume_steering"
    )
    assert (
        classify_recovery(steering_id="steer-1", steering_state="consumed")["classification"]
        == "no_replay"
    )


def test_repository_discards_corrupt_latest_snapshot_and_replays_tail(tmp_path: Path) -> None:
    db_path = str(tmp_path / "recovery.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {"id": "session-1", "agent_id": "build", "status": "running", "title": "Recovery"}
    )
    repository = AgentRuntimeRepository(db_path)
    events = _events()
    for event in events:
        repository.append_runtime_event(
            session_id="session-1",
            frame_id=str(event["frame_id"]),
            operation_id="operation-1",
            event_type=str(event["event_type"]),
            payload=dict(event["payload"]),
            sequence=int(event["sequence"]),
        )

    prefix = replay_events(events[:2], session_id="session-1")
    repository.save_snapshot(
        session_id="session-1",
        snapshot_id="snapshot-valid",
        sequence=1,
        state=prefix,
    )
    latest = replay_events(events[:4], session_id="session-1")
    repository.save_snapshot(
        session_id="session-1",
        snapshot_id="snapshot-corrupt",
        sequence=3,
        state=latest,
    )
    pool = get_db_pool(db_path)
    with pool.get_connection() as conn:
        conn.execute(
            "UPDATE agent_runtime_snapshots SET state_digest = ? WHERE snapshot_id = ?",
            ("0" * 64, "snapshot-corrupt"),
        )

    recovered = repository.recover_session_state("session-1")
    expected = replay_events(events, session_id="session-1")
    assert recovered == expected
    assert recovered["sequence"] == 4
    assert recovered["recovery"]["provider_stream"] == "interrupted"

    with sqlite3.connect(db_path) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM agent_runtime_snapshots WHERE snapshot_id = 'snapshot-valid'"
            ).fetchone()[0]
            == 1
        )


def test_snapshot_preserves_internal_state_and_must_match_journal_prefix(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "snapshot-authority.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {"id": "session-1", "agent_id": "build", "status": "running", "title": "Snapshot"}
    )
    repository = AgentRuntimeRepository(db_path)
    event = _event(
        0,
        "queue.accepted",
        {
            "queue_entry_id": "queue-1",
            "kind": "steering",
            "text": "Explain Authorization: Bearer syntax in C:/workspace/readme.md",
        },
    )
    repository.append_runtime_event(
        session_id="session-1",
        frame_id=str(event["frame_id"]),
        operation_id="operation-1",
        event_type=str(event["event_type"]),
        payload=dict(event["payload"]),
        sequence=0,
    )
    state = replay_events([event], session_id="session-1")

    saved = repository.save_snapshot(
        session_id="session-1",
        snapshot_id="snapshot-valid",
        sequence=0,
        state=state,
    )
    assert saved["state"] == state

    altered = dict(state)
    altered["queue"] = {
        "queue-1": {"kind": "steering", "state": "accepted", "text": "different"}
    }
    with pytest.raises(RuntimeSnapshotConflict, match="authoritative journal prefix"):
        repository.save_snapshot(
            session_id="session-1",
            snapshot_id="snapshot-invalid",
            sequence=0,
            state=altered,
        )
