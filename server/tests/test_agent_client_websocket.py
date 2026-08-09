from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent_runtime.client_gateway import (
    AgentClientGateway,
    AgentClientResyncRequired,
    AgentClientSlowConsumer,
    AgentClientStaleGeneration,
    DefaultAgentClientDispatcher,
)
from agent_runtime.client_protocol import (
    ClientAckFrame,
    ClientCommandFrame,
    ClientHelloFrame,
    decode_client_frame,
)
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
from security.jwt_auth import Role, TokenPayload


class _IdempotentDispatcher:
    def __init__(self) -> None:
        self.applied: set[str] = set()
        self.calls = 0

    async def dispatch(self, **kwargs):
        self.calls += 1
        self.applied.add(kwargs["command_id"])
        return {"status": "running", "command_id": kwargs["command_id"]}


class _SessionCreateDispatcher:
    def __init__(self, db_path: str) -> None:
        self.sessions = AgentSessionRepository(db_path)
        self.calls = 0

    async def dispatch(self, **kwargs):
        self.calls += 1
        created = self.sessions.create_session(
            {
                "agent_id": "build",
                "status": "idle",
                "title": "Created once",
                "metadata": {
                    "user_id": kwargs["user_id"],
                    "workspace": {"id": kwargs["workspace_id"]},
                    "runtime_provider": "pi",
                    "task_mode": "build",
                    "agent_client_command_id": kwargs["command_id"],
                },
            }
        )
        return created


class _CapturingSessionService:
    def __init__(self) -> None:
        self.client_command_id: str | None = None

    def create_session(self, request, user_id, *, client_command_id=None):
        self.client_command_id = client_command_id
        return {
            "id": "session-created",
            "agent_id": request.agent_id,
            "metadata": {"user_id": user_id},
        }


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


def _create_command(generation: str) -> ClientCommandFrame:
    return ClientCommandFrame(
        schema_version="agent.client.v2",
        type="client.command",
        frame_id="client-create-frame-1",
        generation=generation,
        session_id=None,
        workspace_id="workspace-1",
        sent_at="2026-08-10T01:00:00Z",
        payload={
            "command_id": "client-create-command-1",
            "idempotency_key": "client-create-idem-1",
            "kind": "session.create",
            "data": {"title": "Created once"},
        },
    )


def _create_connection(gateway: AgentClientGateway, generation: str):
    return gateway.connection_from_ticket(
        {
            "user_id": "user-1",
            "workspace_id": "workspace-1",
            "session_id": None,
            "intent": "create",
            "generation": generation,
        }
    )


@pytest.mark.asyncio
async def test_default_dispatcher_passes_server_owned_create_command_identity() -> None:
    service = _CapturingSessionService()
    dispatcher = DefaultAgentClientDispatcher(service)  # type: ignore[arg-type]

    result = await dispatcher.dispatch(
        kind="session.create",
        data={"title": "Build"},
        command_id="trusted-create-command",
        idempotency_key="trusted-create-idempotency",
        user_id="user-1",
        workspace_id="workspace-1",
        session_id=None,
        duplicate=False,
    )

    assert service.client_command_id == "trusted-create-command"
    assert result["id"] == "session-created"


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


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_step", ["after_session_create", "after_domain_commit"])
async def test_session_create_recovers_across_gateway_restart_without_duplicate_session(
    tmp_path: Path,
    crash_step: str,
) -> None:
    repository, db_path = _repository(tmp_path)
    dispatcher = _SessionCreateDispatcher(db_path)

    def crash(step: str) -> None:
        if step == crash_step:
            raise RuntimeError(f"crash at {step}")

    first_gateway = AgentClientGateway(repository, dispatcher, failure_injector=crash)
    with pytest.raises(RuntimeError, match=crash_step):
        await first_gateway.process_command(
            _create_connection(first_gateway, "generation-create-1"),
            _create_command("generation-create-1"),
        )

    restarted_repository = AgentRuntimeRepository(db_path)
    restarted_dispatcher = _SessionCreateDispatcher(db_path)
    restarted_gateway = AgentClientGateway(restarted_repository, restarted_dispatcher)
    restarted_connection = _create_connection(restarted_gateway, "generation-create-2")
    receipt = await restarted_gateway.process_command(
        restarted_connection,
        _create_command("generation-create-2"),
    )

    created = restarted_repository.get_session_created_by_client_command(
        "client-create-command-1",
        user_id="user-1",
        workspace_id="workspace-1",
    )
    assert created is not None
    assert receipt.payload.state == "completed"
    assert receipt.session_id == created["id"] == restarted_connection.session_id
    assert restarted_gateway.snapshot(restarted_connection).session_id == created["id"]
    with sqlite3.connect(db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM agent_sessions WHERE json_extract(metadata, '$.agent_client_command_id') = ?",
            ("client-create-command-1",),
        ).fetchone()[0]
    assert count == 1
    assert dispatcher.calls == 1
    assert restarted_dispatcher.calls == 0


