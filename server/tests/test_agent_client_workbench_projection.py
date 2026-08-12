from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from agent_runtime.client_gateway import AgentClientGateway, DefaultAgentClientDispatcher
from agent_runtime.client_protocol import (
    ClientCommandFrame,
    ClientProtocolError,
    decode_client_frame,
)
from agent_runtime.repository import (
    AgentRuntimeRepository,
    canonical_json,
    payload_digest,
    sanitize_public_payload,
)
from agent_session.repository import AgentSessionRepository


def _repository(tmp_path: Path) -> AgentRuntimeRepository:
    db_path = str(tmp_path / "workbench-projection.db")
    AgentSessionRepository(db_path).create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Projection contract",
            "metadata": {"workspace": {"id": "workspace-1"}},
        }
    )
    return AgentRuntimeRepository(db_path)


def test_public_projection_is_versioned_exact_and_fail_closed() -> None:
    from agent_runtime.workbench_projection import (  # noqa: PLC0415 - TDD contract
        WORKBENCH_PROJECTION_SCHEMA_VERSION,
        WorkbenchProjectionError,
        normalize_workbench_projection,
    )

    projection = normalize_workbench_projection({"status": "running"})

    assert projection["schema_version"] == WORKBENCH_PROJECTION_SCHEMA_VERSION
    assert projection["pending_approval"] is None
    assert projection["queues"] == {"steering": [], "follow_up": []}
    assert projection["session_tree"]["availability"] == "unavailable"
    assert projection["compaction"]["availability"] == "unavailable"
    assert projection["goal"]["availability"] == "unavailable"
    assert projection["context"]["availability"] == "unavailable"
    assert projection["provenance"]["availability"] == "unavailable"

    with pytest.raises(WorkbenchProjectionError):
        normalize_workbench_projection({"status": "running", "future": True})
    with pytest.raises(WorkbenchProjectionError):
        normalize_workbench_projection({"status": "invented"})


def test_permission_snapshot_and_outbox_share_real_part_id_without_private_correlators(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    repository.accept_command(
        session_id="session-1",
        frame_id="start-frame",
        operation_id="operation-1",
        idempotency_key="start-idempotency",
        operation_type="runtime.start_turn",
        payload={"prompt": "write"},
        session_status="running",
        invocation={
            "invocation_id": "invocation-1",
            "tool_call_id": "call-1",
            "turn_id": "turn-1",
            "canonical_tool_name": "workspace.write_file",
            "arguments": {"path": "private.txt"},
            "idempotency_key": "invoke-idempotency",
            "status": "requested",
        },
        public_event={"event_type": "turn.started", "message": "started", "payload": {}},
    )

    with repository.unit_of_work() as uow:
        write, part = uow.suspend_tool_approval(
            session_id="session-1",
            frame_id="approval-frame",
            operation_id="operation-1",
            invocation_id="invocation-1",
            approval={
                "approval_id": "approval-private-1",
                "invocation_id": "invocation-1",
                "tool_call_id": "call-1",
                "operation_id": "operation-1",
                "session_id": "session-1",
                "decision": "pending",
                "canonical_tool_name": "workspace.write_file",
            },
            title="Confirm write",
            content="Paused before dispatch.",
            public_event={
                "event_type": "permission_asked",
                "message": "Approval required",
                "payload": {"runtime": "pi"},
            },
        )

    snapshot = repository.get_workbench_projection("session-1")
    assert snapshot is not None
    pending = snapshot["state"]["pending_approval"]
    assert pending == {
        "part_id": part["id"],
        "allowed_decisions": ["approve", "reject"],
        "tool": {"name": "workspace.write_file", "summary": "Approval required"},
    }
    assert write.outbox is not None
    assert write.outbox["payload"] == {"pending_approval": pending}
    assert "approval_id" not in json.dumps(write.outbox)
    assert "invocation_id" not in json.dumps(write.outbox)
    assert str(part["id"]).startswith("agp_")

    class NoopDispatcher:
        async def dispatch(self, **_kwargs: object) -> dict[str, object]:
            return {}

    gateway = AgentClientGateway(repository, NoopDispatcher())
    first = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-1"}
    )
    assert gateway.snapshot(first).payload.state["pending_approval"] == pending
    reconnected = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-2"}
    )
    assert gateway.snapshot(reconnected).payload.state["pending_approval"] == pending


