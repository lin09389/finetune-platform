"""Product admission tests with real SQLite and temporary memory files."""
import json

import pytest
from agent_runtime.approval_resume import PiRestoreStateUnavailable
from agent_runtime.contracts import thaw_json
from agent_runtime.pi_provider import PiRuntimeProvider

from memory.memory_service import MemoryFileStore
from server.tests.test_pi_sdk_acceptance import (
    _FakeCloudProviderRepository,
    _SdkHostHarness,
)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        _FakeCloudProviderRepository,
    )
    root = tmp_path / "memory"
    folder = root / "users" / "alice" / "memories"
    folder.mkdir(parents=True)
    (folder / "preferences.md").write_text(
        "python MEMORY_SENTINEL use pytest", encoding="utf-8"
    )
    monkeypatch.setattr(
        "agent_runtime.memory_context.get_memory_read_store",
        lambda: MemoryFileStore(root),
    )
    h = _SdkHostHarness(
        tmp_path,
        allowed_tools=(
            "workspace.read_file",
            "workspace.write_file",
            "workspace.edit_file",
        ),
    )
    session = h.session_repository.get_session("session-1")
    h.session_repository.update_session(
        "session-1", metadata={**session["metadata"], "user_id": "alice"}
    )
    h.memory_file = folder / "preferences.md"
    return h


@pytest.mark.asyncio
async def test_admission_keeps_content_private_and_restart_uses_frozen_bytes(harness):
    h = harness
    handle = await h.provider.start_turn("session-1", "python")
    h.pop_worker_frame()  # grant
    frame = h.pop_worker_frame()
    facts = frame.payload.turn.tools[-1]["__pi_runtime_adapter_facts__"]
    assert "MEMORY_SENTINEL" in json.dumps(thaw_json(facts["memory"]))
    assert "MEMORY_SENTINEL" not in json.dumps(h.repository.list_journal("session-1"))
    frozen = h.repository.get_memory_snapshot("session-1", handle.turn_id)
    assert frozen["entries"][0]["text"].endswith("use pytest")
    h.memory_file.write_text("python CHANGED", encoding="utf-8")
    restarted = PiRuntimeProvider(registry=h.registry, repository=h.repository)
    session = h.session_repository.get_session("session-1")
    assert restarted._memory_for_turn(session, handle.turn_id) == frozen


@pytest.mark.asyncio
async def test_missing_admitted_snapshot_cannot_silently_become_empty(harness):
    from core.db_manager import get_db_pool

    h = harness
    handle = await h.provider.start_turn("session-1", "python")
    with get_db_pool(h.db_path).get_connection() as conn:
        conn.execute(
            "DELETE FROM agent_runtime_memory_snapshots WHERE session_id = ?",
            ("session-1",),
        )
    with pytest.raises(PiRestoreStateUnavailable, match="memory"):
        h.provider._memory_for_turn(
            h.session_repository.get_session("session-1"), handle.turn_id
        )


@pytest.mark.asyncio
async def test_atomic_rollback_removes_snapshot_and_command(harness, monkeypatch):
    from agent_runtime.pi_provider import PiRuntimeUnavailable

    from core.db_manager import get_db_pool

    h = harness
    original = h.repository.unit_of_work

    def fail(stage):
        if stage == "memory_snapshot":
            raise RuntimeError("injected rollback")

    monkeypatch.setattr(
        h.repository, "unit_of_work", lambda: original(failure_injector=fail)
    )
    with pytest.raises(PiRuntimeUnavailable):
        await h.provider.start_turn("session-1", "python")
    with get_db_pool(h.db_path).get_readonly_connection() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM agent_runtime_memory_snapshots"
            ).fetchone()[0]
            == 0
        )
    assert not any(
        e["event_type"] == "runtime.command.accepted"
        for e in h.repository.list_journal("session-1")
    )
    assert h.drain_worker_frames() == []