def test_stale_generation_is_rejected_after_reconnect(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())
    stale = _connection(gateway, generation="generation-old")
    current = _connection(gateway, generation="generation-new")
    gateway.assert_current(current)
    with pytest.raises(AgentClientStaleGeneration):
        gateway.assert_current(stale)


def test_authoritative_snapshot_rebases_incremental_delivery_cursor(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())
    connection = _connection(gateway)
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="snapshot-baseline",
        operation_id="snapshot-operation",
        event_type="turn.progress",
        payload={},
        workbench_projection={"status": "running"},
        public_event={"event_type": "turn.progress", "message": "progress", "payload": {}},
    )

    snapshot = gateway.snapshot(connection)

    assert snapshot.payload.sequence == 0
    assert connection.acknowledged_sequence == 0
    assert connection.last_sent_sequence == 0
    assert gateway.event_batch(connection, after_sequence=connection.last_sent_sequence) is None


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


def test_ack_uses_digest_at_sent_sequence_even_when_projection_advances(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher(), max_batch_events=1)
    connection = _connection(gateway)
    first = repository.append_runtime_event(
        session_id="session-1", frame_id="digest-0", operation_id="digest-op",
        event_type="turn.progress", payload={"index": 0},
        workbench_projection={"status": "running", "index": 0},
        public_event={"event_type": "turn.progress", "message": "zero", "payload": {"index": 0}},
    )
    first_batch = gateway.event_batch(connection, after_sequence=-1)
    assert first_batch is not None
    repository.append_runtime_event(
        session_id="session-1", frame_id="digest-1", operation_id="digest-op",
        event_type="turn.progress", payload={"index": 1},
        workbench_projection={"status": "running", "index": 1},
        public_event={"event_type": "turn.progress", "message": "one", "payload": {"index": 1}},
    )
    current = repository.get_workbench_projection("session-1")
    assert first_batch.payload.projection_digest == first.outbox["projection_digest"]
    assert first_batch.payload.projection_digest != current["state_digest"]
    gateway.acknowledge(connection, ClientAckFrame.model_validate({
        "schema_version": "agent.client.v2", "type": "client.ack", "frame_id": "ack-old",
        "generation": connection.generation, "session_id": "session-1", "workspace_id": "workspace-1",
        "sent_at": "2026-08-10T01:00:00Z",
        "payload": {"through_sequence": 0, "projection_digest": first_batch.payload.projection_digest},
    }))
    second_batch = gateway.event_batch(connection, after_sequence=0)
    assert second_batch is not None
    assert second_batch.payload.projection_digest == current["state_digest"]
    assert second_batch.payload.projection_digest != first_batch.payload.projection_digest


def test_future_hello_cursor_is_not_trusted_as_backpressure_ack(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher(), max_unacknowledged=1)
    connection = _connection(gateway)
    hello = ClientHelloFrame.model_validate({
        "schema_version": "agent.client.v2", "type": "client.hello", "frame_id": "hello-future",
        "generation": connection.generation, "session_id": "session-1", "workspace_id": "workspace-1",
        "sent_at": "2026-08-10T01:00:00Z",
        "payload": {"client_id": "renderer-1", "last_sequence": 999, "projection_digest": "a" * 64},
    })
    gateway.accept_hello(connection, hello)
    assert connection.acknowledged_sequence == -1
    for sequence in range(2):
        repository.append_runtime_event(
            session_id="session-1", frame_id=f"future-{sequence}", operation_id="future-op",
            event_type="turn.progress", payload={"index": sequence},
            workbench_projection={"status": "running", "index": sequence},
            public_event={"event_type": "turn.progress", "message": "progress", "payload": {"index": sequence}},
        )
    with pytest.raises(AgentClientSlowConsumer):
        gateway.event_batch(connection, after_sequence=-1)


@pytest.mark.asyncio
async def test_process_command_offloads_synchronous_sqlite_work(tmp_path: Path, monkeypatch) -> None:
    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())
    original = repository.begin_client_command

    def slow_begin(**kwargs):
        time.sleep(0.05)
        return original(**kwargs)

    monkeypatch.setattr(repository, "begin_client_command", slow_begin)
    order: list[str] = []

    async def event_loop_marker() -> None:
        await asyncio.sleep(0.01)
        order.append("marker")

    command = asyncio.create_task(gateway.process_command(_connection(gateway), _command()))
    marker = asyncio.create_task(event_loop_marker())
    await marker
    order.append("command" if command.done() else "command_pending")
    await command
    assert order == ["marker", "command_pending"]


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
        client.websocket_connect(
            "/agent-client/ws",
            subprotocols=[protocols[1]],
            headers={"origin": "app://renderer"},
        ),
    ):
        pass
    assert missing_protocol.value.code == 4401

    with client.websocket_connect(
        "/agent-client/ws",
        subprotocols=protocols,
        headers={"origin": "app://renderer"},
    ) as socket:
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
        client.websocket_connect(
            "/agent-client/ws",
            subprotocols=protocols,
            headers={"origin": "app://renderer"},
        ),
    ):
        pass
    assert replay.value.code == 4401

    cross_scope = repository.issue_client_ticket(
        user_id="user-1", workspace_id="workspace-1", session_id="session-1", intent="bind",
    )
    with client.websocket_connect(
        "/agent-client/ws",
        subprotocols=["agent.client.v2", f"ticket.{cross_scope.reveal()}"],
        headers={"origin": "app://renderer"},
    ) as socket:
        socket.send_text(json.dumps({
            "schema_version": "agent.client.v2", "type": "client.hello", "frame_id": "hello-cross",
            "generation": cross_scope.generation, "session_id": "session-1", "workspace_id": "workspace-other",
            "sent_at": "2026-08-10T01:00:00Z", "payload": {"client_id": "renderer-1"},
        }))
        with pytest.raises(WebSocketDisconnect) as mismatch:
            socket.receive_bytes()
        assert mismatch.value.code == 4400