def test_snapshot_projection_wire_rejects_unknown_fields_and_versions() -> None:
    from agent_runtime.workbench_projection import normalize_workbench_projection  # noqa: PLC0415

    frame = {
        "schema_version": "agent.client.v2",
        "type": "server.snapshot",
        "frame_id": "snapshot-1",
        "generation": "generation-1",
        "session_id": "session-1",
        "workspace_id": "workspace-1",
        "sent_at": "2026-08-12T01:00:00Z",
        "payload": {
            "sequence": 0,
            "projection_schema_version": "agent.pi.workbench.projection.v2",
            "state": normalize_workbench_projection({"status": "running"}, sequence=0),
            "state_digest": "a" * 64,
        },
    }
    decode_client_frame(json.dumps(frame).encode())
    frame["payload"]["state"]["unknown"] = True
    with pytest.raises(ClientProtocolError):
        decode_client_frame(json.dumps(frame).encode())
    frame["payload"]["state"].pop("unknown")
    frame["payload"]["projection_schema_version"] = "agent.pi.workbench.projection.v1"
    with pytest.raises(ClientProtocolError):
        decode_client_frame(json.dumps(frame).encode())
    frame["payload"]["projection_schema_version"] = "agent.pi.workbench.projection.v2"
    frame["payload"]["state"]["timeline"]["cursor"] = 1
    with pytest.raises(ClientProtocolError):
        decode_client_frame(json.dumps(frame).encode())


def test_legacy_projection_upgrades_from_authoritative_public_facts_with_bounded_timeline(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    for sequence in range(3):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id=f"legacy-frame-{sequence}",
            operation_id="legacy-operation",
            event_type="turn.progress",
            payload={"sequence": sequence},
            workbench_projection={"status": "running"},
            public_event={
                "event_type": "turn.progress",
                "message": f"event-{sequence}",
                "payload": {"hidden_reasoning": "must-not-leak", "path": r"C:\\private\\file.txt"},
            },
        )
    sessions = AgentSessionRepository(repository.db_path)
    part = sessions.add_part(
        "session-1",
        "permission",
        status="pending",
        title="Confirm",
        content="Paused",
        payload={"runtime": "pi", "tool": "workspace.write_file", "approval_id": "private"},
    )
    legacy_state = {
        "status": "waiting_approval",
        "last_event_type": "turn.progress",
        "payload": {"runtime_token": "private", "path": r"\\server\\share\\private"},
    }
    with sqlite3.connect(repository.db_path) as conn:
        conn.execute("UPDATE agent_sessions SET status = 'waiting_approval' WHERE id = 'session-1'")
        conn.execute(
            """
            UPDATE agent_runtime_workbench_projection
            SET schema_version = 'agent.pi.workbench.projection.v1', state_json = ?, state_digest = ?
            WHERE session_id = 'session-1'
            """,
            (canonical_json(legacy_state), payload_digest(legacy_state)),
        )

    class NoopDispatcher:
        async def dispatch(self, **_kwargs: object) -> dict[str, object]:
            return {}

    gateway = AgentClientGateway(repository, NoopDispatcher())
    connection = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-1"}
    )
    snapshot = gateway.snapshot(connection)

    assert snapshot.payload.state["pending_approval"]["part_id"] == part["id"]
    assert [item["sequence"] for item in snapshot.payload.state["timeline"]["items"]] == [0, 1, 2]
    assert snapshot.payload.state["timeline"]["truncated"] is False
    assert "runtime_token" not in json.dumps(snapshot.payload.state)
    assert "private" not in json.dumps(snapshot.payload.state)
    upgraded = repository.get_workbench_projection("session-1")
    assert upgraded is not None
    assert upgraded["schema_version"] == "agent.pi.workbench.projection.v2"
    assert upgraded["state_digest"] == snapshot.payload.state_digest

    reconnected = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-2"}
    )
    second_snapshot = gateway.snapshot(reconnected)
    assert second_snapshot.payload.state == snapshot.payload.state
    assert second_snapshot.payload.state_digest == snapshot.payload.state_digest
    from agent_runtime.client_protocol import ClientAckFrame  # noqa: PLC0415 - gateway ACK contract

    gateway.acknowledge(
        reconnected,
        ClientAckFrame.model_validate(
            {
                "schema_version": "agent.client.v2", "type": "client.ack", "frame_id": "legacy-ack",
                "generation": "generation-2", "session_id": "session-1", "workspace_id": "workspace-1",
                "sent_at": "2026-08-12T01:00:00Z",
                "payload": {"through_sequence": 2, "projection_digest": second_snapshot.payload.state_digest},
            }
        ),
    )

    repository.append_runtime_event(
        session_id="session-1",
        frame_id="post-upgrade-frame",
        operation_id="legacy-operation",
        event_type="turn.progress",
        payload={"sequence": 3},
        workbench_projection={"status": "waiting_approval"},
        public_event={"event_type": "turn.progress", "message": "event-3", "payload": {}},
    )
    batch = gateway.event_batch(reconnected, after_sequence=second_snapshot.payload.sequence)
    assert batch is not None
    assert [event.sequence for event in batch.payload.events] == [3]


