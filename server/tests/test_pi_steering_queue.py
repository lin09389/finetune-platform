from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.contracts import RuntimeCapabilities, RuntimeIdentity
from agent_runtime.intervention import PiInterventionOverloaded
from agent_runtime.pi_provider import PiRuntimeProvider
from agent_runtime.protocol import QueueAcceptedFrame, QueueConsumedFrame, decode_frame
from agent_runtime.repository import AgentRuntimeRepository, RuntimeIdentityConflict
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository

NOW = datetime(2026, 8, 8, 4, 0, tzinfo=UTC)


class _FakeCloudProviderRepository:
    """Grant assembly source: stable non-secret test credentials only."""

    def get(self, provider_id: str) -> dict[str, object]:
        return {
            "api_key": "steering-test-grant-secret",
            "base_url": "http://127.0.0.1:9/v1",
            "interface_format": "openai",
        }


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


def _runtime(
    tmp_path: Path,
    *,
    max_pending_queue_entries: int = 64,
) -> tuple[AgentRuntimeRepository, WorkerRegistry, PiRuntimeProvider]:
    db_path = str(tmp_path / "pi-steering.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi steering",
            "provider": "openai",
            "model": "persisted-model",
            "project_path": str(tmp_path),
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "tool_projection": {"application": "controlled", "allowed_tools": []},
                "pi_adapter_facts": {
                    "model": {
                        "schemaVersion": "platform.model.v1",
                        "provider": "python-provider",
                        "modelId": "persisted-model",
                        "api": "openai-completions",
                        "name": "Persisted model",
                        "reasoning": False,
                        "input": ["text"],
                        "contextWindow": 4096,
                        "maxTokens": 512,
                    },
                    "workspace": {"workspaceId": "workspace-1"},
                    "approval": {"policyVersion": "approval.v1"},
                    "resources": {
                        "schemaVersion": "platform.resource-manifest.v1",
                        "resources": [],
                    },
                },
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
    provider = PiRuntimeProvider(
        registry=registry,
        repository=repository,
        max_pending_queue_entries=max_pending_queue_entries,
    )
    return repository, registry, provider


async def _start(
    provider: PiRuntimeProvider,
    registry: WorkerRegistry,
) -> object:
    handle = await provider.start_turn("session-1", "Inspect the repository.")
    connection = registry.require("runtime-1").connection
    # start_turn pushes the session model grant ahead of the turn command.
    assert b"model.grant" in connection.pop_outbound(0.1)
    assert b"runtime.start_turn" in connection.pop_outbound(0.1)
    return handle


def _queue_frame(
    frame_type: type, row: dict[str, object], *, turn_id: str, sequence: int
):
    payload = {
        "turn_id": turn_id,
        "queue_entry_id": row["queue_entry_id"],
        "command_id": row["command_id"],
        "idempotency_key": row["idempotency_key"],
        "kind": row["kind"],
        "state": "accepted" if frame_type is QueueAcceptedFrame else "consumed",
    }
    return frame_type(
        frame_id=f"worker-queue-{sequence}-{payload['state']}",
        correlation_id=str(row["queue_entry_id"]),
        session_id="session-1",
        operation_id=str(row["operation_id"]),
        sequence=sequence,
        sent_at=NOW,
        payload=payload,
    )


@pytest.mark.asyncio
async def test_steering_is_durable_before_send_and_consumed_once(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)

    accepted = await provider.enqueue_steering(
        "session-1",
        "Focus on the failing tests.",
        idempotency_key="steer-idem-1",
    )
    assert accepted["state"] == "accepted"
    assert accepted["kind"] == "steering"
    assert accepted["idempotency_key"] == "steer-idem-1"
    assert (
        repository.list_journal("session-1")[1]["event_type"]
        == "runtime.command.accepted"
    )

    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert outbound.type.value == "runtime.enqueue_steering"
    assert outbound.payload.steering.command_id == accepted["command_id"]
    assert outbound.payload.steering.text == "Focus on the failing tests."

    await provider.handle_frame(
        _queue_frame(QueueAcceptedFrame, accepted, turn_id=handle.turn_id, sequence=0),
        runtime_instance_id="runtime-1",
    )
    assert (
        repository.get_queue("session-1", accepted["queue_entry_id"])["state"]
        == "accepted"
    )

    consumed = _queue_frame(
        QueueConsumedFrame, accepted, turn_id=handle.turn_id, sequence=1
    )
    await provider.handle_frame(consumed, runtime_instance_id="runtime-1")
    consumed_row = repository.get_queue("session-1", accepted["queue_entry_id"])
    assert consumed_row["state"] == "consumed"
    journal_count = len(repository.list_journal("session-1"))

    # Re-delivering the exact frame is harmless and must not create a second
    # transition or cause the consumed message to be sent again.
    await provider.handle_frame(consumed, runtime_instance_id="runtime-1")
    assert len(repository.list_journal("session-1")) == journal_count
    assert (
        repository.get_queue("session-1", accepted["queue_entry_id"])["state"]
        == "consumed"
    )


@pytest.mark.asyncio
async def test_queue_ack_rejects_wrong_runtime_or_turn_correlation(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    accepted = await provider.enqueue_steering(
        "session-1",
        "Correlation must remain bound.",
        idempotency_key="steer-idem-correlation",
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)

    with pytest.raises(RuntimeIdentityConflict):
        await provider.handle_frame(
            _queue_frame(
                QueueAcceptedFrame, accepted, turn_id=handle.turn_id, sequence=0
            ),
            runtime_instance_id="runtime-other",
        )
    with pytest.raises(RuntimeIdentityConflict):
        await provider.handle_frame(
            _queue_frame(
                QueueAcceptedFrame, accepted, turn_id="turn-other", sequence=1
            ),
            runtime_instance_id="runtime-1",
        )
    assert (
        repository.get_queue("session-1", accepted["queue_entry_id"])["state"]
        == "accepted"
    )


@pytest.mark.asyncio
async def test_consumed_steering_is_not_replayed_after_provider_restart(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    accepted = await provider.enqueue_steering(
        "session-1", "Use the existing fixture.", idempotency_key="steer-idem-restart"
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)
    await provider.handle_frame(
        _queue_frame(QueueAcceptedFrame, accepted, turn_id=handle.turn_id, sequence=0),
        runtime_instance_id="runtime-1",
    )
    await provider.handle_frame(
        _queue_frame(QueueConsumedFrame, accepted, turn_id=handle.turn_id, sequence=1),
        runtime_instance_id="runtime-1",
    )

    restarted = PiRuntimeProvider(registry=registry, repository=repository)
    replay = await restarted.enqueue_steering(
        "session-1", "Use the existing fixture.", idempotency_key="steer-idem-restart"
    )
    assert replay["queue_entry_id"] == accepted["queue_entry_id"]
    assert replay["state"] == "consumed"
    with pytest.raises(TimeoutError):
        registry.require("runtime-1").connection.pop_outbound(0.02)


@pytest.mark.asyncio
async def test_accepted_steering_is_replayed_after_provider_restart(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    await _start(provider, registry)
    accepted = await provider.enqueue_steering(
        "session-1",
        "Continue from the committed queue.",
        idempotency_key="steer-idem-reconnect",
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)

    restarted = PiRuntimeProvider(registry=registry, repository=repository)
    replay_count = await restarted.replay_pending_interventions("runtime-1")
    assert replay_count == 1
    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert outbound.type.value == "runtime.enqueue_steering"
    assert outbound.payload.steering.queue_entry_id == accepted["queue_entry_id"]


@pytest.mark.asyncio
async def test_reconnect_replay_skips_consumed_interventions(tmp_path: Path) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await _start(provider, registry)
    accepted = await provider.enqueue_steering(
        "session-1",
        "Do not replay this.",
        idempotency_key="steer-idem-consumed-reconnect",
    )
    registry.require("runtime-1").connection.pop_outbound(0.1)
    await provider.handle_frame(
        _queue_frame(QueueConsumedFrame, accepted, turn_id=handle.turn_id, sequence=1),
        runtime_instance_id="runtime-1",
    )

    restarted = PiRuntimeProvider(registry=registry, repository=repository)
    assert await restarted.replay_pending_interventions("runtime-1") == 0
    with pytest.raises(TimeoutError):
        registry.require("runtime-1").connection.pop_outbound(0.02)


@pytest.mark.asyncio
async def test_steering_queue_rejects_overload_and_conflicting_idempotency(
    tmp_path: Path,
) -> None:
    repository, registry, provider = _runtime(tmp_path, max_pending_queue_entries=1)
    await _start(provider, registry)
    first = await provider.enqueue_steering(
        "session-1", "First instruction.", idempotency_key="steer-idem-limit"
    )
    assert first["state"] == "accepted"

    with pytest.raises(PiInterventionOverloaded, match="queue is full"):
        await provider.enqueue_steering(
            "session-1", "Second instruction.", idempotency_key="steer-idem-second"
        )
    with pytest.raises(RuntimeIdentityConflict):
        await provider.enqueue_steering(
            "session-1", "Changed instruction.", idempotency_key="steer-idem-limit"
        )
    assert len(repository.list_queue("session-1")) == 1


def test_steering_admission_rolls_back_after_queue_write_failure(
    tmp_path: Path,
) -> None:
    repository, _, _ = _runtime(tmp_path)

    def inject(step: str) -> None:
        if step == "queue":
            raise RuntimeError("injected after queue")

    with pytest.raises(
        RuntimeError, match="injected after queue"
    ), repository.unit_of_work(failure_injector=inject) as uow:
        uow.enqueue_intervention(
            session_id="session-1",
            frame_id="steering-operation-1",
            operation_id="steering-operation-1",
            idempotency_key="steering-transaction-failure",
            operation_type="runtime.enqueue_steering",
            payload={
                "steering": {
                    "command_id": "steering-command-1",
                    "queue_entry_id": "steering-queue-1",
                    "operation_id": "steering-operation-1",
                    "session_id": "session-1",
                    "text": "transaction failure must roll back",
                    "idempotency_key": "steering-transaction-failure",
                }
            },
            queue={
                "queue_entry_id": "steering-queue-1",
                "command_id": "steering-command-1",
                "idempotency_key": "steering-transaction-failure",
                "kind": "steering",
                "text": "transaction failure must roll back",
                "turn_id": "turn-1",
            },
            max_pending=1,
        )

    assert repository.get_operation("session-1", "steering-operation-1") is None
    assert repository.list_journal("session-1") == []
    assert repository.list_queue("session-1") == []
    assert repository.list_public_outbox("session-1") == []
