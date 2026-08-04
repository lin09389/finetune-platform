"""Task 4 tests for the durable opt-in Pi no-tool turn composition."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.contracts import (
    CanonicalToolInvocation,
    RuntimeCapabilities,
    RuntimeIdentity,
)
from agent_runtime.pi_provider import PiRuntimeProvider
from agent_runtime.protocol import (
    MessageCompletedFrame,
    ToolInvokeFrame,
    TurnCompletedFrame,
    TurnStartedFrame,
    decode_frame,
)
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository

NOW = datetime(2026, 8, 4, 4, 0, tzinfo=UTC)


def _runtime(
    tmp_path: Path,
    *,
    allowed_tools: tuple[str, ...] = (),
    workspace: Path | None = None,
) -> tuple[AgentRuntimeRepository, WorkerRegistry]:
    db_path = str(tmp_path / "pi-no-tool.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi no-tool turn",
            "provider": "openai",
            "model": "server-authoritative-model",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "tool_projection": {
                    "application": "controlled",
                    "allowed_tools": list(allowed_tools),
                },
                **({"workspace": {"path": str(workspace)}} if workspace is not None else {}),
            },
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
    return repository, registry


def _lifecycle_frame(
    frame_type: type,
    *,
    frame_id: str,
    turn_id: str,
    operation_id: str,
    detail: str | None = None,
):
    return frame_type(
        frame_id=frame_id,
        correlation_id=turn_id,
        session_id="session-1",
        operation_id=operation_id,
        sequence=0,
        sent_at=NOW,
        payload={"turn_id": turn_id, "detail": detail},
    )


@pytest.mark.asyncio
async def test_opt_in_pi_start_is_durable_before_worker_send_and_has_zero_tools(tmp_path: Path) -> None:
    repository, registry = _runtime(tmp_path)
    provider = PiRuntimeProvider(registry=registry, repository=repository)

    handle = await provider.start_turn("session-1", "Say hello without tools.")

    journal = repository.list_journal("session-1")
    assert journal[0]["event_type"] == "runtime.command.accepted"
    assert journal[0]["payload"]["operation_type"] == "runtime.start_turn"
    outbound = registry.require("runtime-1").connection.pop_outbound(0.1)
    assert b"runtime.start_turn" in outbound
    assert handle.turn_id
    assert handle.operation_id
    assert handle.tools == ()


@pytest.mark.asyncio
async def test_lifecycle_completion_is_committed_and_pi_does_not_call_deepagents(tmp_path: Path) -> None:
    repository, registry = _runtime(tmp_path)
    provider = PiRuntimeProvider(registry=registry, repository=repository)
    handle = await provider.start_turn("session-1", "Say hello without tools.")
    registry.require("runtime-1").connection.pop_outbound(0.1)

    await provider.handle_frame(
        _lifecycle_frame(
            TurnStartedFrame,
            frame_id="turn-started-1",
            turn_id=handle.turn_id,
            operation_id=handle.operation_id,
        ),
        runtime_instance_id="runtime-1",
    )
    await provider.handle_frame(
        _lifecycle_frame(
            MessageCompletedFrame,
            frame_id="message-completed-1",
            turn_id=handle.turn_id,
            operation_id=handle.operation_id,
            detail="hello",
        ),
        runtime_instance_id="runtime-1",
    )
    await provider.handle_frame(
        _lifecycle_frame(
            TurnCompletedFrame,
            frame_id="turn-completed-1",
            turn_id=handle.turn_id,
            operation_id=handle.operation_id,
        ),
        runtime_instance_id="runtime-1",
    )

    events = repository.list_journal("session-1")
    assert [event["event_type"] for event in events] == [
        "runtime.command.accepted",
        "turn.started",
        "message.completed",
        "turn.completed",
    ]
    projection = repository.get_workbench_projection("session-1")
    assert projection["state"]["status"] == "completed"
    assert all("deepagents" not in repr(event).lower() for event in events)


@pytest.mark.asyncio
async def test_tool_invoke_is_committed_before_gateway_and_replayed_without_reexecution(
    tmp_path: Path,
) -> None:
    source = tmp_path / "readme.txt"
    source.write_text("durable read\n", encoding="utf-8")
    repository, registry = _runtime(
        tmp_path,
        allowed_tools=("workspace.read_file",),
        workspace=tmp_path,
    )
    provider = PiRuntimeProvider(registry=registry, repository=repository)
    handle = await provider.start_turn("session-1", "Read the file.")
    registry.require("runtime-1").connection.pop_outbound(0.1)

    invocation = CanonicalToolInvocation(
        invocation_id="invocation-1",
        tool_call_id="call-1",
        operation_id=handle.operation_id,
        session_id="session-1",
        turn_id=handle.turn_id,
        canonical_tool_name="workspace.read_file",
        arguments={"file_path": "/workspace/readme.txt", "offset": 0, "limit": 10},
        idempotency_key="invocation-key-1",
        sequence=1,
        requested_at=NOW,
    )
    frame = ToolInvokeFrame(
        frame_id="tool-invoke-1",
        correlation_id=invocation.invocation_id,
        session_id="session-1",
        operation_id=handle.operation_id,
        sequence=1,
        sent_at=NOW,
        payload={"invocation": invocation},
    )
    await provider.handle_frame(frame, runtime_instance_id="runtime-1")

    journal = repository.list_journal("session-1")
    assert [event["event_type"] for event in journal] == [
        "runtime.command.accepted",
        "invocation.requested",
        "invocation.result",
    ]
    stored = repository.get_invocation("invocation-1")
    assert stored is not None
    assert stored["status"] == "success"
    assert stored["payload"]["result"]["output"]["content"] == "durable read"
    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert outbound.type.value == "tool.result"

    # The same durable invocation may be delivered after a reconnect.  The
    # second call must replay the committed result, not run the handler again.
    await provider.handle_frame(frame, runtime_instance_id="runtime-1")
    replay = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert replay.type.value == "tool.result"
    assert len(repository.list_journal("session-1")) == 3


@pytest.mark.asyncio
async def test_cancel_and_api_restart_recover_only_durable_pi_state(tmp_path: Path) -> None:
    repository, registry = _runtime(tmp_path)
    cancelled_sessions: list[str] = []

    class RecordingModelBroker:
        def cancel_session(self, session_id: str) -> int:
            cancelled_sessions.append(session_id)
            return 1

    provider = PiRuntimeProvider(
        registry=registry,
        repository=repository,
        model_broker=RecordingModelBroker(),
    )
    handle = await provider.start_turn("session-1", "Wait for cancellation.")
    registry.require("runtime-1").connection.pop_outbound(0.1)

    await provider.cancel_turn("session-1")
    assert cancelled_sessions == ["session-1"]
    cancel_wire = registry.require("runtime-1").connection.pop_outbound(0.1)
    assert b"runtime.cancel" in cancel_wire
    assert repository.list_journal("session-1")[1]["event_type"] == "runtime.command.accepted"

    restarted = PiRuntimeProvider(registry=registry, repository=repository)
    await restarted.handle_frame(
        _lifecycle_frame(
            TurnStartedFrame,
            frame_id="restart-turn-started-1",
            turn_id=handle.turn_id,
            operation_id=handle.operation_id,
        ),
        runtime_instance_id="runtime-1",
    )
    recovered = restarted._turns["session-1"]  # noqa: SLF001 - recovery contract assertion
    assert recovered.operation_id == handle.operation_id
    await restarted.handle_worker_disconnect("runtime-1")
    projection = repository.get_workbench_projection("session-1")
    assert projection is not None
    assert projection["state"]["status"] == "interrupted"
    assert all("deepagents" not in repr(event).lower() for event in repository.list_journal("session-1"))
