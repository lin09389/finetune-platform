from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent_runtime.contracts import (
    RuntimeCapabilities,
    RuntimeIdentity,
    platform_session_state_digest,
)
from agent_runtime.pi_provider import PiRuntimeProvider
from agent_runtime.protocol import (
    FrameType,
    LifecyclePayload,
    TurnStartedFrame,
    decode_frame,
)
from agent_runtime.recovery import classify_pi_recovery
from agent_runtime.reducer import replay_events
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.resource_manifest import build_trusted_resource_manifest
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.models import AgentPromptRequest
from agent_session.repository import AgentSessionRepository
from agent_session.service import AgentSessionService
from fastapi import BackgroundTasks

from core.db_manager import get_db_pool

NOW = datetime(2026, 8, 9, 4, 0, tzinfo=UTC)


class _FakeCloudProviderRepository:
    """Grant assembly source: stable non-secret test credentials only."""

    def get(self, provider_id: str) -> dict[str, object]:
        return {
            "api_key": "recovery-test-grant-secret",
            "base_url": "http://127.0.0.1:9/v1",
            "interface_format": "openai",
        }


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


def _session(
    db_path: str, *, status: str = "idle", tmp_path: Path | None = None
) -> AgentSessionRepository:
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": status,
            "title": "Pi restart recovery",
            "provider": "openai",
            "model": "persisted-model",
            **({"project_path": str(tmp_path)} if tmp_path is not None else {}),
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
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
    return sessions


def _worker(
    registry: WorkerRegistry, instance_id: str, process_binding_id: str
) -> None:
    grant = registry.bootstrap(
        identity=RuntimeIdentity(
            runtime_name="pi",
            runtime_version="0.83.0",
            instance_id=instance_id,
            process_binding_id=process_binding_id,
        ),
        capabilities=RuntimeCapabilities(),
    )
    registry.register(
        identity=grant.identity,
        capabilities=grant.capabilities,
        token=grant.token.reveal(),
        connection_id=f"connection-{instance_id}",
    )


def _pop_grant_then_restore(connection) -> object:
    """start/restore push the session model grant ahead of the command."""
    grant = decode_frame(connection.pop_outbound(0.1))
    assert grant.type is FrameType.MODEL_GRANT
    return decode_frame(connection.pop_outbound(0.1))


async def _start_turn(tmp_path: Path, *, snapshot: bool = True):
    db_path = str(tmp_path / "pi-restart.db")
    _session(db_path, tmp_path=tmp_path)
    repository = AgentRuntimeRepository(db_path)
    registry_a = WorkerRegistry(repository=repository)
    _worker(registry_a, "runtime-a", "process-a")
    provider_a = PiRuntimeProvider(registry=registry_a, repository=repository)
    handle = await provider_a.start_turn(
        "session-1", "Continue the interrupted Pi turn."
    )
    started = _pop_grant_then_restore(registry_a.require("runtime-a").connection)
    assert started.type is FrameType.RUNTIME_START_TURN

    if snapshot:
        journal = repository.list_journal("session-1")
        state = replay_events(journal, session_id="session-1")
        repository.save_snapshot(
            session_id="session-1",
            snapshot_id="snapshot-1",
            sequence=int(state["sequence"]),
            state=state,
        )
    return db_path, repository, handle


