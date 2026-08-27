from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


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
from agent_runtime.contracts import (
    PiSessionStateEvent,
    PlatformSessionState,
    RuntimeCapabilities,
    RuntimeIdentity,
    platform_session_state_digest,
)
from agent_runtime.pi_provider import PiRuntimeProvider, RuntimeIdentityConflict
from agent_runtime.protocol import SessionStateFrame, SessionStatePayload
from agent_runtime.repository import (
    AgentRuntimeRepository,
    AgentRuntimeRepositoryError,
    RuntimeSequenceConflict,
)
from agent_runtime.resource_manifest import build_trusted_resource_manifest
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository


def _repository(tmp_path: Path) -> AgentRuntimeRepository:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("# trusted tree context\n", encoding="utf-8")
    db_path = str(tmp_path / "pi-session-tree.db")
    AgentSessionRepository(db_path).create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "running",
            "title": "Pi session tree",
            "project_path": str(workspace),
            "provider": "openai",
            "model": "gpt-test",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "workspace": {"id": "workspace-1", "path": str(workspace)},
                "pi_adapter_facts": {
                    "model": {
                        "schemaVersion": "platform.model.v1",
                        "provider": "openai",
                        "modelId": "gpt-test",
                        "api": "openai-completions",
                        "name": "gpt-test",
                        "reasoning": False,
                        "input": ["text"],
                        "contextWindow": 4096,
                        "maxTokens": 512,
                    },
                    "workspace": {"workspaceId": "workspace-1"},
                    "approval": {"policyVersion": "approval.v1"},
                    "resources": {
                        "schemaVersion": "platform.resource-manifest.v1",
                        "resources": [
                            {
                                "kind": "context",
                                "canonicalReference": "AGENTS.md",
                                "precedence": 0,
                                "trustOrigin": "workspace",
                            }
                        ],
                    },
                },
            },
        }
    )
    return AgentRuntimeRepository(db_path)


def _state() -> dict[str, object]:
    return {
        "contract_kind": "event",
        "schema_version": "platform.session-state.v1",
        "session_id": "session-1",
        "operation_id": "operation-1",
        "turn_id": "turn-1",
        "leaf_id": "entry-2",
        "entries": [
            {
                "id": "entry-1",
                "parentId": None,
                "type": "message",
                "timestamp": "2026-08-09T00:00:00.000Z",
                "message": {
                    "role": "user",
                    "content": "inspect",
                    "details": {
                        "authorization": "Bearer should-not-persist",
                        "path": "C:\\Users\\JHJ\\private.txt",
                    },
                },
            },
            {
                "id": "entry-2",
                "parentId": "entry-1",
                "type": "compaction",
                "timestamp": "2026-08-09T00:00:01.000Z",
                "summary": {
                    "result_ref": {
                        "ref_id": "pi-summary-1",
                        "artifact_kind": "snapshot",
                        "byte_length": 70000,
                        "content_type": "text/plain",
                        "digest_sha256": "a" * 64,
                    }
                },
                "firstKeptEntryId": "entry-1",
                "tokensBefore": 123,
            },
        ],
        "branch": [
            {
                "id": "entry-1",
                "parentId": None,
                "type": "message",
                "timestamp": "2026-08-09T00:00:00.000Z",
                "message": {
                    "role": "user",
                    "content": "inspect",
                    "details": {
                        "authorization": "Bearer should-not-persist",
                        "path": "C:\\Users\\JHJ\\private.txt",
                    },
                },
            },
            {
                "id": "entry-2",
                "parentId": "entry-1",
                "type": "compaction",
                "timestamp": "2026-08-09T00:00:01.000Z",
                "summary": {
                    "result_ref": {
                        "ref_id": "pi-summary-1",
                        "artifact_kind": "snapshot",
                        "byte_length": 70000,
                        "content_type": "text/plain",
                        "digest_sha256": "a" * 64,
                    }
                },
                "firstKeptEntryId": "entry-1",
                "tokensBefore": 123,
            },
        ],
        "tree": [
            {
                "entry": {"id": "entry-1", "parentId": None, "type": "message"},
                "children": [
                    {
                        "entry": {"id": "entry-2", "parentId": "entry-1", "type": "compaction"},
                        "children": [],
                    }
                ],
            }
        ],
        "model": {"provider": "python-provider", "modelId": "persisted-model"},
        "thinking_level": "medium",
        "resource_manifest_digest": "b" * 64,
        "tools": [],
    }


