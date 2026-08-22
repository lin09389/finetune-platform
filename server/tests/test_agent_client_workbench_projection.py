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
    AgentRuntimeRepositoryError,
    RuntimeIdentityConflict,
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


def test_coding_workbench_events_have_versioned_exact_public_payloads() -> None:
    from agent_runtime import workbench_projection  # noqa: PLC0415 - contract-first test

    validator = getattr(workbench_projection, "validate_coding_workbench_event", None)
    assert callable(validator), "the versioned Coding Workbench event validator is missing"

    delta = validator(
        "conversation.assistant.delta.v1",
        {
            "message_id": "message-1",
            "turn_id": "turn-1",
            "chunk_index": 0,
            "text": "正在检查代码。",
            "completed": False,
        },
    )
    assert delta["text"] == "正在检查代码。"

    plan = validator(
        "workflow.plan.updated.v1",
        {
            "plan_id": "plan-1",
            "steps": [
                {"step_id": "step-1", "text": "Inspect", "status": "completed"},
                {"step_id": "step-2", "text": "Implement", "status": "in_progress"},
            ],
        },
    )
    assert [step["status"] for step in plan["steps"]] == ["completed", "in_progress"]

    with pytest.raises(Exception):
        validator(
            "conversation.assistant.delta.v1",
            {
                "message_id": "message-1",
                "turn_id": "turn-1",
                "chunk_index": 0,
                "text": "visible",
                "completed": False,
                "reasoning": "private",
            },
        )
    with pytest.raises(Exception):
        validator(
            "workflow.plan.updated.v1",
            {
                "plan_id": "plan-too-large",
                "steps": [
                    {"step_id": f"step-{index}", "text": "Bounded", "status": "pending"}
                    for index in range(13)
                ],
            },
        )
    with pytest.raises(Exception):
        validator(
            "workflow.plan.updated.v1",
            {
                "plan_id": "plan-1",
                "steps": [
                    {"step_id": "step-1", "text": "A", "status": "in_progress"},
                    {"step_id": "step-2", "text": "B", "status": "in_progress"},
                ],
            },
        )


def test_public_timeline_history_pages_backwards_without_a_second_store(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    for sequence in range(6):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id=f"history-frame-{sequence}",
            operation_id="history-operation",
            event_type="conversation.assistant.delta.v1",
            payload={"sequence": sequence},
            public_event={
                "event_type": "conversation.assistant.delta.v1",
                "message": "Assistant update",
                "payload": {
                    "message_id": "message-1",
                    "turn_id": "turn-1",
                    "chunk_index": sequence,
                    "text": f"chunk-{sequence}",
                    "completed": False,
                },
            },
        )

    pager = getattr(repository, "list_public_timeline_before", None)
    assert callable(pager), "public-outbox history paging is missing"
    page = pager("session-1", before_sequence=5, limit=2)

    assert [item["sequence"] for item in page["items"]] == [3, 4]
    assert page["before_sequence"] == 3
    assert page["has_more"] is True
    assert all(item["event_type"] == "conversation.assistant.delta.v1" for item in page["items"])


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

    repository.append_runtime_event(
        session_id="session-1",
        frame_id="approval-recovery-frame",
        operation_id="operation-1",
        event_type="recovery.classified",
        payload={"classification": "resume_pending_approval"},
        workbench_projection={"status": "waiting_approval"},
        public_event={
            "event_type": "turn.recovery",
            "message": "Approval is still required",
            "payload": {"classification": "resume_pending_approval"},
        },
    )
    after_recovery = repository.get_workbench_projection("session-1")
    assert after_recovery is not None
    assert after_recovery["state"]["pending_approval"] == pending
    recovered_connection = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-3"}
    )
    assert gateway.snapshot(recovered_connection).payload.state["pending_approval"] == pending

    approval = repository.list_approvals("session-1")[0]
    with repository.unit_of_work() as uow:
        uow.resolve_tool_approval(
            session_id="session-1",
            frame_id="approval-resolved-frame",
            operation_id="approval-resolution-1",
            approval_id=str(approval["approval_id"]),
            part_id=str(part["id"]),
            decision="reject",
            resolution={
                "approval_id": approval["approval_id"],
                "invocation_id": "invocation-1",
                "tool_call_id": "call-1",
                "operation_id": "approval-resolution-1",
                "session_id": "session-1",
                "decision": "reject",
                "idempotency_key": "approval-resolution-1",
                "resolved_at": "2026-08-13T01:00:00Z",
            },
            public_event={
                "event_type": "permission_decided",
                "message": "Approval rejected",
                "payload": {"part_id": part["id"], "decision": "reject"},
            },
        )
    resolved_connection = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-4"}
    )
    resolved_snapshot = gateway.snapshot(resolved_connection)
    assert resolved_snapshot.payload.state["pending_approval"] is None
    assert resolved_snapshot.payload.state["timeline"]["items"][-1]["payload"] == {
        "decision": "reject",
        "part_id": part["id"],
    }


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