def test_pi_recovery_classifier_has_stable_fail_closed_categories() -> None:
    assert classify_pi_recovery(
        has_start_command=True,
        has_snapshot=True,
        snapshot_valid=True,
        worker_ready=False,
    ) == {
        "classification": "wait_for_worker",
        "reason_code": "worker_unavailable",
        "action": "wait_for_compatible_worker",
        "auto_retry": False,
    }
    assert (
        classify_pi_recovery(
            has_start_command=True,
            has_snapshot=True,
            snapshot_valid=True,
            worker_ready=True,
        )["classification"]
        == "recoverable"
    )
    assert (
        classify_pi_recovery(
            has_start_command=True,
            has_snapshot=False,
        )["reason_code"]
        == "missing_snapshot"
    )
    assert (
        classify_pi_recovery(
            terminal=True,
            has_start_command=True,
            has_snapshot=True,
        )["classification"]
        == "terminal"
    )
    assert (
        classify_pi_recovery(
            has_start_command=True,
            has_snapshot=True,
            snapshot_valid=True,
            worker_ready=True,
            worker_compatible=False,
        )["reason_code"]
        == "incompatible_worker"
    )
    assert (
        classify_pi_recovery(
            has_start_command=True,
            has_snapshot=True,
            snapshot_valid=True,
            worker_ready=True,
            unknown_mutating_invocation=True,
        )["reason_code"]
        == "unknown_mutation_outcome"
    )
    assert (
        classify_pi_recovery(
            has_start_command=True,
            has_snapshot=True,
            snapshot_valid=True,
            worker_ready=True,
            recovery_timed_out=True,
        )["reason_code"]
        == "recovery_timeout"
    )
    assert (
        classify_pi_recovery(
            has_start_command=True,
            has_snapshot=True,
            snapshot_valid=True,
            snapshot_sequence_valid=False,
        )["reason_code"]
        == "snapshot_sequence_mismatch"
    )
    assert classify_pi_recovery(
        has_start_command=True,
        has_snapshot=True,
        snapshot_valid=True,
        worker_ready=True,
        pending_approval=True,
    ) == {
        "classification": "recoverable",
        "reason_code": "pending_approval",
        "action": "restore_pending_approval",
        "auto_retry": False,
    }


@pytest.mark.asyncio
async def test_restarted_provider_sends_one_deterministic_restore_before_continuation(
    tmp_path: Path,
) -> None:
    db_path, repository, handle = await _start_turn(tmp_path)

    # API/Worker process A disappears.  Process B has a new registry and a new
    # authenticated worker, but it reads the same SQLite authority.
    registry_b = WorkerRegistry(repository=repository)
    _worker(registry_b, "runtime-b", "process-b")
    provider_b = PiRuntimeProvider(registry=registry_b, repository=repository)

    startup = provider_b.prepare_restart_recovery("session-1")
    assert startup["classification"] == "wait_for_worker"
    startup_session = AgentSessionRepository(db_path).get_session("session-1")
    assert startup_session is not None
    assert startup_session["metadata"]["pi_recovery"]["state"] == "recovering"

    first = await provider_b.recover_for_worker("runtime-b", timeout=None)
    assert first["sent"] == 1
    restored = _pop_grant_then_restore(registry_b.require("runtime-b").connection)
    assert restored.type is FrameType.RUNTIME_RESTORE
    restore_payload = restored.payload
    assert restored.session_id == "session-1"
    assert restore_payload.restore_sequence == 0
    assert restore_payload.snapshot_ref is not None
    assert restore_payload.snapshot_ref.ref_id == "snapshot-1"
    assert restore_payload.snapshot_ref.digest_sha256
    assert restored.operation_id

    # A second reconnect/reconciliation sees the same committed operation and
    # cannot enqueue another restore frame.
    second = await provider_b.recover_for_worker("runtime-b", timeout=None)
    assert second["sent"] == 0
    with pytest.raises(TimeoutError):
        registry_b.require("runtime-b").connection.pop_outbound(0.05)

    restore_commands = [
        item
        for item in repository.list_journal("session-1")
        if item["event_type"] == "runtime.command.accepted"
        and item["payload"].get("operation_type") == "runtime.restore"
    ]
    assert len(restore_commands) == 1
    assert restore_commands[0]["operation_id"] == restored.operation_id

    await provider_b.handle_frame(
        TurnStartedFrame(
            frame_id="turn-started-after-restore",
            correlation_id=handle.turn_id,
            session_id="session-1",
            operation_id=handle.operation_id,
            sequence=1,
            sent_at=NOW,
            payload=LifecyclePayload(turn_id=handle.turn_id),
        ),
        runtime_instance_id="runtime-b",
    )
    session = AgentSessionRepository(db_path).get_session("session-1")
    assert session is not None
    assert session["status"] == "running"
    assert session["metadata"]["pi_recovery"]["state"] == "recovered"