def _provider(tmp_path: Path) -> tuple[AgentRuntimeRepository, WorkerRegistry, PiRuntimeProvider]:
    _workspace, sessions, repository = _resource_session(tmp_path)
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
    return repository, registry, PiRuntimeProvider(
        registry=registry,
        repository=repository,
        session_repository=sessions,
    )


def _resource_session(tmp_path: Path) -> tuple[Path, AgentSessionRepository, AgentRuntimeRepository]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("# trusted recovery context\n", encoding="utf-8")
    db_path = str(tmp_path / "pi-resource-recovery.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi resource recovery",
            "project_path": str(workspace),
            "provider": "openai",
            "model": "gpt-test",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "workspace": {"id": "workspace-1", "path": str(workspace)},
                "pi_adapter_facts": {
                    "model": {
                        "schemaVersion": "platform.model.v1",
                        "provider": "openai",
                        "modelId": "gpt-test",
                        "api": "openai-completions",
                        "name": "gpt-test",
                        "reasoning": False,
                        "input": ["text"],
                        "contextWindow": 4096,
                        "maxTokens": 512,
                    },
                    "workspace": {"workspaceId": "workspace-1"},
                    "approval": {"policyVersion": "approval.v1"},
                    "resources": {
                        "schemaVersion": "platform.resource-manifest.v1",
                        "resources": [
                            {
                                "kind": "context",
                                "canonicalReference": "AGENTS.md",
                                "precedence": 0,
                                "trustOrigin": "workspace",
                            }
                        ],
                    },
                },
            },
        }
    )
    return workspace, sessions, AgentRuntimeRepository(db_path)


def _resource_state(handle: object, manifest_digest: str) -> dict[str, object]:
    operation_id = str(handle.operation_id)
    turn_id = str(handle.turn_id)
    user = {
        "id": "resource-user",
        "parentId": None,
        "type": "message",
        "timestamp": "2026-08-09T00:00:00.000Z",
        "message": {"role": "user", "content": "restore workspace context"},
    }
    return {
        "contract_kind": "event",
        "schema_version": "platform.session-state.v1",
        "session_id": "session-1",
        "operation_id": operation_id,
        "turn_id": turn_id,
        "leaf_id": "resource-user",
        "entries": [user],
        "branch": [user],
        "tree": [{"entry": {"id": "resource-user", "parentId": None, "type": "message"}, "children": []}],
        "model": {
            "schemaVersion": "platform.model.v1",
            "provider": "openai",
            "modelId": "gpt-test",
            "api": "openai-completions",
            "name": "gpt-test",
            "reasoning": False,
            "input": ["text"],
            "contextWindow": 4096,
            "maxTokens": 512,
        },
        "thinking_level": "off",
        "resource_manifest_digest": manifest_digest,
        "tools": [],
        "workspace_id": "workspace-1",
        "approval_policy_version": "approval.v1",
    }


def _resource_worker(registry: WorkerRegistry, instance_id: str) -> None:
    grant = registry.bootstrap(
        identity=RuntimeIdentity(
            runtime_name="pi",
            runtime_version="0.83.0",
            instance_id=instance_id,
            process_binding_id=f"process-{instance_id}",
        ),
        capabilities=RuntimeCapabilities(),
    )
    registry.register(
        identity=grant.identity,
        capabilities=grant.capabilities,
        token=grant.token.reveal(),
        connection_id=f"connection-{instance_id}",
    )


