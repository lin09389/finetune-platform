"""Task 16C public ``agent.client.v2`` product acceptance.

Every composition crosses the real public boundary: the authenticated REST
ticket issuer in ``api.agent_client`` plus the ``agent.client.v2`` WebSocket
router, backed by the real ``AgentClientGateway`` / repository SQLite
authority and the real ``DefaultAgentClientDispatcher`` over a controlled
session-service/provider pair.  No real model, credential, or network is
involved; the domain side is faked exactly at the service seam the dispatcher
already consumes in production.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from agent_runtime.client_gateway import (
    AgentClientGateway,
    DefaultAgentClientDispatcher,
)
from agent_runtime.client_protocol import decode_client_frame
from agent_runtime.repository import AgentRuntimeRepository
from agent_session.repository import AgentSessionRepository
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from security.jwt_auth import Role, TokenPayload

_SCHEMA = "agent.client.v2"
_ORIGIN = "app://renderer"


@pytest.fixture(autouse=True)
def _isolated_connection_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """The module-global sliding-window limiters are shared across tests.

    Each acceptance composition issues its own tickets over the real REST
    boundary, so the per-user ticket limiter and per-host connection limiter
    are re-instanced with test-window capacity to keep the suite isolated.
    """
    from api import agent_client

    monkeypatch.setattr(
        agent_client,
        "_ticket_issue_limiter",
        agent_client._SlidingWindowLimiter(limit=10_000, window_seconds=60.0),
    )
    monkeypatch.setattr(
        agent_client,
        "_connection_limiter",
        agent_client._SlidingWindowLimiter(limit=10_000, window_seconds=60.0),
    )


class _FakePiProvider:
    """Controlled provider boundary consumed by DefaultAgentClientDispatcher."""

    def __init__(self, repository: AgentRuntimeRepository, sessions: AgentSessionRepository):
        self.repository = repository
        self.sessions = sessions
        self.approvals: list[tuple[str, bool]] = []
        self.steering: list[tuple[str, str]] = []
        self._provider_events = 0

    def resolve_approval(self, part_id: str, *, approved: bool) -> dict[str, Any]:
        self.approvals.append((part_id, approved))
        self.sessions.update_part_if_status(
            part_id, "pending", status="resolved", payload={"approved": approved}
        )
        # The authoritative projection derives from session-bound facts: the
        # session leaves its waiting-approval state as the part resolves.
        self.sessions.update_session("session-1", status="running")
        self._provider_events += 1
        self.repository.accept_command(
            session_id="session-1",
            frame_id=f"provider-frame-{self._provider_events}",
            operation_id=f"provider-op-{self._provider_events}",
            idempotency_key=f"provider-idem-{self._provider_events}",
            operation_type="runtime.resolve_approval",
            payload={},
            workbench_projection={"status": "running"},
            public_event={
                "event_type": "permission_decided",
                "message": "permission_decided",
                "payload": {"part_id": part_id, "approved": approved},
            },
        )
        return {"status": "resolved", "part_id": part_id}

    def enqueue_steering(self, session_id: str, text: str, *, idempotency_key=None):
        self.steering.append((session_id, text))
        return {"state": "accepted", "session_id": session_id}

    def enqueue_followup(self, session_id: str, text: str, *, idempotency_key=None):
        return {"state": "accepted", "session_id": session_id}

    def cancel_turn(self, session_id: str, *, reason=None):
        return {"session_id": session_id, "status": "interrupted"}

    def compact_session(self, session_id: str, **kwargs):
        return {"status": "accepted", "session_id": session_id}


class _FakeSessionService:
    """Session-service seam: same surface DefaultAgentClientDispatcher calls."""

    def __init__(self, db_path: str) -> None:
        self.repository = AgentSessionRepository(db_path)
        self.runtime_repository = AgentRuntimeRepository(db_path)
        self.provider = _FakePiProvider(self.runtime_repository, self.repository)
        self.prompt_executions: list[str] = []
        self.crash_next_prompt = False

    @property
    def pi_runtime_provider(self) -> _FakePiProvider:
        return self.provider

    def get_session(self, session_id: str) -> dict[str, Any]:
        session = self.repository.get_session(session_id)
        if session is None:
            raise ValueError("Agent Session not found")
        return session

    async def start_prompt_detached(self, session_id: str, request) -> dict[str, Any]:
        idempotency_key = str(getattr(request, "idempotency_key", None) or "")
        if idempotency_key not in self.prompt_executions:
            self.prompt_executions.append(idempotency_key)
            self.runtime_repository.accept_command(
                session_id=session_id,
                frame_id=f"prompt-frame-{idempotency_key}",
                operation_id=f"prompt-op-{idempotency_key}",
                idempotency_key=f"prompt-journal-{idempotency_key}",
                operation_type="runtime.start_turn",
                payload={},
                workbench_projection={"status": "running"},
                public_event={
                    "event_type": "turn.started",
                    "message": "Pi turn started",
                    "payload": {"command_id": getattr(request, "command_id", None)},
                },
            )
            if self.crash_next_prompt:
                self.crash_next_prompt = False
                raise RuntimeError("simulated crash after domain commit")
        return {
            "status": "running",
            "session_id": session_id,
        }


class _Harness:
    def __init__(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "client-v2-acceptance.db")
        sessions = AgentSessionRepository(db_path)
        for session_id, owner in (
            ("session-1", "user-1"),
            ("session-2", "user-1"),
            ("session-owned-by-user-2", "user-2"),
        ):
            sessions.create_session(
                {
                    "id": session_id,
                    "agent_id": "build",
                    "status": "idle",
                    "title": f"client v2 acceptance {session_id}",
                    "metadata": {
                        "user_id": owner,
                        "workspace": {"id": "workspace-1"},
                        "runtime_provider": "pi",
                        "task_mode": "build",
                    },
                }
            )
        self.db_path = db_path
        self.sessions = sessions
        self.repository = AgentRuntimeRepository(db_path)
        self.service = _FakeSessionService(db_path)
        self.gateway = AgentClientGateway(
            self.repository,
            DefaultAgentClientDispatcher(self.service),
        )

        from api import agent_client

        self.agent_client = agent_client
        app = FastAPI()
        app.include_router(agent_client.router)
        app.dependency_overrides[agent_client.get_agent_client_gateway] = lambda: self.gateway
        app.dependency_overrides[agent_client.get_agent_session_service] = lambda: self.service
        app.dependency_overrides[agent_client.get_agent_session_user] = lambda: TokenPayload(
            user_id="user-1", username="acceptance", role=Role.USER
        )
        self.client = TestClient(app)
        self._event_counter = 0

    # ── REST ticket boundary ────────────────────────────────────────

    def issue_ticket(
        self,
        *,
        intent: str = "bind",
        session_id: str | None = "session-1",
        workspace_id: str = "workspace-1",
        origin: str = _ORIGIN,
    ) -> Any:
        return self.client.post(
            "/agent-client/tickets",
            json={"intent": intent, "workspace_id": workspace_id, "session_id": session_id},
            headers={"origin": origin},
        )

    # ── Controlled domain events ────────────────────────────────────

    def append_public_event(
        self,
        session_id: str,
        event_type: str,
        *,
        status: str = "running",
        payload: dict[str, Any] | None = None,
    ) -> None:
        self._event_counter += 1
        self.repository.accept_command(
            session_id=session_id,
            frame_id=f"accept-frame-{self._event_counter}",
            operation_id=f"accept-op-{self._event_counter}",
            idempotency_key=f"accept-idem-{self._event_counter}",
            operation_type="runtime.start_turn",
            payload={},
            workbench_projection={"status": status},
            public_event={
                "event_type": event_type,
                "message": event_type,
                "payload": {"marker": f"{session_id}:{event_type}", **(payload or {})},
            },
        )

    def delete_outbox_row(self, session_id: str, sequence: int) -> None:
        """Simulate a provider-side persistence gap inside the disposable DB."""
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM agent_runtime_public_outbox WHERE session_id = ? AND sequence = ?",
                (session_id, sequence),
            )
        assert cur.rowcount == 1

    # ── WebSocket helpers ───────────────────────────────────────────

    def connect(self, ticket: str, *, origin: str = _ORIGIN):
        return self.client.websocket_connect(
            "/agent-client/ws",
            subprotocols=[_SCHEMA, f"ticket.{ticket}"],
            headers={"origin": origin},
        )

    @staticmethod
    def hello(
        socket,
        generation: str,
        *,
        session_id: str | None = "session-1",
        client_id: str = "renderer-acceptance",
        last_sequence: int | None = None,
        projection_digest: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"client_id": client_id}
        if last_sequence is not None:
            payload["last_sequence"] = last_sequence
            payload["projection_digest"] = projection_digest
        socket.send_text(
            json.dumps(
                {
                    "schema_version": _SCHEMA,
                    "type": "client.hello",
                    "frame_id": f"hello-{generation}",
                    "generation": generation,
                    "session_id": session_id,
                    "workspace_id": "workspace-1",
                    "sent_at": "2026-08-12T00:00:00Z",
                    "payload": payload,
                }
            )
        )

    @staticmethod
    def command(
        socket,
        generation: str,
        *,
        command_id: str,
        idempotency_key: str,
        kind: str,
        data: dict[str, Any],
        session_id: str | None = "session-1",
        frame_id: str | None = None,
    ) -> None:
        socket.send_text(
            json.dumps(
                {
                    "schema_version": _SCHEMA,
                    "type": "client.command",
                    "frame_id": frame_id or f"cmd-frame-{command_id}",
                    "generation": generation,
                    "session_id": session_id,
                    "workspace_id": "workspace-1",
                    "sent_at": "2026-08-12T00:00:00Z",
                    "payload": {
                        "command_id": command_id,
                        "idempotency_key": idempotency_key,
                        "kind": kind,
                        "data": data,
                    },
                }
            )
        )

    @staticmethod
    def ack(socket, generation: str, through_sequence: int, projection_digest: str) -> None:
        socket.send_text(
            json.dumps(
                {
                    "schema_version": _SCHEMA,
                    "type": "client.ack",
                    "frame_id": f"ack-{through_sequence}-{generation}",
                    "generation": generation,
                    "session_id": "session-1",
                    "workspace_id": "workspace-1",
                    "sent_at": "2026-08-12T00:00:00Z",
                    "payload": {
                        "through_sequence": through_sequence,
                        "projection_digest": projection_digest,
                    },
                }
            )
        )

    @staticmethod
    def recv(socket):
        return decode_client_frame(socket.receive_bytes())

    @classmethod
    def drain_until(cls, socket, *types: str) -> dict[str, Any]:
        """Collect frames until each requested type arrived once.

        Receipt delivery (main loop) and outbox pumping (background task) are
        concurrent server-side, so their relative wire order is not part of
        the public contract; each requested frame type must still arrive.
        """
        found: dict[str, Any] = {}
        while any(frame_type not in found for frame_type in types):
            frame = cls.recv(socket)
            if frame.type in types and frame.type not in found:
                found[frame.type] = frame
        return found

    @contextmanager
    def bound_socket(
        self, *, session_id: str = "session-1"
    ) -> Iterator[tuple[Any, dict[str, Any], Any]]:
        """Issue a ticket, bind, hello, and hand back the live bound socket."""
        response = self.issue_ticket(session_id=session_id)
        assert response.status_code == 200
        body = response.json()
        with self.connect(body["ticket"]) as socket:
            self.hello(socket, body["generation"], session_id=session_id)
            snapshot = self.recv(socket)
            assert snapshot.type == "server.snapshot"
            yield socket, body, snapshot


# ── Ticket lifecycle ────────────────────────────────────────────────


def test_ticket_is_one_time_scoped_and_credential_free(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    response = harness.issue_ticket()
    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == _SCHEMA
    assert body["websocket_path"] == "/agent-client/ws"
    assert "?" not in body["websocket_path"]
    assert "=" not in body["websocket_path"]
    assert body["ticket"] and len(body["ticket"]) >= 32
    assert response.headers["cache-control"] == "no-store"
    ticket_value = body["ticket"]

    with harness.connect(ticket_value) as socket:
        harness.hello(socket, body["generation"])
        snapshot = harness.recv(socket)
        assert snapshot.type == "server.snapshot"
        assert ticket_value not in repr(snapshot)

    # Replay of a consumed ticket must fail closed at the boundary.
    with pytest.raises(WebSocketDisconnect) as replay:
        with harness.connect(ticket_value):
            pass
    assert replay.value.code == 4401

    # An expired ticket is equally unavailable; the TTL seam lives in the
    # repository issuer consumed by the same WebSocket boundary.
    expired = harness.repository.issue_client_ticket(
        user_id="user-1",
        workspace_id="workspace-1",
        session_id="session-1",
        intent="bind",
        ttl_seconds=1,
        now=datetime.now(UTC) - timedelta(seconds=30),
    )
    with pytest.raises(WebSocketDisconnect) as stale:
        with harness.connect(expired.reveal()):
            pass
    assert stale.value.code == 4401


def test_timeline_history_pages_canonical_public_outbox_with_session_auth(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    for sequence in range(5):
        harness.repository.append_runtime_event(
            session_id="session-1",
            frame_id=f"history-frame-{sequence}",
            operation_id="history-operation",
            event_type="assistant.text.delta",
            payload={"sequence": sequence},
            public_event={
                "event_type": "conversation.assistant.delta.v1",
                "message": "Assistant response",
                "payload": {
                    "message_id": "message-1",
                    "turn_id": "turn-1",
                    "chunk_index": sequence,
                    "text": f"chunk-{sequence}",
                    "completed": False,
                },
            },
        )

    response = harness.client.get(
        "/agent-client/sessions/session-1/timeline",
        params={"before_sequence": 5, "limit": 2},
    )
    assert response.status_code == 200
    assert [item["sequence"] for item in response.json()["items"]] == [3, 4]
    assert response.json()["has_more"] is True


def test_git_review_reads_the_authorized_session_workspace(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    repository_root = tmp_path / "repository"
    repository_root.mkdir()
    subprocess.run(["git", "init"], cwd=repository_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.test"], cwd=repository_root, check=True)
    subprocess.run(["git", "config", "user.name", "Agent Test"], cwd=repository_root, check=True)
    source = repository_root / "app.py"
    source.write_text("print('one')\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repository_root, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repository_root, check=True, capture_output=True)
    source.write_text("print('two')\n", encoding="utf-8")
    harness.sessions.update_session("session-1", project_path=str(repository_root))

    response = harness.client.get("/agent-client/sessions/session-1/git")

    assert response.status_code == 200
    assert response.json()["dirty"] is True
    assert response.json()["files"][0]["path"] == "app.py"
    assert str(repository_root) not in response.text


def test_git_actions_use_persisted_session_bound_approval_and_recovery(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    repository_root = tmp_path / "approval-repository"
    repository_root.mkdir()
    subprocess.run(["git", "init"], cwd=repository_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.test"], cwd=repository_root, check=True)
    subprocess.run(["git", "config", "user.name", "Agent Test"], cwd=repository_root, check=True)
    source = repository_root / "app.py"
    source.write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repository_root, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repository_root, check=True, capture_output=True)
    source.write_text("changed\n", encoding="utf-8")
    harness.sessions.update_session("session-1", project_path=str(repository_root))

    requested = harness.client.post(
        "/agent-client/sessions/session-1/git/actions",
        json={"action": "discard", "paths": ["app.py"]},
    )
    assert requested.status_code == 202
    part_id = requested.json()["part_id"]
    part = harness.sessions.get_part(part_id)
    assert part["session_id"] == "session-1"
    assert part["status"] == "pending"
    assert source.read_text(encoding="utf-8") == "changed\n"

    approved = harness.client.post(
        f"/agent-client/sessions/session-1/git/actions/{part_id}/resolve",
        json={"approved": True},
    )
    assert approved.status_code == 200
    executed = harness.client.post(
        "/agent-client/sessions/session-1/git/actions",
        json={"action": "discard", "paths": ["app.py"], "approval_part_id": part_id},
    )
    assert executed.status_code == 200
    assert executed.json()["state"] == "executed"
    assert executed.json()["recovery_id"].startswith("gitrec_")
    assert source.read_text(encoding="utf-8") == "base\n"
    assert harness.sessions.get_part(part_id)["status"] == "executed"

    replay = harness.client.post(
        "/agent-client/sessions/session-1/git/actions",
        json={"action": "discard", "paths": ["app.py"], "approval_part_id": part_id},
    )
    assert replay.status_code == 409


def test_subprotocol_and_origin_are_fail_closed(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    response = harness.issue_ticket()
    assert response.status_code == 200
    ticket = response.json()["ticket"]

    # No ticket subprotocol, or a forged ticket, never reaches hello.
    for protocols in (["agent.client.v2"], ["agent.client.v2", "ticket.forged-ticket-0123456789"]):
        with pytest.raises(WebSocketDisconnect) as rejected:
            with harness.client.websocket_connect(
                "/agent-client/ws", subprotocols=protocols, headers={"origin": _ORIGIN}
            ):
                pass
        assert rejected.value.code == 4401

    # Untrusted Origin is refused for both the REST issuer and the socket.
    evil_origin = harness.issue_ticket(origin="https://evil.example")
    assert evil_origin.status_code == 403
    with pytest.raises(WebSocketDisconnect) as origin_rejected:
        with harness.client.websocket_connect(
            "/agent-client/ws",
            subprotocols=[_SCHEMA, f"ticket.{ticket}"],
            headers={"origin": "https://evil.example"},
        ):
            pass
    assert origin_rejected.value.code == 4403


def test_cross_owner_and_cross_workspace_tickets_are_denied(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    cross_owner = harness.issue_ticket(session_id="session-owned-by-user-2")
    assert cross_owner.status_code == 403

    cross_workspace = harness.issue_ticket(workspace_id="workspace-other")
    assert cross_workspace.status_code == 403

    unknown_session = harness.issue_ticket(session_id="session-missing")
    assert unknown_session.status_code == 404


# ── Frame scope ─────────────────────────────────────────────────────


def test_frame_scope_mismatch_closes_fail_closed(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    response = harness.issue_ticket()
    assert response.status_code == 200
    body = response.json()

    with harness.connect(body["ticket"]) as socket:
        # Hello naming a different session than the ticket scope.
        harness.hello(socket, body["generation"], session_id="session-2")
        with pytest.raises(WebSocketDisconnect) as mismatch:
            harness.recv(socket)
        assert mismatch.value.code == 4400

    response = harness.issue_ticket()
    body = response.json()
    with harness.connect(body["ticket"]) as socket:
        harness.hello(socket, body["generation"])
        assert harness.recv(socket).type == "server.snapshot"
        # Command frames are scope-validated the same way.
        harness.command(
            socket,
            body["generation"],
            command_id="cmd-cross-session",
            idempotency_key="idem-cross-session",
            kind="prompt",
            data={"content": "cross session"},
            session_id="session-2",
        )
        with pytest.raises(WebSocketDisconnect) as command_mismatch:
            harness.recv(socket)
        assert command_mismatch.value.code == 4400


# ── Command idempotency and recovery ────────────────────────────────


def test_prompt_command_receipt_and_incremental_events(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket() as (socket, body, snapshot):
        assert snapshot.payload.sequence == -1

        harness.command(
            socket,
            body["generation"],
            command_id="cmd-prompt-1",
            idempotency_key="idem-prompt-1",
            kind="prompt",
            data={"content": "inspect the workspace"},
        )
        frames = harness.drain_until(socket, "server.receipt", "server.events")
        receipt = frames["server.receipt"]
        assert receipt.generation == body["generation"]
        assert receipt.payload.state == "completed"
        assert receipt.payload.duplicate is False
        assert receipt.payload.result == {"status": "running", "session_id": "session-1"}

        batch = frames["server.events"]
        assert batch.session_id == "session-1"
        assert (batch.payload.from_sequence, batch.payload.to_sequence) == (0, 0)
        event = batch.payload.events[0]
        assert event.event_type == "turn.started"
        assert event.payload["command_id"] == "cmd-prompt-1"
        assert len(event.payload_digest) == 64

        digest = harness.repository.projection_digest_at("session-1", 0)
        assert digest is not None
        harness.ack(socket, body["generation"], 0, digest)
        # A stale duplicate ack below the acknowledged cursor is ignored.
        harness.ack(socket, body["generation"], 0, digest)
        harness.append_public_event("session-1", "turn.progress")
        second_batch = harness.recv(socket)
        assert second_batch.type == "server.events"
        assert second_batch.payload.from_sequence == 1


def test_command_identity_drift_and_duplicate_delivery(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket() as (socket, body, _snapshot):
        harness.command(
            socket,
            body["generation"],
            command_id="cmd-stable",
            idempotency_key="idem-stable",
            kind="prompt",
            data={"content": "run once"},
        )
        first = harness.drain_until(socket, "server.receipt")["server.receipt"]
        assert first.payload.state == "completed" and first.payload.duplicate is False

        harness.command(
            socket,
            body["generation"],
            command_id="cmd-stable",
            idempotency_key="idem-stable",
            kind="prompt",
            data={"content": "run once"},
            frame_id="cmd-frame-dup",
        )
        duplicate = harness.drain_until(socket, "server.receipt")["server.receipt"]
        assert duplicate.payload.duplicate is True
        assert duplicate.payload.command_id == "cmd-stable"
        # The domain executed exactly once for the stable identity.
        assert harness.service.prompt_executions == ["idem-stable"]

        # Same command identity with a mutated payload must fail closed.
        harness.command(
            socket,
            body["generation"],
            command_id="cmd-stable",
            idempotency_key="idem-stable",
            kind="prompt",
            data={"content": "mutated payload"},
            frame_id="cmd-frame-drift",
        )
        with pytest.raises(WebSocketDisconnect) as drift:
            while True:
                harness.recv(socket)
        assert drift.value.code == 1011

    # Reusing only the idempotency key under a new command id is a conflict.
    with harness.bound_socket() as (socket2, body2, _snapshot2):
        harness.command(
            socket2,
            body2["generation"],
            command_id="cmd-other",
            idempotency_key="idem-stable",
            kind="prompt",
            data={"content": "run once"},
        )
        with pytest.raises(WebSocketDisconnect) as idem_conflict:
            while True:
                harness.recv(socket2)
        assert idem_conflict.value.code == 1011


def test_retry_after_post_commit_crash_recovers_without_second_execution(
    tmp_path: Path,
) -> None:
    harness = _Harness(tmp_path)
    harness.service.crash_next_prompt = True
    with harness.bound_socket() as (socket, body, _snapshot):
        harness.command(
            socket,
            body["generation"],
            command_id="cmd-crash",
            idempotency_key="idem-crash",
            kind="prompt",
            data={"content": "commit then crash"},
        )
        # The domain row is committed before the simulated crash, so the pump
        # may still deliver that batch before the boundary closes.
        with pytest.raises(WebSocketDisconnect) as crashed:
            while True:
                harness.recv(socket)
        assert crashed.value.code == 1011

    # The committed event is already authoritative for the reconnect.
    with harness.bound_socket() as (socket2, body2, snapshot2):
        assert snapshot2.payload.sequence == 0
        harness.command(
            socket2,
            body2["generation"],
            command_id="cmd-crash",
            idempotency_key="idem-crash",
            kind="prompt",
            data={"content": "commit then crash"},
            frame_id="cmd-frame-retry",
        )
        recovered = harness.drain_until(socket2, "server.receipt")["server.receipt"]
        assert recovered.payload.state == "completed"
        assert recovered.payload.duplicate is True

    outbox = harness.repository.list_public_outbox("session-1", after_sequence=-1, limit=100)
    turn_started = [row for row in outbox if row["event_type"] == "turn.started"]
    assert len(turn_started) == 1
    assert harness.service.prompt_executions == ["idem-crash"]


# ── Delivery integrity ──────────────────────────────────────────────


def test_digest_mismatch_and_invalid_cursor_force_authoritative_resync(
    tmp_path: Path,
) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket() as (socket, body, _snapshot):
        harness.append_public_event("session-1", "turn.started")
        harness.append_public_event("session-1", "turn.progress")
        batch = harness.recv(socket)
        assert batch.type == "server.events"
        assert batch.payload.to_sequence == 1

        # Wrong projection digest for the acknowledged cursor.
        harness.ack(socket, body["generation"], 1, "b" * 64)
        resync = harness.recv(socket)
        assert resync.type == "server.snapshot"
        assert resync.payload.sequence >= 1

    # A cursor beyond anything this connection received is invalid.
    with harness.bound_socket() as (socket2, body2, _snapshot2):
        digest = harness.repository.projection_digest_at("session-1", 1)
        harness.ack(socket2, body2["generation"], 99, digest or "c" * 64)
        authoritative = harness.recv(socket2)
        assert authoritative.type == "server.snapshot"
        assert authoritative.payload.sequence == 1


def test_missing_outbox_row_forces_authoritative_resync(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket() as (socket, body, snapshot):
        for event_type in ("turn.started", "turn.progress", "turn.completed"):
            harness.append_public_event("session-1", event_type)
        batch = harness.recv(socket)
        assert batch.type == "server.events"
        assert batch.payload.to_sequence == 2
        digest = harness.repository.projection_digest_at("session-1", 2)
        harness.ack(socket, body["generation"], 2, digest or "d" * 64)

        # A provider-side persistence gap must never be papered over with a
        # partial batch: the only authoritative answer is a full snapshot.
        harness.append_public_event("session-1", "turn.started.after.gap.1")
        harness.append_public_event("session-1", "turn.started.after.gap.2")
        harness.append_public_event("session-1", "turn.started.after.gap.3")
        harness.delete_outbox_row("session-1", 4)

        rebaseline = harness.recv(socket)
        assert rebaseline.type == "server.snapshot"
        assert rebaseline.payload.sequence == 5


def test_client_resync_request_returns_authoritative_snapshot(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket() as (socket, body, _snapshot):
        harness.append_public_event("session-1", "turn.started", status="completed")
        socket.send_text(
            json.dumps(
                {
                    "schema_version": _SCHEMA,
                    "type": "client.resync",
                    "frame_id": "resync-1",
                    "generation": body["generation"],
                    "session_id": "session-1",
                    "workspace_id": "workspace-1",
                    "sent_at": "2026-08-12T00:00:00Z",
                    "payload": {"reason": "gap"},
                }
            )
        )
        snapshot = harness.recv(socket)
        assert snapshot.type == "server.snapshot"
        assert snapshot.payload.sequence == 0
        assert snapshot.payload.state["status"] == "completed"


def test_slow_consumer_gets_backpressure_then_resync_close(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket() as (socket, body, _snapshot):
        for index in range(65):
            harness.append_public_event("session-1", f"turn.progress.{index}")

        # Batches must arrive contiguously until the unacknowledged window is
        # full; the pump may split them while events are still appended.
        expected_next = 0
        while True:
            frame = harness.recv(socket)
            if frame.type == "server.backpressure":
                backpressure = frame
                break
            assert frame.type == "server.events"
            assert frame.payload.from_sequence == expected_next
            expected_next = frame.payload.to_sequence + 1
        # Every sequence below the window tail was delivered gap-free, and
        # the refused batch is the first one that would overflow the window.
        assert 0 <= expected_next - 1 <= 63
        assert backpressure.payload.code == "slow_consumer"
        assert backpressure.payload.retryable is True
        assert backpressure.payload.max_unacknowledged == 64
        with pytest.raises(WebSocketDisconnect) as closed:
            harness.recv(socket)
        assert closed.value.code == 4413


def test_terminal_state_replays_authoritatively_on_reconnect(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    harness.append_public_event("session-1", "turn.started")
    harness.append_public_event("session-1", "turn.completed", status="completed")

    with harness.bound_socket() as (socket, body, snapshot):
        assert snapshot.type == "server.snapshot"
        assert snapshot.payload.sequence == 1
        assert snapshot.payload.state["status"] == "completed"
        # The snapshot is the authoritative baseline: no pre-snapshot replay.
        digest = harness.repository.projection_digest_at("session-1", 1)
        assert snapshot.payload.state_digest == digest

        harness.append_public_event("session-1", "turn.progress", status="completed")
        incremental = harness.recv(socket)
        assert incremental.type == "server.events"
        assert incremental.payload.from_sequence == 2


def test_multi_session_frames_stay_isolated(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket(session_id="session-1") as (first, first_body, _first_snapshot):
        with harness.bound_socket(session_id="session-2") as (
            second,
            second_body,
            _second_snapshot,
        ):
            harness.append_public_event("session-1", "turn.started")
            harness.append_public_event("session-2", "turn.started")

            first_batch = harness.recv(first)
            assert first_batch.session_id == "session-1"
            assert [event.payload["marker"] for event in first_batch.payload.events] == [
                "session-1:turn.started"
            ]

            second_batch = harness.recv(second)
            assert second_batch.session_id == "session-2"
            assert [event.payload["marker"] for event in second_batch.payload.events] == [
                "session-2:turn.started"
            ]
            assert second_batch.generation != first_batch.generation


def test_reconnect_race_fences_the_stale_generation_socket(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    with harness.bound_socket() as (stale_socket, stale_body, _stale_snapshot):
        with harness.bound_socket() as (current_socket, current_body, _current_snapshot):
            # Let the stale socket's outbox pump observe that it lost the
            # binding-key generation race before exercising the fence.
            time.sleep(0.15)
            # The rebound connection owns the generation for this binding
            # key; the older socket is fenced on its next frame.
            harness.command(
                stale_socket,
                stale_body["generation"],
                command_id="cmd-stale",
                idempotency_key="idem-stale",
                kind="prompt",
                data={"content": "from the stale socket"},
            )
            with pytest.raises(WebSocketDisconnect) as fenced:
                while True:
                    harness.recv(stale_socket)
            assert fenced.value.code == 4408
            # The fenced pump already failed on its own; its transport error
            # surfaces only after the 4408 close, so consume it explicitly.
            try:
                harness.recv(stale_socket)
            except Exception:
                pass

            # The current generation keeps full command authority.
            harness.command(
                current_socket,
                current_body["generation"],
                command_id="cmd-current",
                idempotency_key="idem-current",
                kind="prompt",
                data={"content": "from the current socket"},
            )
            receipt = harness.drain_until(current_socket, "server.receipt")["server.receipt"]
            assert receipt.payload.state == "completed"
            assert receipt.payload.command_id == "cmd-current"


# ── Approval boundary and payload hygiene ───────────────────────────


def test_approval_resolves_only_session_bound_part(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    # The authoritative projection derives pending approvals from
    # session-bound permission parts, so both sessions hold the real state.
    harness.sessions.update_session("session-1", status="waiting_approval")
    harness.sessions.update_session("session-2", status="waiting_approval")
    part = harness.sessions.add_part(
        "session-1",
        "permission",
        status="pending",
        title="Write file",
        payload={"tool": "workspace.write_file"},
    )
    part_id = str(part["id"])
    assert part_id.startswith("agp_")
    assert part["session_id"] == "session-1"

    foreign = harness.sessions.add_part(
        "session-2", "permission", status="pending", payload={}
    )

    with harness.bound_socket() as (socket, body, _snapshot):
        harness.command(
            socket,
            body["generation"],
            command_id="cmd-approve",
            idempotency_key="idem-approve",
            kind="approval",
            data={"part_id": str(foreign["id"]), "approved": True},
        )
        rejected = harness.recv(socket)
        assert rejected.type == "server.receipt"
        assert rejected.payload.state == "failed"
        assert rejected.payload.error_code == "approval_scope_mismatch"
        assert harness.sessions.get_part(str(foreign["id"]))["status"] == "pending"

        harness.command(
            socket,
            body["generation"],
            command_id="cmd-approve-own",
            idempotency_key="idem-approve-own",
            kind="approval",
            data={"part_id": part_id, "approved": True},
            frame_id="cmd-frame-approve-own",
        )
        frames = harness.drain_until(socket, "server.receipt", "server.events")
        accepted = frames["server.receipt"]
        assert accepted.payload.state == "completed"
        assert harness.service.provider.approvals == [(part_id, True)]
        assert harness.sessions.get_part(part_id)["status"] == "resolved"
        decided = frames["server.events"]
        assert decided.payload.events[0].event_type == "permission_decided"


def test_public_frames_never_expose_credentials_or_private_paths(
    tmp_path: Path,
) -> None:
    harness = _Harness(tmp_path)
    leaked = {
        "status": "running",
        "session_id": "session-1",
        "api_key": "sk-abcdefghijklmnopqrstuvwxyz012345",
        "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature",
        "reasoning": "hidden chain of thought must not leak",
        "note": "wrote C:\\Users\\leaky\\workspace\\secret.txt and /home/leaky/notes.md",
    }

    async def leaking(session_id: str, request):
        return leaked

    harness.service.start_prompt_detached = leaking
    with harness.bound_socket() as (socket, body, _snapshot):
        harness.command(
            socket,
            body["generation"],
            command_id="cmd-leak",
            idempotency_key="idem-leak",
            kind="prompt",
            data={"content": "return juicy payload"},
        )
        receipt = harness.recv(socket)
        assert receipt.type == "server.receipt"
        result_text = json.dumps(receipt.payload.result)
        frame_text = repr(receipt)
        for forbidden in (
            "api_key",
            "Authorization",
            "authorization",
            "reasoning",
            "eyJhbGciOi",
            "sk-abcdefghij",
            "C:\\Users\\leaky",
            "/home/leaky",
            body["ticket"],
            "ticket.",
            "runtime_token",
            "Runtime Token",
        ):
            assert forbidden not in result_text, forbidden
            assert forbidden not in frame_text, forbidden
        assert receipt.payload.result.get("status") == "running"
