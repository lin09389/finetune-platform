"""Pi provider native branch/compaction commands behind the public client boundary."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.client_gateway import (
    AgentClientGateway,
    DefaultAgentClientDispatcher,
)
from agent_runtime.client_protocol import ClientCommandFrame
from agent_runtime.pi_provider import (
    PiRuntimeProvider,
    PiRuntimeSelectionError,
    PiRuntimeUnavailable,
)
from agent_runtime.protocol import LifecyclePayload, TurnCompletedFrame, decode_frame
from agent_runtime.worker_registry import WorkerRegistry

from tests.test_pi_steering_queue import _runtime, _start

NOW = datetime(2026, 8, 10, 4, 0, tzinfo=UTC)


class _FakeCloudProviderRepository:
    """Grant assembly source: stable non-secret test credentials only."""

    def get(self, provider_id: str) -> dict[str, object]:
        return {
            "api_key": "branch-test-grant-secret",
            "base_url": "http://127.0.0.1:9/v1",
            "interface_format": "openai",
        }


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    # The steering-queue fixture is module-scoped; this file drives the same
    # start_turn grant path through its own tests.
    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


async def _settle(provider: PiRuntimeProvider, handle: object) -> None:
    """Drive the started turn to its committed terminal state."""
    await provider.handle_frame(
        TurnCompletedFrame(
            frame_id="turn-completed-1",
            correlation_id=str(handle.turn_id),
            session_id="session-1",
            operation_id=str(handle.operation_id),
            sequence=1,
            sent_at=NOW,
            payload=LifecyclePayload(
                turn_id=str(handle.turn_id),
                final_message_id="branch-final-message",
            ),
        ),
        runtime_instance_id="runtime-1",
    )


def _client_command(
    kind: str, data: dict[str, object], *, command_id: str, idempotency_key: str
) -> ClientCommandFrame:
    return ClientCommandFrame(
        schema_version="agent.client.v2",
        type="client.command",
        frame_id=f"client-frame-{command_id}",
        generation="generation-1",
        session_id="session-1",
        workspace_id="workspace-1",
        sent_at="2026-08-10T01:00:00Z",
        payload={
            "command_id": command_id,
            "idempotency_key": idempotency_key,
            "kind": kind,
            "data": data,
        },
    )


class _ProviderSessionService:
    def __init__(self, provider: PiRuntimeProvider) -> None:
        self.pi_runtime_provider = provider


@pytest.mark.asyncio
async def test_branch_session_commits_and_sends_navigate_frame(tmp_path: Path) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    await _settle(provider, handle)

    result = await provider.branch_session(
        "session-1",
        "entry-1",
        summarize=True,
        custom_instructions="keep the failing test context",
        idempotency_key="branch-idem-1",
    )
    assert result["status"] == "accepted"
    assert result["detail"] == "branch"
    assert result["target_id"] == "entry-1"
    assert result["summarize"] is True
    assert "duplicate" not in result

    accepted = [
        event
        for event in repository.list_journal("session-1")
        if event["event_type"] == "runtime.command.accepted"
        and event["payload"]["operation_type"] == "runtime.navigate_tree"
    ]
    assert len(accepted) == 1
    assert accepted[0]["operation_id"] == result["operation_id"]

    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert outbound.type.value == "runtime.navigate_tree"
    assert outbound.payload.navigate.target_id == "entry-1"
    assert outbound.payload.navigate.summarize is True
    assert (
        outbound.payload.navigate.custom_instructions == "keep the failing test context"
    )
    assert outbound.correlation_id == result["command_id"]

    outbox = repository.list_public_outbox("session-1")
    assert outbox[-1]["event_type"] == "session.branch"


@pytest.mark.asyncio
async def test_compact_session_commits_and_sends_compact_frame(tmp_path: Path) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    await _settle(provider, handle)

    result = await provider.compact_session(
        "session-1", idempotency_key="compact-idem-1"
    )
    assert result["status"] == "accepted"
    assert result["detail"] == "compaction"

    accepted = [
        event
        for event in repository.list_journal("session-1")
        if event["event_type"] == "runtime.command.accepted"
        and event["payload"]["operation_type"] == "runtime.compact"
    ]
    assert len(accepted) == 1

    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert outbound.type.value == "runtime.compact"
    assert outbound.payload.compact.custom_instructions is None
    assert outbound.payload.compact.idempotency_key == "compact-idem-1"

    outbox = repository.list_public_outbox("session-1")
    assert outbox[-1]["event_type"] == "session.compaction"


@pytest.mark.asyncio
async def test_branch_and_compaction_idempotent_replay_returns_existing_result(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    await _settle(provider, handle)

    first = await provider.branch_session(
        "session-1", "entry-1", idempotency_key="branch-idem-2"
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)
    journal_count = len(repository.list_journal("session-1"))

    replay = await provider.branch_session(
        "session-1", "entry-1", idempotency_key="branch-idem-2"
    )
    assert replay["duplicate"] is True
    assert replay["operation_id"] == first["operation_id"]
    assert replay["command_id"] == first["command_id"]
    # The committed fact is authoritative; no second journal row is written.
    assert len(repository.list_journal("session-1")) == journal_count
    # The frame may be resent on replay so a crash between commit and send
    # never loses the command (mirrors accepted-intervention resend).
    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert outbound.type.value == "runtime.navigate_tree"
    assert outbound.operation_id == first["operation_id"]

    # A restarted provider process recovers the same idempotent outcome.
    restarted = PiRuntimeProvider(registry=registry, repository=repository)
    compact_first = await restarted.compact_session(
        "session-1", idempotency_key="compact-idem-2"
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)
    journal_count = len(repository.list_journal("session-1"))
    compact_replay = await restarted.compact_session(
        "session-1", idempotency_key="compact-idem-2"
    )
    assert compact_replay["duplicate"] is True
    assert compact_replay["operation_id"] == compact_first["operation_id"]
    assert len(repository.list_journal("session-1")) == journal_count
    registry.require("runtime-1").connection.pop_outbound(0.1)


@pytest.mark.asyncio
async def test_branch_and_compaction_fail_closed_without_live_session(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)

    with pytest.raises(PiRuntimeSelectionError, match="not found"):
        await provider.branch_session("session-missing", "entry-1")
    with pytest.raises(PiRuntimeSelectionError, match="not found"):
        await provider.compact_session("session-missing")

    # A session that never started a turn has no live runtime state to mutate.
    with pytest.raises(PiRuntimeSelectionError, match="no active turn"):
        await provider.branch_session("session-1", "entry-1")
    with pytest.raises(PiRuntimeSelectionError, match="no active turn"):
        await provider.compact_session("session-1")

    # A turn in flight fails closed instead of racing the SDK tree/abort path.
    await _start(provider, registry)
    with pytest.raises(PiRuntimeSelectionError, match="has an active turn"):
        await provider.branch_session("session-1", "entry-1")
    with pytest.raises(PiRuntimeSelectionError, match="has an active turn"):
        await provider.compact_session("session-1")

    # Cancellation teardown leaves no live session to branch or compact.
    await provider.cancel_turn("session-1")
    registry.require("runtime-1").connection.pop_outbound(0.1)
    with pytest.raises(PiRuntimeSelectionError, match="interrupted"):
        await provider.branch_session("session-1", "entry-1")
    with pytest.raises(PiRuntimeSelectionError, match="interrupted"):
        await provider.compact_session("session-1")


@pytest.mark.asyncio
async def test_branch_rejects_invalid_target_id_and_instructions(
    tmp_path: Path,
) -> None:
    _, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    await _settle(provider, handle)

    for bad_target in ("", "   ", "entry\n1", "entry\t1", "x" * 201):
        with pytest.raises(PiRuntimeSelectionError):
            await provider.branch_session("session-1", bad_target)
    with pytest.raises(PiRuntimeSelectionError):
        await provider.branch_session("session-1", "entry-1", custom_instructions="   ")
    with pytest.raises(PiRuntimeSelectionError):
        await provider.compact_session(
            "session-1", custom_instructions="drop \x00 context"
        )


@pytest.mark.asyncio
async def test_worker_unavailable_fails_closed_without_dangling_command(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    await _settle(provider, handle)
    journal_count = len(repository.list_journal("session-1"))

    empty_registry = WorkerRegistry(repository=repository)
    degraded = PiRuntimeProvider(registry=empty_registry, repository=repository)
    with pytest.raises(PiRuntimeUnavailable):
        await degraded.branch_session(
            "session-1", "entry-1", idempotency_key="branch-idem-3"
        )
    with pytest.raises(PiRuntimeUnavailable):
        await degraded.compact_session("session-1", idempotency_key="compact-idem-3")
    # The worker gate runs before the durable write: nothing was committed.
    assert len(repository.list_journal("session-1")) == journal_count


@pytest.mark.asyncio
async def test_gateway_branch_and_compaction_are_not_service_unavailable(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    await _settle(provider, handle)

    dispatcher = DefaultAgentClientDispatcher(_ProviderSessionService(provider))  # type: ignore[arg-type]
    gateway = AgentClientGateway(repository, dispatcher)
    connection = gateway.connection_from_ticket(
        {
            "user_id": "user-1",
            "workspace_id": "workspace-1",
            "session_id": "session-1",
            "intent": "bind",
            "generation": "generation-1",
        }
    )

    branch_receipt = await gateway.process_command(
        connection,
        _client_command(
            "branch",
            {"target_id": "entry-1", "summarize": True},
            command_id="client-branch-1",
            idempotency_key="client-branch-idem-1",
        ),
    )
    assert branch_receipt.payload.state == "completed"
    assert branch_receipt.payload.error_code is None
    assert branch_receipt.payload.result["status"] == "accepted"
    assert branch_receipt.payload.result["detail"] == "branch"

    compaction_receipt = await gateway.process_command(
        connection,
        _client_command(
            "compaction",
            {"custom_instructions": "keep decisions"},
            command_id="client-compact-1",
            idempotency_key="client-compact-idem-1",
        ),
    )
    assert compaction_receipt.payload.state == "completed"
    assert compaction_receipt.payload.error_code is None
    assert compaction_receipt.payload.result["status"] == "accepted"
    assert compaction_receipt.payload.result["detail"] == "compaction"

    # The durable command ledger replays the receipt without re-executing.
    replay = await gateway.process_command(
        connection,
        _client_command(
            "compaction",
            {"custom_instructions": "keep decisions"},
            command_id="client-compact-1",
            idempotency_key="client-compact-idem-1",
        ),
    )
    assert replay.payload.duplicate is True
    assert replay.payload.result["status"] == "accepted"

    error_codes = {
        row.error_code
        for row in (branch_receipt.payload, compaction_receipt.payload, replay.payload)
    }
    assert "branch_service_unavailable" not in error_codes
    assert "compaction_service_unavailable" not in error_codes