@pytest.mark.asyncio
async def test_owner_workspace_drift_and_content_corruption_fail_closed(harness):
    from core.db_manager import get_db_pool

    h = harness
    handle = await h.start("python")
    original = h.session_repository.get_session("session-1")
    for patch in ({"user_id": "bob"}, {"workspace": {"id": "workspace-2"}}):
        altered = {**original, "metadata": {**original["metadata"], **patch}}
        with pytest.raises(PiRestoreStateUnavailable, match="memory"):
            h.provider._memory_for_turn(altered, handle.turn_id)
    with get_db_pool(h.db_path).get_connection() as conn:
        conn.execute(
            "UPDATE agent_runtime_memory_snapshots SET snapshot_json = ?", ("{}",)
        )
    with pytest.raises(PiRestoreStateUnavailable, match="memory"):
        h.provider._memory_for_turn(original, handle.turn_id)


@pytest.mark.asyncio
async def test_new_turn_refreshes_but_original_snapshot_is_immutable(
    harness, monkeypatch
):
    h = harness
    first = await h.start("python")
    await h.complete_turn(first)
    monkeypatch.setattr(
        "agent_runtime.unit_of_work.utc_now", lambda: "2099-01-01T00:00:00Z"
    )
    h.memory_file.write_text("python FRESH_SENTINEL", encoding="utf-8")
    second = await h.start("python")
    original = h.repository.get_memory_snapshot("session-1", first.turn_id)
    fresh = h.repository.get_memory_snapshot("session-1", second.turn_id)
    assert "MEMORY_SENTINEL" in json.dumps(original)
    assert "FRESH_SENTINEL" in json.dumps(fresh)
    assert original["digest"] != fresh["digest"]


@pytest.mark.asyncio
async def test_approval_reconnect_receives_frozen_memory_without_journal_copy(harness):
    from server.tests.test_pi_sdk_acceptance import _suspend_write

    h = harness
    h.memory_file.write_text("write the file MEMORY_SENTINEL", encoding="utf-8")
    handle, invocation, part_id = await _suspend_write(h)
    frozen = h.repository.get_memory_snapshot("session-1", handle.turn_id)
    assert frozen["entries"]
    h.memory_file.write_text("write the file CHANGED", encoding="utf-8")
    assert h.registry.disconnect("runtime-1", "connection-1")
    await h.provider.handle_worker_disconnect("runtime-1")
    h.register_worker("runtime-2", "process-2", "connection-2")
    prepared = h.provider.prepare_approval(part_id, approved=True)
    await h.provider.resume_approval(part_id, prepared)
    frames = h.pop_worker_frames(4, runtime="runtime-2")
    restored = frames[1].payload.restore_state.tools[-1][
        "__pi_runtime_adapter_facts__"
    ]["memory"]
    assert thaw_json(restored) == frozen
    assert "MEMORY_SENTINEL" not in json.dumps(h.repository.list_journal("session-1"))
    assert (h.workspace / "approved.txt").read_text() == "sdk acceptance content"


@pytest.mark.asyncio
async def test_session_state_restart_keeps_private_memory_out_of_restore_journal(
    harness,
):
    from agent_runtime.contracts import platform_session_state_digest
    from agent_runtime.protocol import decode_frame
    from agent_runtime.resource_manifest import build_trusted_resource_manifest
    from agent_runtime.worker_registry import WorkerRegistry

    from server.tests.test_pi_session_tree_recovery import (
        _resource_state,
        _resource_worker,
    )

    h = harness
    handle = await h.start("python")
    session = h.session_repository.get_session("session-1")
    manifest = build_trusted_resource_manifest(session)
    state = _resource_state(handle, manifest.manifest.manifest_digest)
    state["model"] = session["metadata"]["pi_adapter_facts"]["model"]
    h.repository.record_pi_session_state(
        session_id="session-1",
        frame_id="memory-state",
        operation_id=handle.operation_id,
        phase="compacted",
        native_event="compaction_end",
        state=state,
        state_digest=platform_session_state_digest(state),
    )
    h.memory_file.unlink()
    registry = WorkerRegistry(repository=h.repository)
    _resource_worker(registry, "runtime-b")
    restarted = PiRuntimeProvider(registry=registry, repository=h.repository)
    restarted.prepare_restart_recovery("session-1")
    summary = await restarted.recover_for_worker("runtime-b", timeout=0)
    assert summary["sent"] == 1
    connection = registry.require("runtime-b").connection
    connection.pop_outbound(0.1)  # grant
    restored = decode_frame(connection.pop_outbound(0.1))
    assert "MEMORY_SENTINEL" in json.dumps(
        thaw_json(restored.payload.adapter_facts["memory"])
    )
    durable = {
        "journal": h.repository.list_journal("session-1"),
        "snapshots": h.repository.list_snapshots("session-1"),
        "outbox": h.repository.list_public_outbox("session-1"),
    }
    assert "MEMORY_SENTINEL" not in json.dumps(durable)
    for task in restarted._recovery_timeout_tasks.values():
        task.cancel()