def test_pre_payload_v2_projection_rebuilds_timeline_from_canonical_public_outbox(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="pre-payload-v2-event",
        operation_id="pre-payload-v2-operation",
        event_type="turn.progress",
        payload={},
        session_status="running",
        workbench_projection={"status": "running"},
        public_event={
            "event_type": "diff.updated",
            "message": "Diff C:/private/worktree ready",
            "payload": {
                "diff": {"relative_path": "src/main.ts", "additions": 2},
                "token": "must-not-leak",
            },
        },
    )
    stored = repository.get_workbench_projection("session-1")
    assert stored is not None
    old_state = stored["state"]
    old_state["timeline"]["items"] = [
        {
            key: value
            for key, value in old_state["timeline"]["items"][0].items()
            if key != "payload"
        }
    ]
    with sqlite3.connect(repository.db_path) as conn:
        conn.execute(
            """
            UPDATE agent_runtime_workbench_projection
            SET state_json = ?, state_digest = ? WHERE session_id = 'session-1'
            """,
            (canonical_json(old_state), payload_digest(old_state)),
        )

    class NoopDispatcher:
        async def dispatch(self, **_kwargs: object) -> dict[str, object]:
            return {}

    gateway = AgentClientGateway(repository, NoopDispatcher())
    connection = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-1"}
    )
    snapshot = gateway.snapshot(connection)
    item = snapshot.payload.state["timeline"]["items"][0]
    outbox = repository.list_public_outbox("session-1")[0]

    assert item["payload"] == {"diff": {"additions": 2, "relative_path": "src/main.ts"}}
    assert item["payload"] == outbox["payload"]
    assert item["payload_digest"] == outbox["payload_digest"]
    assert "must-not-leak" not in json.dumps(snapshot.payload.state)
    assert "C:/private/worktree" not in item["message"]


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

    from agent_runtime.workbench_projection import (  # noqa: PLC0415 - public byte bound
        MAX_WORKBENCH_TIMELINE_BYTES,
    )

    for sequence in range(35, 65):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id=f"timeline-byte-bound-{sequence}",
            operation_id="timeline-bound-operation",
            event_type="turn.progress",
            payload={"sequence": sequence},
            workbench_projection={"status": "running"},
            public_event={
                "event_type": "turn.progress",
                "message": "界" * 3_000,
                "payload": {"detail": "界" * 4_000},
            },
        )
    byte_bounded = gateway.snapshot(
        gateway.connection_from_ticket(
            {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-2"}
        )
    ).payload.state["timeline"]
    assert len(byte_bounded["items"]) < 32
    assert byte_bounded["items"][-1]["sequence"] == 64
    assert byte_bounded["truncated"] is True
    assert len(canonical_json(byte_bounded).encode("utf-8")) <= MAX_WORKBENCH_TIMELINE_BYTES


def test_snapshot_timeline_restores_bounded_public_payloads_with_outbox_digest_identity(
    tmp_path: Path,
) -> None:
    from agent_runtime.workbench_projection import (  # noqa: PLC0415 - public wire limits
        MAX_WORKBENCH_TIMELINE_BYTES,
        MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES,
    )

    repository = _repository(tmp_path)
    public_events = [
        {
            "event_type": "tool.completed",
            "message": "Tool completed",
            "payload": {
                "tool": {"name": "workspace.read_file", "result": {"relative_path": "src/main.ts"}},
                "nested": {
                    "runtime_token": "must-not-leak",
                    "hidden_reasoning": "must-not-leak",
                    "paths": [r"C:\private\one.txt", "C:/private/two.txt", r"\\server\share\three.txt", "/home/user/four.txt"],
                },
            },
        },
        {
            "event_type": "diff.updated",
            "message": "Diff ready",
            "payload": {"diff": {"relative_path": "src/main.ts", "additions": 3, "deletions": 1}},
        },
        {
            "event_type": "permission_decided",
            "message": "Approval resolved",
            "payload": {"approval": {"part_id": "agp_public", "decision": "approve"}},
        },
    ]
    for sequence, public_event in enumerate(public_events):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id=f"structured-timeline-{sequence}",
            operation_id="structured-timeline-operation",
            event_type="turn.progress",
            payload={"sequence": sequence},
            session_status="running" if sequence == 0 else None,
            workbench_projection={"status": "running"},
            public_event=public_event,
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
    outbox = repository.list_public_outbox("session-1")

    assert [item["payload"] for item in timeline["items"]] == [event["payload"] for event in outbox]
    assert [item["payload_digest"] for item in timeline["items"]] == [event["payload_digest"] for event in outbox]
    assert all(
        item["payload_digest"]
        == payload_digest({"event_type": item["event_type"], "message": item["message"], "payload": item["payload"]})
        for item in timeline["items"]
    )
    dumped = json.dumps(timeline, ensure_ascii=False)
    assert "must-not-leak" not in dumped
    assert "hidden_reasoning" not in dumped
    assert "[REDACTED_PATH]" in dumped
    assert timeline["items"][0]["payload"]["tool"]["result"]["relative_path"] == "src/main.ts"
    assert len(canonical_json(timeline).encode("utf-8")) <= MAX_WORKBENCH_TIMELINE_BYTES
    assert all(
        len(canonical_json(item["payload"]).encode("utf-8")) <= MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES
        for item in timeline["items"]
    )

    reconnect = gateway.connection_from_ticket(
        {"user_id": "user-1", "workspace_id": "workspace-1", "session_id": "session-1", "intent": "bind", "generation": "generation-2"}
    )
    assert gateway.snapshot(reconnect).payload.state["timeline"] == timeline

    repository.append_runtime_event(
        session_id="session-1",
        frame_id="oversized-public-payload",
        operation_id="structured-timeline-operation",
        event_type="turn.progress",
        payload={"sequence": 3},
        workbench_projection={"status": "running"},
        public_event={
            "event_type": "diff.updated",
            "message": "Large diff",
            "payload": {"diff": "界" * (MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES + 1)},
        },
    )
    oversized_outbox = repository.list_public_outbox("session-1")[-1]
    oversized_item = repository.get_workbench_projection("session-1")["state"]["timeline"]["items"][-1]
    assert oversized_outbox["payload"] == oversized_item["payload"]
    assert oversized_outbox["payload_digest"] == oversized_item["payload_digest"]
    assert oversized_item["payload"] == {
        "degraded": True,
        "reason": "payload_too_large",
        "sanitized_payload_digest": oversized_item["payload"]["sanitized_payload_digest"],
    }
    assert len(canonical_json(oversized_item["payload"]).encode("utf-8")) <= MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES

    with pytest.raises(AgentRuntimeRepositoryError):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id="unknown-public-value",
            operation_id="structured-timeline-operation",
            event_type="turn.progress",
            payload={"sequence": 4},
            workbench_projection={"status": "running"},
            public_event={"event_type": "tool.completed", "message": "bad", "payload": {"result": object()}},
        )


