"""Task 3B tests for the live Pi worker registry and bounded transport."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.contracts import (
    CancellationRequest,
    CancelReason,
    Heartbeat,
    RuntimeAcknowledgement,
    RuntimeCapabilities,
    RuntimeIdentity,
)
from agent_runtime.protocol import (
    CancelFrame,
    CancelPayload,
    FrameType,
    HeartbeatFrame,
    HeartbeatPayload,
    LifecyclePayload,
    ProtocolError,
    RuntimeAckFrame,
    RuntimeAckPayload,
    TurnStartedFrame,
    encode_frame,
)
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import (
    PI_RUNTIME_VERSION,
    PI_TO_PYTHON_FRAME_TYPES,
    PYTHON_TO_PI_FRAME_TYPES,
    JournalAuthorityError,
    WorkerBackpressureError,
    WorkerIdentityConflict,
    WorkerNotReadyError,
    WorkerRegistry,
    WorkerTokenError,
)
from agent_session.repository import AgentSessionRepository

NOW = datetime(2026, 8, 2, 4, 0, tzinfo=UTC)


def identity(instance_id: str = "runtime-1", binding_id: str = "process-1") -> RuntimeIdentity:
    return RuntimeIdentity(
        runtime_name="pi",
        runtime_version=PI_RUNTIME_VERSION,
        instance_id=instance_id,
        process_binding_id=binding_id,
    )


def heartbeat(instance_id: str = "runtime-1", sequence: int = 0) -> HeartbeatFrame:
    return HeartbeatFrame(
        frame_id=f"heartbeat-{sequence}",
        correlation_id=f"heartbeat-correlation-{sequence}",
        session_id="runtime-session",
        operation_id="runtime-heartbeat",
        sequence=sequence,
        sent_at=NOW,
        payload=HeartbeatPayload(
            heartbeat=Heartbeat(
                runtime_instance_id=instance_id,
                sequence=sequence,
                sent_at=NOW,
            )
        ),
    )


def cancel_frame(frame_id: str = "frame-1") -> CancelFrame:
    return CancelFrame(
        frame_id=frame_id,
        correlation_id="correlation-1",
        session_id="session-1",
        operation_id="operation-1",
        sequence=0,
        sent_at=NOW,
        payload=CancelPayload(
            cancel=CancellationRequest(
                operation_id="operation-1",
                session_id="session-1",
                target_operation_id="target-1",
                reason=CancelReason.USER,
                idempotency_key="idempotency-1",
                requested_at=NOW,
            )
        ),
    )


def ack_frame(sequence: int = 0) -> RuntimeAckFrame:
    return RuntimeAckFrame(
        frame_id=f"ack-{sequence}",
        correlation_id=f"ack-correlation-{sequence}",
        session_id="session-1",
        operation_id="operation-1",
        sequence=sequence,
        sent_at=NOW,
        payload=RuntimeAckPayload(
            ack=RuntimeAcknowledgement(
                operation_id="operation-1",
                session_id="session-1",
                accepted=True,
                ack_for_type="runtime.cancel",
                acknowledged_at=NOW,
            )
        ),
    )


def lifecycle_frame(sequence: int = 0) -> TurnStartedFrame:
    return TurnStartedFrame(
        frame_id=f"turn-started-{sequence}",
        correlation_id=f"turn-correlation-{sequence}",
        session_id="session-1",
        operation_id="operation-1",
        sequence=sequence,
        sent_at=NOW,
        payload=LifecyclePayload(turn_id="turn-1"),
    )


def test_registry_registers_one_strict_sequential_worker() -> None:
    registry = WorkerRegistry()
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())

    registration = registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-1",
    )

    assert registration.identity.instance_id == "runtime-1"
    assert registration.capabilities.tool_execution == "sequential"
    assert registration.schedulable is True
    assert registry.get("runtime-1") is registration


def test_runtime_frame_direction_matrix_is_exhaustive_and_disjoint() -> None:
    assert not (PI_TO_PYTHON_FRAME_TYPES & PYTHON_TO_PI_FRAME_TYPES)
    assert frozenset(FrameType) == PI_TO_PYTHON_FRAME_TYPES | PYTHON_TO_PI_FRAME_TYPES


def test_registry_rejects_concurrent_duplicate_and_bad_token() -> None:
    registry = WorkerRegistry()
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())

    def register(connection_id: str) -> object:
        try:
            return registry.register(
                identity=worker.identity,
                capabilities=worker.capabilities,
                token=worker.token.reveal(),
                connection_id=connection_id,
            )
        except Exception as exc:  # noqa: BLE001 - assert the stable registry error below
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(register, ("connection-1", "connection-2")))
    assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, WorkerIdentityConflict) for outcome in outcomes) == 1

    with pytest.raises(WorkerIdentityConflict, match="active connection"):
        registry.register(
            identity=worker.identity,
            capabilities=worker.capabilities,
            token=worker.token.reveal(),
            connection_id="connection-2",
        )
    with pytest.raises(WorkerTokenError, match="authentication failed"):
        registry.register(
            identity=worker.identity,
            capabilities=worker.capabilities,
            token="wrong-token",
            connection_id="connection-2",
        )


def test_registry_rejects_incompatible_identity_and_capabilities() -> None:
    registry = WorkerRegistry()
    with pytest.raises(WorkerNotReadyError, match="Pi runtime version"):
        registry.bootstrap(
            identity=RuntimeIdentity(
                runtime_name="pi",
                runtime_version="0.82.0",
                instance_id="runtime-1",
                process_binding_id="process-1",
            ),
            capabilities=RuntimeCapabilities(),
        )

    with pytest.raises(WorkerNotReadyError, match="sequential"):
        registry.validate_capabilities(
            RuntimeCapabilities.model_construct(
                protocol_version="agent.pi.runtime.v1",
                tool_execution="parallel",
                supports_steering=True,
                supports_followup=True,
                supports_approval_resume=True,
                supports_snapshots=True,
            )
        )


def test_same_process_binding_reconnects_but_new_binding_revokes_old_token() -> None:
    registry = WorkerRegistry()
    first = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registry.register(
        identity=first.identity,
        capabilities=first.capabilities,
        token=first.token.reveal(),
        connection_id="connection-1",
    )
    registry.disconnect("runtime-1", "connection-1")

    reconnected = registry.register(
        identity=first.identity,
        capabilities=first.capabilities,
        token=first.token.reveal(),
        connection_id="connection-2",
    )
    assert reconnected.schedulable is True

    second = registry.bootstrap(
        identity=identity(binding_id="process-2"),
        capabilities=RuntimeCapabilities(),
    )
    replacement = registry.register(
        identity=second.identity,
        capabilities=second.capabilities,
        token=second.token.reveal(),
        connection_id="connection-3",
    )
    assert registry.get("runtime-1") is replacement
    with pytest.raises(WorkerTokenError):
        registry.verify_token(first.identity, first.token.reveal())


def test_heartbeat_timeout_makes_worker_unschedulable_and_cleans_it_up() -> None:
    current = [100.0]
    registry = WorkerRegistry(clock=lambda: current[0], heartbeat_timeout=5.0)
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registration = registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-1",
    )
    current[0] = 103.0
    registry.record_heartbeat("runtime-1", sequence=1)
    current[0] = 109.0

    stale = registry.cleanup_stale()

    assert stale == ("runtime-1",)
    assert registration.schedulable is False
    assert registry.get("runtime-1") is None
    # A heartbeat cleanup removes the stale connection but keeps the same
    # process binding's grant so a network reconnect can recover. A new
    # process binding is the token-rotation boundary.
    registry.verify_token(worker.identity, worker.token.reveal())
    recovered = registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-recovered",
    )
    assert recovered.schedulable is True


def test_bounded_inbound_and_outbound_queues_fail_with_retryable_backpressure() -> None:
    registry = WorkerRegistry(inbound_queue_limit=1, outbound_queue_limit=1)
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-1",
    )

    registry.enqueue_outbound("runtime-1", ack_frame())
    with pytest.raises(WorkerBackpressureError) as outbound_error:
        registry.enqueue_outbound("runtime-1", ack_frame(sequence=1))
    assert outbound_error.value.code == "RUNTIME_BACKPRESSURE"
    assert outbound_error.value.retryable is True

    raw = encode_frame(lifecycle_frame())
    registry.enqueue_inbound("runtime-1", raw)
    with pytest.raises(WorkerBackpressureError) as inbound_error:
        registry.enqueue_inbound("runtime-1", raw)
    assert inbound_error.value.code == "RUNTIME_BACKPRESSURE"
    assert inbound_error.value.retryable is True


def test_heartbeat_updates_liveness_without_filling_application_queue() -> None:
    registry = WorkerRegistry()
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-1",
    )

    registry.enqueue_inbound("runtime-1", encode_frame(heartbeat()))

    assert registry.get("runtime-1").last_heartbeat_at is not None
    with pytest.raises(TimeoutError):
        registry.pop_inbound("runtime-1", timeout=0.01)


def test_replaced_socket_cannot_write_into_or_refresh_the_new_connection() -> None:
    current = [100.0]
    registry = WorkerRegistry(clock=lambda: current[0])
    first = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registry.register(
        identity=first.identity,
        capabilities=first.capabilities,
        token=first.token.reveal(),
        connection_id="connection-old",
    )
    second = registry.bootstrap(
        identity=identity(binding_id="process-2"),
        capabilities=RuntimeCapabilities(),
    )
    replacement = registry.register(
        identity=second.identity,
        capabilities=second.capabilities,
        token=second.token.reveal(),
        connection_id="connection-new",
    )
    current[0] = 101.0

    with pytest.raises(WorkerIdentityConflict, match="replaced"):
        registry.enqueue_inbound(
            "runtime-1",
            encode_frame(heartbeat()),
            connection_id="connection-old",
        )

    assert replacement.last_heartbeat_at == 100.0
    registry.enqueue_inbound(
        "runtime-1",
        encode_frame(heartbeat()),
        connection_id="connection-new",
    )
    assert replacement.last_heartbeat_at == 101.0


def test_transport_rejects_frames_sent_in_the_wrong_direction() -> None:
    registry = WorkerRegistry()
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-1",
    )

    with pytest.raises(Exception, match="direction"):
        registry.enqueue_inbound("runtime-1", encode_frame(ack_frame()))
    with pytest.raises(Exception, match="direction"):
        registry.enqueue_outbound("runtime-1", heartbeat())


def test_transport_uses_strict_frame_codec_and_rejects_unready_turn_execution() -> None:
    registry = WorkerRegistry()
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-1",
    )
    with pytest.raises(ProtocolError):
        registry.enqueue_inbound("runtime-1", b"{\"type\":\"unknown\"}")

    with pytest.raises(WorkerNotReadyError, match="Task 3C/Task 4"):
        registry.reject_unimplemented_type(FrameType.RUNTIME_START_TURN)


def test_command_send_requires_the_task_2_sqlite_journal(tmp_path: Path) -> None:
    db_path = str(tmp_path / "runtime.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi worker",
            "metadata": {},
        }
    )
    repository = AgentRuntimeRepository(db_path)
    registry = WorkerRegistry(repository=repository)
    worker = registry.bootstrap(identity=identity(), capabilities=RuntimeCapabilities())
    registry.register(
        identity=worker.identity,
        capabilities=worker.capabilities,
        token=worker.token.reveal(),
        connection_id="connection-1",
    )

    with pytest.raises(JournalAuthorityError):
        registry.send_command("runtime-1", cancel_frame())
    with pytest.raises(JournalAuthorityError):
        registry.enqueue_outbound("runtime-1", cancel_frame())

    repository.accept_command(
        session_id="session-1",
        frame_id="frame-1",
        operation_id="operation-1",
        idempotency_key="idempotency-1",
        operation_type="runtime.cancel",
        payload={"target_operation_id": "target-1"},
        sequence=0,
    )
    registry.send_command("runtime-1", cancel_frame())
    assert json.loads(registry.pop_outbound("runtime-1"))['type'] == "runtime.cancel"