@pytest.mark.asyncio
async def test_restart_restore_carries_atomically_committed_pi_compaction_state(
    tmp_path: Path,
) -> None:
    db_path, repository, handle = await _start_turn(tmp_path)
    # The restore fails closed unless the persisted state carries the digest
    # of the manifest actually compiled from the session facts.
    session_row = AgentSessionRepository(db_path).get_session("session-1")
    manifest_binding = build_trusted_resource_manifest(session_row)
    compacted_state = {
        "contract_kind": "event",
        "schema_version": "platform.session-state.v1",
        "session_id": "session-1",
        "operation_id": handle.operation_id,
        "turn_id": handle.turn_id,
        "leaf_id": "compaction-1",
        "entries": [
            {
                "id": "user-1",
                "parentId": None,
                "type": "message",
                "timestamp": "2026-08-09T04:00:00Z",
                "message": {"role": "user", "content": "before compaction"},
            },
            {
                "id": "compaction-1",
                "parentId": "user-1",
                "type": "compaction",
                "timestamp": "2026-08-09T04:00:01Z",
                "summary": "compaction summary ref",
                "firstKeptEntryId": "user-1",
                "tokensBefore": 42,
            },
        ],
        "branch": [],
        "tree": [],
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
        "thinking_level": "medium",
        "resource_manifest_digest": manifest_binding.manifest.manifest_digest,
        "tools": [],
        "workspace_id": "workspace-1",
        "approval_policy_version": "approval.v1",
    }
    write = repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-compaction-state-1",
        operation_id=handle.operation_id,
        phase="compacted",
        native_event="compaction_end",
        state=compacted_state,
        state_digest=platform_session_state_digest(compacted_state),
    )
    assert write.duplicate is False

    registry_b = WorkerRegistry(repository=repository)
    _worker(registry_b, "runtime-compaction-recovery", "process-compaction-recovery")
    provider_b = PiRuntimeProvider(registry=registry_b, repository=repository)
    provider_b.prepare_restart_recovery("session-1")

    result = await provider_b.recover_for_worker(
        "runtime-compaction-recovery", timeout=None
    )
    assert result["sent"] == 1
    restored = _pop_grant_then_restore(
        registry_b.require("runtime-compaction-recovery").connection
    )
    assert restored.type is FrameType.RUNTIME_RESTORE
    assert restored.payload.session_state is not None
    assert restored.payload.session_state.leaf_id == "compaction-1"
    assert restored.payload.session_state.entries[-1]["type"] == "compaction"
    assert restored.payload.session_state.thinking_level == "medium"


@pytest.mark.asyncio
async def test_recovering_pi_session_rejects_expired_lease_takeover_before_restore(
    tmp_path: Path,
) -> None:
    db_path, repository, handle = await _start_turn(tmp_path)
    sessions = AgentSessionRepository(db_path)
    old_lease = sessions.acquire_prompt_lease(
        session_id="session-1",
        prompt_id="prompt-old",
        command_id="command-old",
        owner_instance_id="api-process-a",
        payload={"content": "Continue the interrupted Pi turn."},
        now=NOW,
        lease_seconds=1,
    )["lease"]

    registry_b = WorkerRegistry(repository=repository)
    _worker(registry_b, "runtime-b", "process-b")
    provider_b = PiRuntimeProvider(registry=registry_b, repository=repository)
    provider_b.prepare_restart_recovery("session-1")

    service_b = AgentSessionService(sessions, model_call=lambda _messages: "done")
    response = service_b.start_prompt_background(
        "session-1",
        AgentPromptRequest(
            content="Start a competing prompt", command_id="command-new"
        ),
        BackgroundTasks(),
    )

    assert response.metadata["prompt_admission_status"] == "busy"
    assert response.metadata["prompt_admission_reason"] == "prompt_session_active"
    assert sessions.get_prompt_lease("session-1")["command_id"] == "command-old"

    restored = await provider_b.recover_for_worker("runtime-b", timeout=None)
    assert restored["sent"] == 1
    frame = _pop_grant_then_restore(registry_b.require("runtime-b").connection)
    assert frame.type is FrameType.RUNTIME_RESTORE
    await provider_b.handle_frame(
        TurnStartedFrame(
            frame_id="turn-started-after-cross-track-restore",
            correlation_id=handle.turn_id,
            session_id="session-1",
            operation_id=handle.operation_id,
            sequence=1,
            sent_at=NOW,
            payload=LifecyclePayload(turn_id=handle.turn_id),
        ),
        runtime_instance_id="runtime-b",
    )

    late_old_owner = sessions.release_prompt_lease(
        session_id="session-1",
        prompt_id="prompt-old",
        command_id="command-old",
        owner_instance_id="api-process-a",
        attempt=int(old_lease["attempt"]),
        state="completed",
        now=NOW + timedelta(seconds=2),
    )
    assert late_old_owner["status"] == "expired"
    assert sessions.get_prompt_lease("session-1")["state"] == "active"