def test_pending_approval_authority_rejects_zero_multiple_and_session_drift(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    sessions = AgentSessionRepository(repository.db_path)
    with sqlite3.connect(repository.db_path) as conn:
        conn.execute("UPDATE agent_sessions SET status = 'waiting_approval' WHERE id = 'session-1'")

    def append(frame_id: str, *, pending_approval: object = None) -> None:
        projection: dict[str, object] = {"status": "waiting_approval"}
        if pending_approval is not None:
            projection["pending_approval"] = pending_approval
        repository.append_runtime_event(
            session_id="session-1",
            frame_id=frame_id,
            operation_id="approval-authority-operation",
            event_type="turn.recovery",
            payload={"classification": "resume_pending_approval"},
            workbench_projection=projection,
            public_event={"event_type": "turn.recovery", "message": "recover", "payload": {}},
        )

    with pytest.raises(RuntimeIdentityConflict):
        append("approval-authority-zero")

    first = sessions.add_part(
        "session-1", "permission", status="pending", title="First", content="Paused", payload={"runtime": "pi"}
    )
    second = sessions.add_part(
        "session-1", "permission", status="pending", title="Second", content="Paused", payload={"runtime": "pi"}
    )
    with pytest.raises(RuntimeIdentityConflict):
        append("approval-authority-multiple")

    with sqlite3.connect(repository.db_path) as conn:
        conn.execute("UPDATE agent_parts SET status = 'blocked' WHERE id = ?", (second["id"],))
    with pytest.raises(RuntimeIdentityConflict):
        append(
            "approval-authority-part-drift",
            pending_approval={
                "part_id": "agp_guessed",
                "allowed_decisions": ["approve", "reject"],
                "tool": {"name": "tool", "summary": "Approval required"},
            },
        )

    with sqlite3.connect(repository.db_path) as conn:
        conn.execute("UPDATE agent_sessions SET status = 'running' WHERE id = 'session-1'")
    with pytest.raises(RuntimeIdentityConflict):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id="approval-authority-session-drift",
            operation_id="approval-authority-operation",
            event_type="turn.progress",
            payload={},
            workbench_projection={"status": "running"},
            public_event={"event_type": "turn.progress", "message": "progress", "payload": {}},
        )
    assert first["session_id"] == "session-1"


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
