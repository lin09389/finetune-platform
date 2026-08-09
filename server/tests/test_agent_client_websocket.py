from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent_runtime.client_gateway import (
    AgentClientGateway,
    AgentClientResyncRequired,
    AgentClientSlowConsumer,
    AgentClientStaleGeneration,
)
from agent_runtime.client_protocol import ClientCommandFrame, decode_client_frame
from agent_runtime.repository import (
    AgentClientCommandConflict,
    AgentClientTicketError,
    AgentRuntimeRepository,
)
from agent_session.repository import AgentSessionRepository
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from core.storage import run_schema_migrations


class _IdempotentDispatcher:
    def __init__(self) -> None:
        self.applied: set[str] = set()
        self.calls = 0

    async def dispatch(self, **kwargs):
        self.calls += 1
        self.applied.add(kwargs["command_id"])
        return {"status": "running", "command_id": kwargs["command_id"]}


def _connection(gateway: AgentClientGateway, *, generation: str = "generation-1"):
    return gateway.connection_from_ticket(
        {
            "user_id": "user-1",
            "workspace_id": "workspace-1",
            "session_id": "session-1",
            "intent": "bind",
            "generation": generation,
        }
    )


def _command(generation: str = "generation-1") -> ClientCommandFrame:
    return ClientCommandFrame(
        schema_version="agent.client.v2",
        type="client.command",
        frame_id="client-command-frame-1",
        generation=generation,
        session_id="session-1",
        workspace_id="workspace-1",
        sent_at="2026-08-10T01:00:00Z",
        payload={
            "command_id": "client-command-1",
            "idempotency_key": "client-idem-1",
            "kind": "prompt",
            "data": {"content": "inspect"},
        },
    )


def _repository(tmp_path: Path) -> tuple[AgentRuntimeRepository, str]:
    db_path = str(tmp_path / "client-v2.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi client",
            "metadata": {
                "user_id": "user-1",
                "workspace": {"id": "workspace-1"},
                "runtime_provider": "pi",
                "task_mode": "build",
            },
        }
    )
    return AgentRuntimeRepository(db_path), db_path


def test_migration_020_is_checksum_managed_and_stores_no_plaintext_ticket(tmp_path: Path) -> None:
    db_path = str(tmp_path / "migration.db")
    first = run_schema_migrations(db_path)
    second = run_schema_migrations(db_path)
    assert first["failed"] == []
    assert second["failed"] == []
    assert second["applied"] == 0
    with sqlite3.connect(db_path) as conn:
        versions = {row[0] for row in conn.execute("SELECT version FROM migration_runs WHERE status='ok'")}
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        ticket_columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_client_tickets)")}
        command_columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_client_commands)")}
    assert "020" in versions
    assert {"agent_client_tickets", "agent_client_commands"} <= tables
    assert "ticket_digest" in ticket_columns
    assert "ticket" not in ticket_columns
    assert {"command_id", "idempotency_key", "payload_digest", "receipt_json", "state"} <= command_columns