@pytest.mark.parametrize(
    "absolute_path",
    [r"C:\private\file.txt", "C:/private/file.txt", "\\\\server\\share\\private.txt", "/home/user/private.txt"],
)
def test_timeline_public_sanitizer_redacts_absolute_paths_but_preserves_relative_display(
    absolute_path: str,
) -> None:
    sanitized = sanitize_public_payload(
        {"path": absolute_path, "relative_path": "src/agent/protocol.ts", "message": "show src/agent/protocol.ts"}
    )

    assert absolute_path not in json.dumps(sanitized)
    assert "[REDACTED_PATH]" in json.dumps(sanitized)
    assert sanitized["relative_path"] == "src/agent/protocol.ts"
    assert sanitized["message"] == "show src/agent/protocol.ts"


def test_snapshot_timeline_is_deterministically_bounded_by_items_and_utf8_bytes(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    for sequence in range(35):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id=f"timeline-bound-{sequence}",
            operation_id="timeline-bound-operation",
            event_type="turn.progress",
            payload={"sequence": sequence},
            workbench_projection={"status": "running"},
            public_event={"event_type": "turn.progress", "message": "界" * 4_000, "payload": {}},
        )

    class NoopDispatcher:
        async def dispatch(self, **_kwargs: object) -> dict[str, object]:
            return {}

    gateway = AgentClientGateway(repository, NoopDispatcher())
    connection = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-1"}
    )
    snapshot = gateway.snapshot(connection)
    timeline = snapshot.payload.state["timeline"]

    assert len(timeline["items"]) == 32
    assert timeline["before_sequence"] == 2
    assert timeline["truncated"] is True
    assert [item["sequence"] for item in timeline["items"]] == list(range(3, 35))
    assert all(len(item["message"].encode("utf-8")) <= 10_000 for item in timeline["items"])


@pytest.mark.asyncio
async def test_approval_command_uses_public_part_id_and_rejects_cross_session_part(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    sessions = AgentSessionRepository(repository.db_path)
    sessions.create_session(
        {"id": "session-2", "agent_id": "build", "status": "idle", "title": "Other", "metadata": {}}
    )
    part = sessions.add_part(
        "session-1", "permission", status="pending", title="Confirm", content="Paused", payload={"runtime": "pi"}
    )

    class Provider:
        def __init__(self) -> None:
            self.calls: list[tuple[str, bool]] = []

        async def resolve_approval(self, part_id: str, *, approved: bool) -> dict[str, object]:
            self.calls.append((part_id, approved))
            return {"part_id": part_id, "status": "approved"}

    class Service:
        repository = sessions
        pi_runtime_provider = Provider()

    gateway = AgentClientGateway(repository, DefaultAgentClientDispatcher(Service()))

    def command(session_id: str, command_id: str, generation: str = "generation-1") -> ClientCommandFrame:
        return ClientCommandFrame.model_validate(
            {
                "schema_version": "agent.client.v2", "type": "client.command",
                "frame_id": f"frame-{command_id}", "generation": generation,
                "session_id": session_id, "workspace_id": "workspace-1", "sent_at": "2026-08-12T01:00:00Z",
                "payload": {
                    "command_id": command_id, "idempotency_key": f"idem-{command_id}",
                    "kind": "approval", "data": {"part_id": part["id"], "approved": True},
                },
            }
        )

    connection = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-1"}
    )
    accepted = await gateway.process_command(connection, command("session-1", "approve-1"))
    assert accepted.payload.state == "completed"
    assert Service.pi_runtime_provider.calls == [(part["id"], True)]

    other = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-2", "intent": "bind", "generation": "generation-2"}
    )
    rejected = await gateway.process_command(other, command("session-2", "approve-2", "generation-2"))
    assert rejected.payload.state == "failed"
    assert rejected.payload.error_code == "approval_scope_mismatch"
    assert Service.pi_runtime_provider.calls == [(part["id"], True)]
