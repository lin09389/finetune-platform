from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from agent_session.repository import AgentSessionRepository

from scripts.backup_and_clear_legacy_agent_state import (
    BackupRestoreError,
    ManifestError,
    QuiescenceError,
    apply_clear,
    backup_database,
    dry_run,
    restore_database,
    verify_artifact,
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _create_fixture(tmp_path: Path) -> tuple[Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "disposable-production-shaped"
    root.mkdir()
    db_path = root / "app.db"
    checkpoint_path = root / "langgraph_checkpoints.db"
    AgentSessionRepository(str(db_path))

    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE workspace_records (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE model_records (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE dataset_records (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE rag_records (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE users (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO workspace_records VALUES ('workspace-1', 'keep-workspace');
            INSERT INTO model_records VALUES ('model-1', 'keep-model');
            INSERT INTO dataset_records VALUES ('dataset-1', 'keep-dataset');
            INSERT INTO rag_records VALUES ('rag-1', 'keep-rag');
            INSERT INTO users VALUES ('user-1', 'keep-user');

            INSERT INTO agent_sessions
                (id, agent_id, status, title, metadata, created_at, updated_at)
            VALUES
                ('session-1', 'build', 'running', 'fixture session', '{"private":"do-not-copy-to-manifest"}',
                 '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_parts
                (id, session_id, type, status, title, content, payload, created_at, updated_at)
            VALUES
                ('part-1', 'session-1', 'permission', 'pending', 'approval', 'secret payload', '{"private":"secret"}',
                 '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_events
                (id, session_id, event_type, message, payload, created_at)
            VALUES ('event-1', 'session-1', 'created', 'private event', '{"private":"secret"}', '2026-08-16T00:00:00');
            INSERT INTO agent_subtasks
                (id, parent_session_id, agent_name, status, input_json, result_json, created_at, updated_at)
            VALUES ('subtask-1', 'session-1', 'build', 'completed', '{"private":"secret"}', '{}',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_subtask_events
                (id, task_id, parent_session_id, event_type, message, created_at)
            VALUES ('subevent-1', 'subtask-1', 'session-1', 'done', 'private event', '2026-08-16T00:00:00');
            INSERT INTO agent_training_links
                (task_id, proposal_id, session_id, part_id, created_at, updated_at)
            VALUES ('task-1', 'proposal-1', 'session-1', 'part-1', '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_frontend_diagnostics
                (session_hash, protocol_version, unknown_events, parse_failures, attention_json,
                 first_seen_at, updated_at)
            VALUES ('diag-1', 'agent.client.v2', 0, 0, '{"private":"secret"}',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00');

            INSERT INTO agent_runtime_bindings
                (binding_id, session_id, runtime_name, runtime_version, instance_id, process_binding_id,
                 protocol_version, task_mode, bound_at)
            VALUES ('binding-1', 'session-1', 'pi', '0.83.0', 'instance-1', 'process-1',
                    'agent.pi.runtime.v1', 'build', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_operations
                (session_id, operation_id, frame_id, idempotency_key, operation_type, payload_digest, created_at, updated_at)
            VALUES ('session-1', 'operation-1', 'frame-1', 'idem-1', 'prompt', '{digest}',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_journal
                (session_id, sequence, frame_id, operation_id, event_type, payload_digest, occurred_at)
            VALUES ('session-1', 0, 'journal-frame-1', 'operation-1', 'session.created', '{digest}', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_model_requests
                (request_id, session_id, operation_id, turn_id, model_ref, idempotency_key, sequence, payload_digest, created_at, updated_at)
            VALUES ('request-1', 'session-1', 'operation-1', 'turn-1', 'local', 'model-idem-1', 0, '{digest}',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_queue
                (queue_entry_id, session_id, operation_id, command_id, idempotency_key, kind, text, accepted_sequence, payload_digest, created_at)
            VALUES ('queue-1', 'session-1', 'operation-1', 'queue-command-1', 'queue-idem-1', 'steering', 'secret prompt', 0, '{digest}',
                    '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_invocations
                (invocation_id, session_id, operation_id, turn_id, tool_call_id, canonical_tool_name,
                 idempotency_key, sequence, payload_digest, created_at, updated_at)
            VALUES ('invocation-1', 'session-1', 'operation-1', 'turn-1', 'tool-call-1', 'workspace.read_file',
                    'invoke-idem-1', 0, '{digest}', '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_approvals
                (approval_id, session_id, operation_id, invocation_id, tool_call_id, payload_digest, created_at)
            VALUES ('approval-1', 'session-1', 'operation-1', 'invocation-1', 'tool-call-1', '{digest}', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_workbench_projection
                (session_id, sequence, state_digest, updated_at)
            VALUES ('session-1', 0, '{digest}', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_public_outbox
                (id, session_id, sequence, event_type, message, payload_digest, projection_sequence, status, created_at, updated_at)
            VALUES ('outbox-1', 'session-1', 0, 'snapshot', 'private frame', '{digest}', 0, 'leased',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_snapshots
                (snapshot_id, session_id, sequence, state_digest, created_at)
            VALUES ('snapshot-1', 'session-1', 0, '{digest}', '2026-08-16T00:00:00');
            INSERT INTO agent_runtime_mutations
                (mutation_id, session_id, operation_id, invocation_id, workspace_id, relative_path,
                 mutation_kind, before_existed, before_sha256, backup_ref, created_at, updated_at)
            VALUES ('mutation-1', 'session-1', 'operation-1', 'invocation-1', 'workspace-1', 'src/app.py',
                    'write', 1, '{digest}', 'backup-ref-1', '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_prompt_leases
                (session_id, prompt_id, command_id, owner_instance_id, payload_digest, acquired_at, renewed_at, expires_at)
            VALUES ('session-1', 'prompt-1', 'prompt-command-1', 'instance-1', '{digest}',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00', '2099-08-16T00:00:00');
            INSERT INTO agent_client_tickets
                (ticket_digest, generation, user_id, workspace_id, session_id, intent, expires_at, created_at)
            VALUES ('{digest}', 'generation-1', 'user-1', 'workspace-1', 'session-1', 'bind',
                    '2099-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO agent_client_commands
                (command_id, idempotency_key, command_kind, user_id, workspace_id, session_id, payload_digest, created_at, updated_at)
            VALUES ('command-1', 'command-idem-1', 'prompt', 'user-1', 'workspace-1', 'session-1', '{digest}',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO chat_agent_runs
                (id, chat_session_id, status, intent_type, summary, metadata, created_at, updated_at)
            VALUES ('chat-run-1', 'chat-1', 'running', 'agent_work', 'fixture run', '{"private":"secret"}',
                    '2026-08-16T00:00:00', '2026-08-16T00:00:00');
            INSERT INTO chat_agent_run_messages
                (id, run_id, message_type, metadata, created_at)
            VALUES ('chat-message-1', 'chat-run-1', 'user', '{"private":"secret"}', '2026-08-16T00:00:00');
            """.replace("{digest}", _digest("fixture-digest"))
        )
        conn.execute("CREATE TABLE IF NOT EXISTS chat_sessions (id TEXT PRIMARY KEY, title TEXT)")

    with sqlite3.connect(checkpoint_path) as conn:
        conn.executescript(
            """
            CREATE TABLE checkpoints (
                thread_id TEXT NOT NULL,
                checkpoint_ns TEXT NOT NULL DEFAULT '',
                checkpoint_id TEXT NOT NULL,
                parent_checkpoint_id TEXT,
                type TEXT,
                checkpoint BLOB,
                metadata BLOB,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
            );
            CREATE TABLE checkpoint_writes (
                thread_id TEXT NOT NULL,
                checkpoint_ns TEXT NOT NULL DEFAULT '',
                checkpoint_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                idx INTEGER NOT NULL,
                channel TEXT NOT NULL,
                type TEXT,
                value BLOB,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
            );
            INSERT INTO checkpoints VALUES ('agent_session:session-1:deepagents', '', 'checkpoint-1', NULL, 'msg', X'01', X'02');
            INSERT INTO checkpoint_writes VALUES ('agent_session:session-1:deepagents', '', 'checkpoint-1', 'task-1', 0, 'messages', 'bytes', X'03');
            CREATE TABLE checkpoint_unrelated (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO checkpoint_unrelated VALUES ('keep-1', 'keep-checkpoint-data');
            """
        )
    return db_path, checkpoint_path


def test_cli_help_identifies_task17_cutover() -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "backup_and_clear_legacy_agent_state.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "Task 17" in result.stdout
    assert "Task 16E" not in result.stdout


def _quiesce_fixture(db_path: Path) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            DELETE FROM agent_runtime_bindings;
            UPDATE agent_sessions SET status = 'completed';
            UPDATE chat_agent_runs SET status = 'completed';
            UPDATE agent_runtime_operations SET status = 'completed';
            UPDATE agent_runtime_model_requests SET status = 'completed';
            UPDATE agent_runtime_queue SET state = 'consumed', consumed_sequence = 1, consumed_at = '2026-08-16T00:00:01';
            UPDATE agent_runtime_invocations SET status = 'success';
            UPDATE agent_runtime_approvals SET decision = 'approve', resolved_at = '2026-08-16T00:00:01';
            UPDATE agent_runtime_public_outbox SET status = 'delivered', delivered_at = '2026-08-16T00:00:01';
            UPDATE agent_prompt_leases SET state = 'completed', terminal_at = '2026-08-16T00:00:01';
            UPDATE agent_client_commands SET state = 'completed';
            """
        )


def test_dry_run_reports_active_facts_without_writing(tmp_path: Path) -> None:
    db_path, checkpoint_path = _create_fixture(tmp_path)
    before = db_path.read_bytes()

    result = dry_run(db_path, checkpoint_db_path=checkpoint_path)

    assert result["can_apply"] is False
    assert {item["table"] for item in result["blockers"]} >= {
        "agent_sessions",
        "agent_runtime_bindings",
        "agent_prompt_leases",
        "agent_runtime_public_outbox",
    }
    assert result["clear_scope"]["agent_sessions"]["row_count"] == 1
    assert db_path.read_bytes() == before


def test_backup_is_quiescent_and_manifest_is_strict_and_credential_free(tmp_path: Path) -> None:
    db_path, checkpoint_path = _create_fixture(tmp_path)
    artifact_dir = tmp_path / "artifacts" / "backup-1"

    with pytest.raises(QuiescenceError):
        backup_database(db_path, artifact_dir, checkpoint_db_path=checkpoint_path)

    _quiesce_fixture(db_path)
    result = backup_database(db_path, artifact_dir, checkpoint_db_path=checkpoint_path)
    manifest = json.loads((artifact_dir / "manifest.json").read_text(encoding="utf-8"))

    assert result["verified"] is True
    assert manifest["manifest_version"] == 1
    assert set(manifest) == {
        "manifest_version",
        "operation",
        "created_at",
        "git_revision",
        "databases",
        "post_clear",
    }
    assert "private" not in json.dumps(manifest)
    assert "secret" not in json.dumps(manifest)
    assert verify_artifact(artifact_dir, db_path, checkpoint_db_path=checkpoint_path)["verified"] is True


def test_apply_restore_preserves_unrelated_and_rolls_back_failure(tmp_path: Path) -> None:
    db_path, checkpoint_path = _create_fixture(tmp_path)
    artifact_dir = tmp_path / "artifacts" / "backup-2"
    _quiesce_fixture(db_path)

    applied = apply_clear(
        db_path,
        artifact_dir,
        checkpoint_db_path=checkpoint_path,
        confirm_path=db_path,
    )
    assert applied["cleared"] is True
    after_clear = dry_run(db_path, checkpoint_db_path=checkpoint_path)
    assert all(item["row_count"] == 0 for item in after_clear["clear_scope"].values())
    assert after_clear["preserve_scope"]["workspace_records"]["row_count"] == 1
    assert after_clear["preserve_scope"]["users"]["digest"]

    with pytest.raises(BackupRestoreError):
        restore_database(
            db_path,
            artifact_dir,
            checkpoint_db_path=checkpoint_path,
            confirm_path=db_path,
            inject_failure_after=1,
        )
    assert dry_run(db_path, checkpoint_db_path=checkpoint_path)["clear_scope"]["agent_sessions"]["row_count"] == 0

    restored = restore_database(
        db_path,
        artifact_dir,
        checkpoint_db_path=checkpoint_path,
        confirm_path=db_path,
    )
    assert restored["restored"] is True
    restored_scope = dry_run(db_path, checkpoint_db_path=checkpoint_path)
    assert restored_scope["clear_scope"]["agent_sessions"]["row_count"] == 1
    assert restored_scope["clear_scope"]["agent_runtime_journal"]["row_count"] == 1
    assert restored_scope["preserve_scope"]["workspace_records"]["row_count"] == 1
    assert restored_scope["preserve_scope"]["workspace_records"]["digest"] == after_clear["preserve_scope"]["workspace_records"]["digest"]


def test_restore_rejects_external_change_and_manifest_tampering(tmp_path: Path) -> None:
    db_path, checkpoint_path = _create_fixture(tmp_path)
    artifact_dir = tmp_path / "artifacts" / "backup-3"
    _quiesce_fixture(db_path)
    apply_clear(db_path, artifact_dir, checkpoint_db_path=checkpoint_path, confirm_path=db_path)

    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE workspace_records SET value = 'external-change' WHERE id = 'workspace-1'")
    with pytest.raises(BackupRestoreError):
        restore_database(db_path, artifact_dir, checkpoint_db_path=checkpoint_path, confirm_path=db_path)

    manifest_path = artifact_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["unknown"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ManifestError):
        verify_artifact(artifact_dir, db_path, checkpoint_db_path=checkpoint_path)


def test_verify_rejects_wrong_revision_and_source_identity_replacement(tmp_path: Path) -> None:
    db_path, checkpoint_path = _create_fixture(tmp_path)
    artifact_dir = tmp_path / "artifacts" / "backup-4"
    _quiesce_fixture(db_path)
    backup_database(db_path, artifact_dir, checkpoint_db_path=checkpoint_path)

    with pytest.raises(ManifestError):
        verify_artifact(
            artifact_dir,
            db_path,
            checkpoint_db_path=checkpoint_path,
            expected_git_revision="0" * 40,
        )

    manifest_path = artifact_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["databases"][0]["source"]["canonical_path"] = str(tmp_path / "replacement.db")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ManifestError):
        verify_artifact(artifact_dir, db_path, checkpoint_db_path=checkpoint_path)


def test_cli_dry_run_backup_verify_apply_restore_on_disposable_fixture(tmp_path: Path) -> None:
    db_path, checkpoint_path = _create_fixture(tmp_path)
    _quiesce_fixture(db_path)
    script = Path(__file__).resolve().parents[1] / "scripts" / "backup_and_clear_legacy_agent_state.py"
    artifact_dir = tmp_path / "artifacts" / "cli-backup"
    common = [
        sys.executable,
        str(script),
        "--db",
        str(db_path),
        "--checkpoint-db",
        str(checkpoint_path),
    ]
    for mode, extra in (
        ("dry-run", []),
        ("backup", ["--artifact-dir", str(artifact_dir)]),
        ("verify", ["--artifact-dir", str(artifact_dir)]),
    ):
        completed = subprocess.run(
            [*common, "--mode", mode, *extra],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert json.loads(completed.stdout)
    apply_db, apply_checkpoint = _create_fixture(tmp_path / "apply-fixture")
    _quiesce_fixture(apply_db)
    apply_artifact = tmp_path / "artifacts" / "cli-apply"
    for mode in ("apply", "restore"):
        completed = subprocess.run(
            [
                sys.executable,
                str(script),
                "--mode",
                mode,
                "--db",
                str(apply_db),
                "--checkpoint-db",
                str(apply_checkpoint),
                "--artifact-dir",
                str(apply_artifact),
                "--confirm-path",
                str(apply_db),
            ],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert json.loads(completed.stdout)