def _safe_state() -> dict[str, object]:
    value = _state()
    entries = list(value["entries"])
    first = dict(entries[0])
    message = dict(first["message"])
    message["details"] = {
        "authorization_text": "Authorization: Bearer should-not-persist",
        "path_text": "C:\\Users\\JHJ\\private.txt",
    }
    first["message"] = message
    safe_entries = [first, entries[1]]
    value["entries"] = safe_entries
    value["branch"] = safe_entries
    return value


def _digest(state: object) -> str:
    return platform_session_state_digest(state)


def test_pi_session_state_is_atomically_snapshotted_and_idempotent(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    state = _safe_state()

    first = repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-state-1",
        operation_id="operation-1",
        phase="before_compaction",
        native_event="compaction_start",
        state=state,
        state_digest=_digest(state),
    )

    assert first.duplicate is False
    assert len(repository.list_journal("session-1")) == 1
    snapshots = repository.list_snapshots("session-1")
    assert len(snapshots) == 1
    recovered = repository.recover_session_state("session-1")
    assert recovered["pi_session"]["leaf_id"] == "entry-2"
    assert recovered["pi_session"]["thinking_level"] == "medium"

    duplicate = repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-state-1",
        operation_id="operation-1",
        phase="before_compaction",
        native_event="compaction_start",
        state=state,
        state_digest=_digest(state),
    )
    assert duplicate.duplicate is True
    assert len(repository.list_journal("session-1")) == 1
    assert len(repository.list_snapshots("session-1")) == 1

    with sqlite3.connect(repository.db_path) as connection:
        raw = " ".join(
            str(row[0])
            for row in connection.execute(
                "SELECT payload_json FROM agent_runtime_journal"
            ).fetchall()
        )
    assert "should-not-persist" not in raw
    assert "C:\\Users\\JHJ\\private.txt" not in raw


def test_pi_session_state_conflict_and_gap_fail_closed(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    state = _safe_state()
    repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-state-1",
        operation_id="operation-1",
        phase="journal",
        native_event="entry_appended",
        state=state,
        state_digest=_digest(state),
    )

    try:
        repository.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-1",
            operation_id="operation-1",
            phase="journal",
            native_event="entry_appended",
            state={**state, "leaf_id": "different"},
            state_digest=_digest({**state, "leaf_id": "different"}),
        )
    except ValueError as error:
        assert "frame_id" in str(error)
    else:
        raise AssertionError("conflicting duplicate session-state frame was accepted")

    with pytest.raises(RuntimeSequenceConflict, match="sequence"):
        repository.append_runtime_event(
            session_id="session-1",
            frame_id="pi-state-gap",
            operation_id="operation-1",
            event_type="runtime.pi.session_state",
            sequence=2,
            payload={
                "phase": "journal",
                "native_event": "entry_appended",
                "session_state": _safe_state(),
            },
        )

    with pytest.raises(ValueError, match="Pi session-state native event"):
        repository.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-unknown",
            operation_id="operation-1",
            phase="journal",
            native_event="unknown_mutation",
            state=state,
            state_digest=_digest(state),
        )
    assert len(repository.list_journal("session-1")) == 1


def test_pi_session_state_snapshot_failure_rolls_back_journal_and_snapshot(tmp_path: Path) -> None:
    repository = _repository(tmp_path)

    def fail_after_snapshot(step: str) -> None:
        if step == "snapshot":
            raise RuntimeError("injected after snapshot")

    state = _safe_state()
    with pytest.raises(RuntimeError, match="after snapshot"), repository.unit_of_work(
        failure_injector=fail_after_snapshot
    ) as uow:
        uow.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-atomic-failure",
            operation_id="operation-1",
            phase="compacted",
            native_event="compaction_end",
            state=state,
            state_digest=_digest(state),
        )

    assert repository.list_journal("session-1") == []
    assert repository.list_snapshots("session-1") == []