@pytest.mark.asyncio
async def test_missing_snapshot_fails_closed_without_restore(tmp_path: Path) -> None:
    db_path, repository, _ = await _start_turn(tmp_path, snapshot=False)
    registry_b = WorkerRegistry(repository=repository)
    _worker(registry_b, "runtime-b", "process-b")
    provider_b = PiRuntimeProvider(registry=registry_b, repository=repository)

    result = await provider_b.recover_for_worker("runtime-b", timeout=None)

    assert result["manual_review"] == 1
    with pytest.raises(TimeoutError):
        registry_b.require("runtime-b").connection.pop_outbound(0.05)
    session = AgentSessionRepository(db_path).get_session("session-1")
    assert session is not None
    assert session["status"] == "needs_manual_review"
    assert session["metadata"]["pi_recovery"]["reason_code"] == "missing_snapshot"
    assert session["metadata"]["next_action"] == "review_pi_recovery"


@pytest.mark.asyncio
async def test_corrupt_snapshot_fails_closed_without_restore(tmp_path: Path) -> None:
    db_path, repository, _ = await _start_turn(tmp_path)
    with get_db_pool(db_path).get_connection() as conn:
        conn.execute(
            "UPDATE agent_runtime_snapshots SET state_digest = ? WHERE snapshot_id = ?",
            ("0" * 64, "snapshot-1"),
        )
    registry_b = WorkerRegistry(repository=repository)
    _worker(registry_b, "runtime-b", "process-b")
    provider_b = PiRuntimeProvider(registry=registry_b, repository=repository)

    result = await provider_b.recover_for_worker("runtime-b", timeout=None)

    assert result["manual_review"] == 1
    session = AgentSessionRepository(db_path).get_session("session-1")
    assert session is not None
    assert session["status"] == "needs_manual_review"
    assert (
        session["metadata"]["pi_recovery"]["reason_code"] == "snapshot_digest_mismatch"
    )


@pytest.mark.asyncio
async def test_restore_timeout_fails_closed_after_one_delivery(tmp_path: Path) -> None:
    db_path, repository, _ = await _start_turn(tmp_path)
    registry_b = WorkerRegistry(repository=repository)
    _worker(registry_b, "runtime-b", "process-b")
    provider_b = PiRuntimeProvider(registry=registry_b, repository=repository)

    result = await provider_b.recover_for_worker("runtime-b", timeout=0.01)
    assert result["sent"] == 1
    restored = _pop_grant_then_restore(registry_b.require("runtime-b").connection)
    assert restored.type is FrameType.RUNTIME_RESTORE

    await asyncio.sleep(0.05)
    session = AgentSessionRepository(db_path).get_session("session-1")
    assert session is not None
    assert session["status"] == "needs_manual_review"
    assert session["metadata"]["pi_recovery"]["reason_code"] == "recovery_timeout"
    with pytest.raises(TimeoutError):
        registry_b.require("runtime-b").connection.pop_outbound(0.02)