@pytest.mark.asyncio
async def test_admission_rechecks_scope_inside_the_command_transaction(
    harness, monkeypatch
):
    from agent_runtime.pi_provider import PiRuntimeUnavailable

    h = harness
    original = h.repository.accept_command

    def race(**kwargs):
        current = h.session_repository.get_session("session-1")
        h.session_repository.update_session(
            "session-1", metadata={**current["metadata"], "user_id": "bob"}
        )
        return original(**kwargs)

    monkeypatch.setattr(h.repository, "accept_command", race)
    with pytest.raises(PiRuntimeUnavailable):
        await h.provider.start_turn("session-1", "python")
    assert not any(
        e["event_type"] == "runtime.command.accepted"
        for e in h.repository.list_journal("session-1")
    )


@pytest.mark.asyncio
async def test_duplicate_admission_verifies_frozen_content(harness, monkeypatch):
    from agent_runtime.memory_context import MemoryContextError

    from core.db_manager import get_db_pool

    h = harness
    original = h.repository.accept_command
    captured = {}

    def capture(**kwargs):
        captured.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(h.repository, "accept_command", capture)
    await h.start("python")
    assert original(**captured).duplicate
    with get_db_pool(h.db_path).get_connection() as conn:
        conn.execute(
            "UPDATE agent_runtime_memory_snapshots SET snapshot_json = '{}' WHERE session_id = ?",
            ("session-1",),
        )
    with pytest.raises(MemoryContextError, match="memory_snapshot_invalid"):
        original(**captured)


@pytest.mark.asyncio
async def test_python_admitted_wire_reaches_a_real_node_agent_session(harness):
    """Cross-language product boundary, no real model or user memory involved."""
    import shutil
    import subprocess
    from pathlib import Path

    from agent_runtime.protocol import encode_frame

    root = Path(__file__).resolve().parents[2]
    node = shutil.which("node")
    if (
        node is None
        or not (root / "electron/pi-runtime/dist/coding-agent-host.js").is_file()
    ):
        pytest.skip(
            "requires Node and npm run build:pi-runtime (desktop acceptance environment)"
        )
    h = harness
    await h.provider.start_turn("session-1", "python")
    h.pop_worker_frame()  # the host harness supplies a fake matching grant
    wire = encode_frame(h.pop_worker_frame())
    script = r"""
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { decodeFrame } = require('./electron/pi-runtime/dist/protocol');
const { CodingAgentHost, PI_RUNTIME_ADAPTER_FACTS_KEY } = require('./electron/pi-runtime/dist/coding-agent-host');
const { nativeHostHarness } = require('./electron/test/pi-native-model-helpers');
(async () => {
  const frame = decodeFrame(readFileSync(0, 'utf8'));
  const facts = frame.payload.turn.tools.find(t => t[PI_RUNTIME_ADAPTER_FACTS_KEY])[PI_RUNTIME_ADAPTER_FACTS_KEY];
  const harness = nativeHostHarness(facts.model);
  const sent = [];
  const host = new CodingAgentHost(f => sent.push(f), () => {}, harness.options);
  try {
    await host.start(frame);
    assert.equal(harness.requests.length, 1);
    const context = harness.requests[0].context;
    assert.ok(context.messages.some(m => m.role === 'user' && JSON.stringify(m).includes('MEMORY_SENTINEL')));
    assert.ok(!context.systemPrompt.includes('MEMORY_SENTINEL'));
    assert.ok(!JSON.stringify(sent).includes('MEMORY_SENTINEL'));
    assert.ok(!JSON.stringify(host.getSessionManager().getEntries()).includes('MEMORY_SENTINEL'));
    assert.ok(sent.some(f => f.type === 'turn.completed'));
    process.stdout.write('memory-boundary-ok');
  } finally { await host.close(); }
})().catch(() => { process.stderr.write('memory-boundary-failed'); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", script], input=wire, cwd=root, capture_output=True, timeout=45
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout == b"memory-boundary-ok"