@pytest.mark.asyncio
async def test_pi_provider_persists_real_session_state_frame_once(tmp_path: Path) -> None:
    repository, registry, provider = _provider(tmp_path)
    handle = await provider.start_turn("session-1", "Continue the Pi turn.")
    registry.require("runtime-1").connection.pop_outbound(0.1)
    wire_state = _safe_state()
    wire_state["entries"] = [
        {
            **(wire_state["entries"])[0],
            "message": {
                "role": "user",
                "content": "inspect",
                "details": {"source": "platform"},
            },
        },
        (wire_state["entries"])[1],
    ]
    wire_state["branch"] = wire_state["entries"]
    state = PlatformSessionState.model_validate(wire_state | {
        "operation_id": handle.operation_id,
        "turn_id": handle.turn_id,
    })
    event = PiSessionStateEvent(
        session_id="session-1",
        operation_id=handle.operation_id,
        phase="compacted",
        native_event="compaction_end",
        state_digest=_digest(state),
        state=state,
    )
    frame = SessionStateFrame(
        frame_id="pi-session-state-frame-1",
        correlation_id=handle.turn_id,
        session_id="session-1",
        operation_id=handle.operation_id,
        sequence=1,
        sent_at="2026-08-09T00:00:00Z",
        payload=SessionStatePayload(session_state=event),
    )

    await provider.handle_frame(frame, runtime_instance_id="runtime-1")
    await provider.handle_frame(frame, runtime_instance_id="runtime-1")

    journal = repository.list_journal("session-1")
    session_events = [item for item in journal if item["event_type"] == "runtime.pi.session_state"]
    assert len(session_events) == 1
    assert repository.recover_session_state("session-1")["pi_session"]["leaf_id"] == "entry-2"


@pytest.mark.asyncio
async def test_recovery_rebuilds_nonempty_workspace_manifest_for_private_restore_frame(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    workspace, sessions, repository = _resource_session(tmp_path)
    registry_a = WorkerRegistry(repository=repository)
    _resource_worker(registry_a, "runtime-a")
    provider_a = PiRuntimeProvider(
        registry=registry_a,
        repository=repository,
        session_repository=sessions,
    )
    handle = await provider_a.start_turn("session-1", "Read the trusted context.")
    registry_a.require("runtime-a").connection.pop_outbound(0.1)
    registry_a.require("runtime-a").connection.pop_outbound(0.1)
    persisted_session = sessions.get_session("session-1")
    assert persisted_session is not None
    manifest = build_trusted_resource_manifest(persisted_session)
    state = _resource_state(handle, manifest.manifest.manifest_digest)
    repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-resource-state",
        operation_id=handle.operation_id,
        phase="compacted",
        native_event="compaction_end",
        state=state,
        state_digest=_digest(state),
    )

    # The old provider/Worker is discarded; the new coordinator/Worker reads
    # only the Python session + runtime SQLite authority.
    del provider_a
    registry_b = WorkerRegistry(repository=repository)
    _resource_worker(registry_b, "runtime-b")
    provider_b = PiRuntimeProvider(
        registry=registry_b,
        repository=repository,
        session_repository=sessions,
    )
    provider_b.prepare_restart_recovery("session-1")
    result = await provider_b.recover_for_worker("runtime-b", timeout=0)
    assert result["sent"] == 1, (
        result,
        provider_b._recovery.last_summary,
        sessions.get_session("session-1"),
        repository.list_journal("session-1"),
        repository.list_snapshots("session-1"),
    )
    grant_raw = registry_b.require("runtime-b").connection.pop_outbound(0.1)
    restored = registry_b.require("runtime-b").connection.pop_outbound(0.1)
    assert restored is not None
    from agent_runtime.protocol import decode_frame

    assert decode_frame(grant_raw).type.value == "model.grant"
    frame = decode_frame(restored)
    adapter_facts = frame.payload.adapter_facts
    assert adapter_facts is not None
    assert adapter_facts["resources"]["manifestDigest"] == manifest.manifest.manifest_digest
    assert adapter_facts["resources"]["workspaceRoot"] == str(workspace.resolve())
    restore_journal = [
        item for item in repository.list_journal("session-1")
        if item["event_type"] == "runtime.command.accepted"
        and item["payload"].get("operation_type") == "runtime.restore"
    ]
    assert len(restore_journal) == 1
    assert str(workspace.resolve()) not in repr(restore_journal[0])
    restore_operation = repository.get_operation(
        "session-1",
        restore_journal[0]["operation_id"],
    )
    durable_safe_projection = repr(
        {
            "journal": repository.list_journal("session-1"),
            "snapshots": repository.list_snapshots("session-1"),
            "operation": restore_operation,
            "outbox": repository.list_public_outbox("session-1"),
            "adapter_facts": (sessions.get_session("session-1") or {}).get("metadata", {}).get("pi_adapter_facts"),
        }
    )
    assert str(workspace.resolve()) not in durable_safe_projection


