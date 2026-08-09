from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from agent_runtime.contracts import (
    PiSessionStateEvent,
    PlatformSessionState,
    RuntimeCapabilities,
    RuntimeIdentity,
)
from agent_runtime.pi_provider import PiRuntimeProvider
from agent_runtime.protocol import SessionStateFrame, SessionStatePayload
from agent_runtime.repository import AgentRuntimeRepository, RuntimeSequenceConflict
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository


def _repository(tmp_path: Path) -> AgentRuntimeRepository:
    db_path = str(tmp_path / "pi-session-tree.db")
    AgentSessionRepository(db_path).create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "running",
            "title": "Pi session tree",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        }
    )
    return AgentRuntimeRepository(db_path)


def _state() -> dict[str, object]:
    return {
        "contract_kind": "event",
        "schema_version": "platform.session-state.v1",
        "session_id": "session-1",
        "operation_id": "operation-1",
        "turn_id": "turn-1",
        "leaf_id": "entry-2",
        "entries": [
            {
                "id": "entry-1",
                "parentId": None,
                "type": "message",
                "timestamp": "2026-08-09T00:00:00.000Z",
                "message": {
                    "role": "user",
                    "content": "inspect",
                    "details": {
                        "authorization": "Bearer should-not-persist",
                        "path": "C:\\Users\\JHJ\\private.txt",
                    },
                },
            },
            {
                "id": "entry-2",
                "parentId": "entry-1",
                "type": "compaction",
                "timestamp": "2026-08-09T00:00:01.000Z",
                "summary": {
                    "result_ref": {
                        "ref_id": "pi-summary-1",
                        "artifact_kind": "snapshot",
                        "byte_length": 70000,
                        "content_type": "text/plain",
                        "digest_sha256": "a" * 64,
                    }
                },
                "firstKeptEntryId": "entry-1",
                "tokensBefore": 123,
            },
        ],
        "branch": [
            {
                "id": "entry-1",
                "parentId": None,
                "type": "message",
                "timestamp": "2026-08-09T00:00:00.000Z",
                "message": {
                    "role": "user",
                    "content": "inspect",
                    "details": {
                        "authorization": "Bearer should-not-persist",
                        "path": "C:\\Users\\JHJ\\private.txt",
                    },
                },
            },
            {
                "id": "entry-2",
                "parentId": "entry-1",
                "type": "compaction",
                "timestamp": "2026-08-09T00:00:01.000Z",
                "summary": {
                    "result_ref": {
                        "ref_id": "pi-summary-1",
                        "artifact_kind": "snapshot",
                        "byte_length": 70000,
                        "content_type": "text/plain",
                        "digest_sha256": "a" * 64,
                    }
                },
                "firstKeptEntryId": "entry-1",
                "tokensBefore": 123,
            },
        ],
        "tree": [
            {
                "entry": {"id": "entry-1", "parentId": None, "type": "message"},
                "children": [
                    {
                        "entry": {"id": "entry-2", "parentId": "entry-1", "type": "compaction"},
                        "children": [],
                    }
                ],
            }
        ],
        "model": {"provider": "python-provider", "modelId": "persisted-model"},
        "thinking_level": "medium",
        "resource_manifest_digest": "b" * 64,
        "tools": [],
    }


def _provider(tmp_path: Path) -> tuple[AgentRuntimeRepository, WorkerRegistry, PiRuntimeProvider]:
    db_path = str(tmp_path / "pi-provider-session-tree.db")
    AgentSessionRepository(db_path).create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi session tree provider",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        }
    )
    repository = AgentRuntimeRepository(db_path)
    registry = WorkerRegistry(repository=repository)
    grant = registry.bootstrap(
        identity=RuntimeIdentity(
            runtime_name="pi",
            runtime_version="0.83.0",
            instance_id="runtime-1",
            process_binding_id="process-1",
        ),
        capabilities=RuntimeCapabilities(),
    )
    registry.register(
        identity=grant.identity,
        capabilities=grant.capabilities,
        token=grant.token.reveal(),
        connection_id="connection-1",
    )
    return repository, registry, PiRuntimeProvider(registry=registry, repository=repository)


def _safe_state() -> dict[str, object]:
    value = _state()
    entries = list(value["entries"])
    first = dict(entries[0])
    message = dict(first["message"])
    message.pop("details", None)
    first["message"] = message
    safe_entries = [first, entries[1]]
    value["entries"] = safe_entries
    value["branch"] = safe_entries
    return value