def test_ticket_is_single_use_expiring_and_scope_bound(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    now = datetime(2026, 8, 10, 1, 0, tzinfo=UTC)
    issued = repository.issue_client_ticket(
        user_id="user-1", workspace_id="workspace-1", session_id="session-1",
        intent="bind", now=now, ttl_seconds=30,
    )
    raw = issued.reveal()
    assert raw not in repr(issued)
    with pytest.raises(AgentClientTicketError):
        repository.consume_client_ticket(raw, expected_user_id="user-2", now=now)
    consumed = repository.consume_client_ticket(
        raw, expected_user_id="user-1", expected_workspace_id="workspace-1",
        expected_session_id="session-1", now=now,
    )
    assert consumed["session_id"] == "session-1"
    with pytest.raises(AgentClientTicketError):
        repository.consume_client_ticket(raw, now=now)
    expired = repository.issue_client_ticket(
        user_id="user-1", workspace_id="workspace-1", session_id="session-1",
        intent="bind", now=now, ttl_seconds=1,
    )
    with pytest.raises(AgentClientTicketError):
        repository.consume_client_ticket(expired.reveal(), now=now + timedelta(seconds=2))


def test_durable_command_receipt_is_idempotent_and_payload_bound(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    first = repository.begin_client_command(
        command_id="command-1", idempotency_key="idem-1", command_kind="prompt",
        user_id="user-1", workspace_id="workspace-1", session_id="session-1",
        payload={"content": "inspect"},
    )
    replay = repository.begin_client_command(
        command_id="command-1", idempotency_key="idem-1", command_kind="prompt",
        user_id="user-1", workspace_id="workspace-1", session_id="session-1",
        payload={"content": "inspect"},
    )
    assert first["duplicate"] is False
    assert replay["duplicate"] is True
    with pytest.raises(AgentClientCommandConflict):
        repository.begin_client_command(
            command_id="command-1", idempotency_key="idem-1", command_kind="prompt",
            user_id="user-1", workspace_id="workspace-1", session_id="session-1",
            payload={"content": "different"},
        )
    completed = repository.complete_client_command("command-1", receipt={"status": "running"})
    again = repository.complete_client_command("command-1", receipt={"status": "running"})
    assert completed["state"] == "completed"
    assert again["receipt"] == {"status": "running"}


def test_delivered_public_outbox_rows_remain_replayable_by_sequence(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    repository.accept_command(
        session_id="session-1", frame_id="frame-1", operation_id="operation-1",
        idempotency_key="runtime-idem-1", operation_type="runtime.start_turn",
        payload={"prompt": "inspect"},
        public_event={"event_type": "turn.accepted", "message": "accepted", "payload": {}},
    )
    claimed = repository.claim_public_outbox(session_id="session-1", consumer_id="legacy-sse")
    assert repository.mark_public_outbox_delivered(claimed[0]["id"], consumer_id="legacy-sse")
    replay = repository.list_public_outbox("session-1", after_sequence=-1, limit=32)
    assert [row["sequence"] for row in replay] == [0]
    assert replay[0]["status"] == "delivered"


@pytest.mark.asyncio
async def test_crash_after_domain_commit_before_ack_retries_without_duplicate_application(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    dispatcher = _IdempotentDispatcher()
    failed_once = False

    def crash(step: str) -> None:
        nonlocal failed_once
        assert step == "after_domain_commit"
        if not failed_once:
            failed_once = True
            raise RuntimeError("simulated ack-loss crash")

    gateway = AgentClientGateway(repository, dispatcher, failure_injector=crash)
    connection = _connection(gateway)
    with pytest.raises(RuntimeError, match="simulated"):
        await gateway.process_command(connection, _command())
    assert repository.get_client_command("client-command-1")["state"] == "begun"

    gateway.failure_injector = None
    receipt = await gateway.process_command(connection, _command())
    assert receipt.payload.state == "completed"
    assert receipt.payload.duplicate is True
    assert dispatcher.calls == 2
    assert dispatcher.applied == {"client-command-1"}


def test_stale_generation_is_rejected_after_reconnect(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())
    stale = _connection(gateway, generation="generation-old")
    current = _connection(gateway, generation="generation-new")
    gateway.assert_current(current)
    with pytest.raises(AgentClientStaleGeneration):
        gateway.assert_current(stale)


def test_gap_digest_mismatch_and_backpressure_require_resync(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher(), max_unacknowledged=1)
    connection = _connection(gateway)
    repository.accept_command(
        session_id="session-1", frame_id="frame-0", operation_id="operation-0",
        idempotency_key="runtime-idem-0", operation_type="runtime.start_turn",
        payload={}, workbench_projection={"status": "running"},
        public_event={"event_type": "turn.started", "message": "started", "payload": {}},
    )
    snapshot = gateway.snapshot(connection)
    connection.acknowledged_sequence = snapshot.payload.sequence
    bad_ack = {
        "schema_version": "agent.client.v2", "type": "client.ack", "frame_id": "ack-1",
        "generation": connection.generation, "session_id": "session-1", "workspace_id": "workspace-1",
        "sent_at": "2026-08-10T01:00:00Z",
        "payload": {"through_sequence": snapshot.payload.sequence, "projection_digest": "f" * 64},
    }
    from agent_runtime.client_protocol import ClientAckFrame

    with pytest.raises(AgentClientResyncRequired):
        gateway.acknowledge(connection, ClientAckFrame.model_validate(bad_ack))

    repository.append_runtime_event(
        session_id="session-1", frame_id="frame-private", operation_id="operation-0",
        event_type="private.fact", payload={}, workbench_projection={"status": "running"},
    )
    repository.append_runtime_event(
        session_id="session-1", frame_id="frame-2", operation_id="operation-0",
        event_type="turn.progress", payload={}, workbench_projection={"status": "running"},
        public_event={"event_type": "turn.progress", "message": "progress", "payload": {}},
    )
    with pytest.raises(AgentClientResyncRequired):
        gateway.event_batch(connection, after_sequence=0)

    # A contiguous two-event window also fails closed when only one event may
    # remain unacknowledged.
    repository_2, _ = _repository(tmp_path / "bounded")
    gateway_2 = AgentClientGateway(repository_2, _IdempotentDispatcher(), max_unacknowledged=1)
    connection_2 = _connection(gateway_2)
    for sequence in range(2):
        repository_2.append_runtime_event(
            session_id="session-1", frame_id=f"bounded-{sequence}", operation_id="bounded-op",
            event_type="turn.progress", payload={"index": sequence},
            workbench_projection={"status": "running", "index": sequence},
            public_event={"event_type": "turn.progress", "message": "progress", "payload": {"index": sequence}},
        )
    connection_2.acknowledged_sequence = -1
    with pytest.raises(AgentClientSlowConsumer):
        gateway_2.event_batch(connection_2, after_sequence=-1)


def test_websocket_subprotocol_scope_and_ticket_replay_fail_closed(tmp_path: Path) -> None:
    from api import agent_client

    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())
    app = FastAPI()
    app.include_router(agent_client.router)
    app.dependency_overrides[agent_client.get_agent_client_gateway] = lambda: gateway
    client = TestClient(app)

    issued = repository.issue_client_ticket(
        user_id="user-1", workspace_id="workspace-1", session_id="session-1", intent="bind",
    )
    protocols = ["agent.client.v2", f"ticket.{issued.reveal()}"]
    with (
        pytest.raises(WebSocketDisconnect) as missing_protocol,
        client.websocket_connect("/agent-client/ws", subprotocols=[protocols[1]]),
    ):
        pass
    assert missing_protocol.value.code == 4401

    with client.websocket_connect("/agent-client/ws", subprotocols=protocols) as socket:
        socket.send_text(json.dumps({
            "schema_version": "agent.client.v2", "type": "client.hello", "frame_id": "hello-1",
            "generation": issued.generation, "session_id": "session-1", "workspace_id": "workspace-1",
            "sent_at": "2026-08-10T01:00:00Z", "payload": {"client_id": "renderer-1"},
        }))
        snapshot = decode_client_frame(socket.receive_bytes())
        assert snapshot.type == "server.snapshot"
        assert snapshot.payload.sequence == -1
        repository.accept_command(
            session_id="session-1", frame_id="live-frame-0", operation_id="live-operation-0",
            idempotency_key="live-idempotency-0", operation_type="runtime.start_turn",
            payload={}, workbench_projection={"status": "running"},
            public_event={"event_type": "turn.started", "message": "started", "payload": {}},
        )
        live_batch = decode_client_frame(socket.receive_bytes())
        assert live_batch.type == "server.events"
        assert (live_batch.payload.from_sequence, live_batch.payload.to_sequence) == (0, 0)

    with (
        pytest.raises(WebSocketDisconnect) as replay,
        client.websocket_connect("/agent-client/ws", subprotocols=protocols),
    ):
        pass
    assert replay.value.code == 4401

    cross_scope = repository.issue_client_ticket(
        user_id="user-1", workspace_id="workspace-1", session_id="session-1", intent="bind",
    )
    with client.websocket_connect(
        "/agent-client/ws",
        subprotocols=["agent.client.v2", f"ticket.{cross_scope.reveal()}"],
    ) as socket:
        socket.send_text(json.dumps({
            "schema_version": "agent.client.v2", "type": "client.hello", "frame_id": "hello-cross",
            "generation": cross_scope.generation, "session_id": "session-1", "workspace_id": "workspace-other",
            "sent_at": "2026-08-10T01:00:00Z", "payload": {"client_id": "renderer-1"},
        }))
        with pytest.raises(WebSocketDisconnect) as mismatch:
            socket.receive_bytes()
        assert mismatch.value.code == 4400