@pytest.mark.asyncio
async def test_admitted_turn_resource_drift_fails_closed_after_provider_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    workspace, sessions, repository = _resource_session(tmp_path)
    registry_a = WorkerRegistry(repository=repository)
    _resource_worker(registry_a, "runtime-a")
    provider_a = PiRuntimeProvider(
        registry=registry_a,
        repository=repository,
        session_repository=sessions,
    )
    handle = await provider_a.start_turn("session-1", "Read the trusted context.")
    registry_a.require("runtime-a").connection.pop_outbound(0.1)
    registry_a.require("runtime-a").connection.pop_outbound(0.1)

    (workspace / "AGENTS.md").write_text("# changed after admission\n", encoding="utf-8")

    registry_b = WorkerRegistry(repository=repository)
    _resource_worker(registry_b, "runtime-b")
    provider_b = PiRuntimeProvider(
        registry=registry_b,
        repository=repository,
        session_repository=sessions,
    )
    with pytest.raises(RuntimeIdentityConflict, match="resource manifest"):
        provider_b._ensure_handle(
            session_id="session-1",
            operation_id=handle.operation_id,
            turn_id=handle.turn_id,
            runtime_instance_id="runtime-b",
        )


@pytest.mark.asyncio
async def test_workspace_manifest_drift_needs_manual_review_without_runtime_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    workspace, sessions, repository = _resource_session(tmp_path)
    registry_a = WorkerRegistry(repository=repository)
    _resource_worker(registry_a, "runtime-a")
    provider_a = PiRuntimeProvider(
        registry=registry_a,
        repository=repository,
        session_repository=sessions,
    )
    handle = await provider_a.start_turn("session-1", "Read the trusted context.")
    registry_a.require("runtime-a").connection.pop_outbound(0.1)
    registry_a.require("runtime-a").connection.pop_outbound(0.1)
    persisted_session = sessions.get_session("session-1")
    assert persisted_session is not None
    manifest = build_trusted_resource_manifest(persisted_session)
    state = _resource_state(handle, manifest.manifest.manifest_digest)
    repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-resource-state-drift",
        operation_id=handle.operation_id,
        phase="compacted",
        native_event="compaction_end",
        state=state,
        state_digest=_digest(state),
    )
    (workspace / "AGENTS.md").write_text("# changed after compaction\n", encoding="utf-8")

    registry_b = WorkerRegistry(repository=repository)
    _resource_worker(registry_b, "runtime-b")
    provider_b = PiRuntimeProvider(
        registry=registry_b,
        repository=repository,
        session_repository=sessions,
    )
    provider_b.prepare_restart_recovery("session-1")
    result = await provider_b.recover_for_worker("runtime-b", timeout=None)
    assert result["sent"] == 0
    assert result["manual_review"] == 1
    with pytest.raises(TimeoutError):
        registry_b.require("runtime-b").connection.pop_outbound(0.05)
    current = sessions.get_session("session-1")
    assert current is not None
    assert current["status"] == "needs_manual_review"
    assert current["metadata"]["pi_recovery"]["reason_code"] == "resource_manifest_mismatch"
    assert not [
        item for item in repository.list_journal("session-1")
        if item["event_type"] == "runtime.command.accepted"
        and item["payload"].get("operation_type") == "runtime.restore"
    ]