def test_pi_session_state_is_atomically_snapshotted_and_idempotent(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    state = _state()

    first = repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-state-1",
        operation_id="operation-1",
        phase="before_compaction",
        native_event="compaction_start",
        state=state,
    )

    assert first.duplicate is False
    assert len(repository.list_journal("session-1")) == 1
    snapshots = repository.list_snapshots("session-1")
    assert len(snapshots) == 1
    recovered = repository.recover_session_state("session-1")
    assert recovered["pi_session"]["leaf_id"] == "entry-2"
    assert recovered["pi_session"]["thinking_level"] == "medium"

    duplicate = repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-state-1",
        operation_id="operation-1",
        phase="before_compaction",
        native_event="compaction_start",
        state=state,
    )
    assert duplicate.duplicate is True
    assert len(repository.list_journal("session-1")) == 1
    assert len(repository.list_snapshots("session-1")) == 1

    with sqlite3.connect(repository.db_path) as connection:
        raw = " ".join(
            str(row[0])
            for row in connection.execute(
                "SELECT payload_json FROM agent_runtime_journal"
            ).fetchall()
        )
    assert "should-not-persist" not in raw
    assert "C:\\Users\\JHJ\\private.txt" not in raw


def test_pi_session_state_conflict_and_gap_fail_closed(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    state = _state()
    repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-state-1",
        operation_id="operation-1",
        phase="journal",
        native_event="entry_appended",
        state=state,
    )

    try:
        repository.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-1",
            operation_id="operation-1",
            phase="journal",
            native_event="entry_appended",
            state={**state, "leaf_id": "different"},
        )
    except ValueError as error:
        assert "frame_id" in str(error)
    else:
        raise AssertionError("conflicting duplicate session-state frame was accepted")

    with pytest.raises(RuntimeSequenceConflict, match="sequence"):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id="pi-state-gap",
            operation_id="operation-1",
            event_type="runtime.pi.session_state",
            sequence=2,
            payload={
                "phase": "journal",
                "native_event": "entry_appended",
                "session_state": _safe_state(),
            },
        )

    with pytest.raises(ValueError, match="Pi session-state native event"):
        repository.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-unknown",
            operation_id="operation-1",
            phase="journal",
            native_event="unknown_mutation",
            state=state,
        )
    assert len(repository.list_journal("session-1")) == 1


def test_pi_session_state_snapshot_failure_rolls_back_journal_and_snapshot(tmp_path: Path) -> None:
    repository = _repository(tmp_path)

    def fail_after_snapshot(step: str) -> None:
        if step == "snapshot":
            raise RuntimeError("injected after snapshot")

    with pytest.raises(RuntimeError, match="after snapshot"), repository.unit_of_work(
        failure_injector=fail_after_snapshot
    ) as uow:
        uow.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-atomic-failure",
            operation_id="operation-1",
            phase="compacted",
            native_event="compaction_end",
            state=_state(),
        )

    assert repository.list_journal("session-1") == []
    assert repository.list_snapshots("session-1") == []


@pytest.mark.asyncio
async def test_pi_provider_persists_real_session_state_frame_once(tmp_path: Path) -> None:
    repository, registry, provider = _provider(tmp_path)
    handle = await provider.start_turn("session-1", "Continue the Pi turn.")
    registry.require("runtime-1").connection.pop_outbound(0.1)
    wire_state = _safe_state()
    wire_state["entries"] = [
        {
            **(wire_state["entries"])[0],
            "message": {
                "role": "user",
                "content": "inspect",
                "details": {"source": "platform"},
            },
        },
        (wire_state["entries"])[1],
    ]
    wire_state["branch"] = wire_state["entries"]
    state = PlatformSessionState.model_validate(wire_state | {
        "operation_id": handle.operation_id,
        "turn_id": handle.turn_id,
    })
    event = PiSessionStateEvent(
        session_id="session-1",
        operation_id=handle.operation_id,
        phase="compacted",
        native_event="compaction_end",
        state_digest="c" * 64,
        state=state,
    )
    frame = SessionStateFrame(
        frame_id="pi-session-state-frame-1",
        correlation_id=handle.turn_id,
        session_id="session-1",
        operation_id=handle.operation_id,
        sequence=1,
        sent_at="2026-08-09T00:00:00Z",
        payload=SessionStatePayload(session_state=event),
    )

    await provider.handle_frame(frame, runtime_instance_id="runtime-1")
    await provider.handle_frame(frame, runtime_instance_id="runtime-1")

    journal = repository.list_journal("session-1")
    session_events = [item for item in journal if item["event_type"] == "runtime.pi.session_state"]
    assert len(session_events) == 1
    assert repository.recover_session_state("session-1")["pi_session"]["leaf_id"] == "entry-2"