def test_origin_is_fail_closed_for_local_auth_ticket_and_websocket(tmp_path: Path) -> None:
    from api import agent_client

    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())

    class Service:
        def get_session(self, session_id: str):
            return repository.get_session(session_id)

    app = FastAPI()
    app.include_router(agent_client.router)
    app.dependency_overrides[agent_client.get_agent_client_gateway] = lambda: gateway
    app.dependency_overrides[agent_client.get_agent_session_service] = Service
    app.dependency_overrides[agent_client.get_agent_session_user] = lambda: TokenPayload(
        user_id="user-1", username="desktop", role=Role.USER,
    )
    client = TestClient(app)
    request = {"intent": "bind", "workspace_id": "workspace-1", "session_id": "session-1"}

    evil = client.post("/agent-client/tickets", json=request, headers={"origin": "https://evil.example"})
    assert evil.status_code == 403
    legal = client.post("/agent-client/tickets", json=request, headers={"origin": "http://127.0.0.1:5173"})
    assert legal.status_code == 200

    issued = repository.issue_client_ticket(
        user_id="user-1", workspace_id="workspace-1", session_id="session-1", intent="bind",
    )
    protocols = ["agent.client.v2", f"ticket.{issued.reveal()}"]
    with (
        pytest.raises(WebSocketDisconnect) as rejected,
        client.websocket_connect(
            "/agent-client/ws", subprotocols=protocols, headers={"origin": "https://evil.example"},
        ),
    ):
        pass
    assert rejected.value.code == 4403
    with client.websocket_connect(
        "/agent-client/ws", subprotocols=protocols, headers={"origin": "app://renderer"},
    ) as socket:
        socket.send_text(json.dumps({
            "schema_version": "agent.client.v2", "type": "client.hello", "frame_id": "origin-hello",
            "generation": issued.generation, "session_id": "session-1", "workspace_id": "workspace-1",
            "sent_at": "2026-08-10T01:00:00Z", "payload": {"client_id": "renderer-1"},
        }))
        assert decode_client_frame(socket.receive_bytes()).type == "server.snapshot"


def test_connection_attempt_limit_uses_bounded_trusted_client_identity(tmp_path: Path, monkeypatch) -> None:
    from api import agent_client

    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())
    limiter = agent_client._SlidingWindowLimiter(limit=2, window_seconds=60.0, max_keys=4)
    monkeypatch.setattr(agent_client, "_connection_limiter", limiter)
    app = FastAPI()
    app.include_router(agent_client.router)
    app.dependency_overrides[agent_client.get_agent_client_gateway] = lambda: gateway
    client = TestClient(app)
    for index, expected_code in enumerate((4401, 4401, 4429)):
        with (
            pytest.raises(WebSocketDisconnect) as closed,
            client.websocket_connect(
                "/agent-client/ws",
                subprotocols=["agent.client.v2", f"ticket.random-{index}"],
                headers={"origin": "http://127.0.0.1:5173"},
            ),
        ):
            pass
        assert closed.value.code == expected_code
    for index in range(20):
        limiter.admit(f"client-{index}")
    assert limiter.key_count <= 4


def test_consumed_ticket_requires_hello_before_timeout(tmp_path: Path, monkeypatch) -> None:
    from api import agent_client

    repository, _ = _repository(tmp_path)
    gateway = AgentClientGateway(repository, _IdempotentDispatcher())
    monkeypatch.setattr(agent_client, "_HELLO_TIMEOUT_SECONDS", 0.01)
    app = FastAPI()
    app.include_router(agent_client.router)
    app.dependency_overrides[agent_client.get_agent_client_gateway] = lambda: gateway
    client = TestClient(app)
    issued = repository.issue_client_ticket(
        user_id="user-1", workspace_id="workspace-1", session_id="session-1", intent="bind",
    )
    with client.websocket_connect(
        "/agent-client/ws",
        subprotocols=["agent.client.v2", f"ticket.{issued.reveal()}"],
        headers={"origin": "app://renderer"},
    ) as socket:
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_bytes()
        assert closed.value.code == 4408