def test_pi_session_state_digest_is_utf8_canonical_and_accepts_unicode(tmp_path: Path) -> None:
    state = _safe_state()
    entries = list(state["entries"])
    first = dict(entries[0])
    first["message"] = {
        **dict(first["message"]),
        "content": "检查状态 · 你好 · 😀",
    }
    state["entries"] = [first, entries[1]]
    state["branch"] = state["entries"]
    digest = _digest(state)

    repository = _repository(tmp_path)
    write = repository.record_pi_session_state(
        session_id="session-1",
        frame_id="pi-state-unicode",
        operation_id="operation-1",
        phase="journal",
        native_event="entry_appended",
        state=state,
        state_digest=digest,
    )

    assert write.duplicate is False
    assert repository.recover_session_state("session-1")["pi_session"]["entries"][0]["message"]["content"] == "检查状态 · 你好 · 😀"


def test_pi_session_state_digest_tamper_fails_closed_before_any_durable_write(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    state = _safe_state()
    valid_digest = _digest(state)
    tampered = {**state, "thinking_level": "high"}

    with pytest.raises(AgentRuntimeRepositoryError, match="digest"):
        repository.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-tampered",
            operation_id="operation-1",
            phase="journal",
            native_event="entry_appended",
            state=tampered,
            state_digest=valid_digest,
        )

    assert repository.list_journal("session-1") == []
    assert repository.list_snapshots("session-1") == []
    with sqlite3.connect(repository.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM agent_runtime_operations"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM agent_runtime_public_outbox"
        ).fetchone()[0] == 0


def test_pi_session_state_wrong_digest_fails_closed_without_persisting_frame(tmp_path: Path) -> None:
    repository, registry, provider = _provider(tmp_path)

    # The start command establishes the same real host/turn correlation as a
    # Worker session-state frame; the invalid state must still be rejected
    # before the Python UnitOfWork is entered.
    import asyncio

    handle = asyncio.run(provider.start_turn("session-1", "Continue the Pi turn."))
    registry.require("runtime-1").connection.pop_outbound(0.1)
    outbox_before = repository.list_public_outbox("session-1")
    state = PlatformSessionState.model_validate(_safe_state() | {
        "operation_id": handle.operation_id,
        "turn_id": handle.turn_id,
    })
    event = PiSessionStateEvent.model_construct(
        contract_kind="event",
        session_id="session-1",
        operation_id=handle.operation_id,
        phase="journal",
        native_event="entry_appended",
        state_digest="c" * 64,
        state=state,
    )
    frame = SessionStateFrame(
        frame_id="pi-session-state-invalid-digest",
        correlation_id=handle.turn_id,
        session_id="session-1",
        operation_id=handle.operation_id,
        sequence=1,
        sent_at="2026-08-09T00:00:00Z",
        payload=SessionStatePayload.model_construct(session_state=event),
    )

    with pytest.raises(Exception, match="digest"):
        asyncio.run(provider.handle_frame(frame, runtime_instance_id="runtime-1"))
    assert not [
        item for item in repository.list_journal("session-1")
        if item["event_type"] == "runtime.pi.session_state"
    ]
    assert repository.list_snapshots("session-1") == []
    assert repository.list_public_outbox("session-1") == outbox_before


def test_oversized_pi_transcript_fails_closed_without_a_fake_result_ref(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    state = _safe_state()
    entries = list(state["entries"])
    first = dict(entries[0])
    first["message"] = {"role": "user", "content": "x" * 70_000}
    state["entries"] = [first, entries[1]]
    state["branch"] = state["entries"]

    with pytest.raises(AgentRuntimeRepositoryError, match="oversized"):
        repository.record_pi_session_state(
            session_id="session-1",
            frame_id="pi-state-oversized",
            operation_id="operation-1",
            phase="journal",
            native_event="entry_appended",
            state=state,
            state_digest=_digest(state),
        )

    assert repository.list_journal("session-1") == []
    assert repository.list_snapshots("session-1") == []
