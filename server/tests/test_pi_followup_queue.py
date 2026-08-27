from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.pi_provider import PiRuntimeProvider, PiRuntimeSelectionError
from agent_runtime.protocol import QueueAcceptedFrame, QueueConsumedFrame, decode_frame
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository

from tests.test_pi_steering_queue import (
    _FakeCloudProviderRepository,
    _queue_frame,
    _runtime,
    _start,
)

NOW = datetime(2026, 8, 8, 4, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a stable, non-secret provider record for native Pi grants."""

    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


@pytest.mark.asyncio
async def test_followup_is_persisted_with_distinct_kind_and_worker_ack_path(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)

    accepted = await provider.enqueue_followup(
        "session-1",
        "After that, summarize the evidence.",
        idempotency_key="followup-idem-1",
    )
    assert accepted["kind"] == "followup"
    assert accepted["state"] == "accepted"
    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert outbound.type.value == "runtime.enqueue_followup"
    assert outbound.payload.followup.command_id == accepted["command_id"]

    accepted_frame = _queue_frame(
        QueueAcceptedFrame, accepted, turn_id=handle.turn_id, sequence=0
    )
    consumed_frame = _queue_frame(
        QueueConsumedFrame, accepted, turn_id=handle.turn_id, sequence=1
    )
    await provider.handle_frame(accepted_frame, runtime_instance_id="runtime-1")
    await provider.handle_frame(consumed_frame, runtime_instance_id="runtime-1")

    row = repository.get_queue("session-1", accepted["queue_entry_id"])
    assert row["kind"] == "followup"
    assert row["state"] == "consumed"
    assert [
        event["event_type"] for event in repository.list_journal("session-1")
    ].count("queue.consumed") == 1


@pytest.mark.asyncio
async def test_followup_requires_active_explicit_pi_build_turn(tmp_path: Path) -> None:
    db_path = str(tmp_path / "inactive-followup.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "No turn",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "tool_projection": {"application": "controlled", "allowed_tools": []},
            },
        }
    )
    repository = AgentRuntimeRepository(db_path)
    registry = WorkerRegistry(repository=repository)
    provider = PiRuntimeProvider(registry=registry, repository=repository)

    with pytest.raises(PiRuntimeSelectionError, match="active"):
        await provider.enqueue_followup("session-1", "This must fail closed.")


@pytest.mark.asyncio
async def test_followup_rejects_non_build_pi_projection(tmp_path: Path) -> None:
    db_path = str(tmp_path / "train-followup.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "running",
            "title": "Train mode",
            "metadata": {"runtime_provider": "pi", "task_mode": "train"},
        }
    )
    repository = AgentRuntimeRepository(db_path)
    registry = WorkerRegistry(repository=repository)
    provider = PiRuntimeProvider(registry=registry, repository=repository)

    with pytest.raises(PiRuntimeSelectionError, match="Build"):
        await provider.enqueue_followup("session-1", "Must not enter Train mode.")
