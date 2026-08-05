from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from agent_runtime.mutation_ledger import (
    MutationBinaryRefused,
    MutationLedger,
    MutationPathError,
    MutationTooLarge,
)
from agent_runtime.repository import AgentRuntimeRepository
from agent_session.repository import AgentSessionRepository

from core.storage import run_schema_migrations


def _ledger(tmp_path: Path, *, max_backup_bytes: int = 1024) -> tuple[MutationLedger, str, Path]:
    db_path = str(tmp_path / "runtime.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {"id": "session-1", "agent_id": "build", "status": "idle", "metadata": {}}
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ledger = MutationLedger(
        AgentRuntimeRepository(db_path),
        workspace_root=workspace,
        workspace_id="workspace-1",
        backup_root=tmp_path / "mutation-backups",
        max_backup_bytes=max_backup_bytes,
    )
    return ledger, db_path, workspace


def test_migration_018_is_idempotent_and_constrained(tmp_path: Path) -> None:
    db_path = str(tmp_path / "migration.db")
    first = run_schema_migrations(db_path)
    second = run_schema_migrations(db_path)
    assert first["failed"] == []
    assert second["failed"] == []
    assert second["applied"] == 0
    with sqlite3.connect(db_path) as conn:
        versions = {row[0] for row in conn.execute("SELECT version FROM migration_runs WHERE status='ok'")}
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_runtime_mutations)")}
    assert "018" in versions
    assert {"mutation_id", "relative_path", "before_sha256", "after_sha256", "backup_ref"} <= columns


def test_intent_is_durable_before_write_and_contains_no_absolute_path_or_preimage(tmp_path: Path) -> None:
    ledger, db_path, workspace = _ledger(tmp_path)
    target = workspace / "src" / "app.py"
    target.parent.mkdir()
    target.write_text("before\n", encoding="utf-8")

    record = ledger.begin_intent(
        session_id="session-1",
        operation_id="operation-1",
        invocation_id="invocation-1",
        path="/workspace/src/app.py",
        mutation_kind="edit",
    )

    assert record.status == "intent"
    assert record.relative_path == "src/app.py"
    assert target.read_text(encoding="utf-8") == "before\n"
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT * FROM agent_runtime_mutations WHERE mutation_id=?", (record.mutation_id,)).fetchone()
        database_bytes = Path(db_path).read_bytes()
    assert row is not None
    assert str(workspace).encode() not in database_bytes
    assert b"before\n" not in database_bytes
    assert record.backup_ref is not None
    assert str(tmp_path) not in repr(record)


@pytest.mark.parametrize(
    "path",
    ("../escape.py", "/workspace/../escape.py", "C:\\outside.py", "/absolute.py", ""),
)
def test_intent_rejects_non_workspace_paths(tmp_path: Path, path: str) -> None:
    ledger, _, _ = _ledger(tmp_path)
    with pytest.raises(MutationPathError):
        ledger.begin_intent(
            session_id="session-1",
            operation_id="operation-1",
            invocation_id="invocation-1",
            path=path,
            mutation_kind="edit",
        )


def test_intent_refuses_oversized_and_binary_preimages_before_recording(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path, max_backup_bytes=8)
    oversized = workspace / "large.txt"
    oversized.write_text("x" * 9, encoding="utf-8")
    with pytest.raises(MutationTooLarge):
        ledger.begin_intent(
            session_id="session-1",
            operation_id="operation-1",
            invocation_id="large",
            path="/workspace/large.txt",
            mutation_kind="edit",
        )
    binary = workspace / "binary.bin"
    binary.write_bytes(b"a\x00b")
    with pytest.raises(MutationBinaryRefused):
        ledger.begin_intent(
            session_id="session-1",
            operation_id="operation-1",
            invocation_id="binary",
            path="/workspace/binary.bin",
            mutation_kind="edit",
        )
    assert ledger.list_mutations("session-1") == ()


def test_completion_records_postimage_hash_and_diff_link(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path)
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    intent = ledger.begin_intent(
        session_id="session-1",
        operation_id="operation-1",
        invocation_id="invocation-1",
        path="/workspace/app.py",
        mutation_kind="edit",
    )
    ledger.assert_precondition(intent.mutation_id, session_id="session-1")
    target.write_text("after\n", encoding="utf-8")

    applied = ledger.complete(intent.mutation_id, session_id="session-1")
    assert applied.status == "applied"
    assert applied.after_sha256 is not None
    assert applied.after_sha256 != applied.before_sha256

    reopened = MutationLedger(
        AgentRuntimeRepository(str(tmp_path / "runtime.db")),
        workspace_root=workspace,
        workspace_id="workspace-1",
        backup_root=tmp_path / "mutation-backups",
        max_backup_bytes=1024,
    )
    assert reopened.get(intent.mutation_id) == applied


def test_orphan_backup_cleanup_never_removes_referenced_backups(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path)
    target = workspace / "app.py"
    target.write_text("before", encoding="utf-8")
    record = ledger.begin_intent(
        session_id="session-1",
        operation_id="operation-1",
        invocation_id="invocation-1",
        path="/workspace/app.py",
        mutation_kind="edit",
    )
    orphan = tmp_path / "mutation-backups" / ("bak_" + "f" * 64 + ".bin")
    orphan.write_bytes(b"orphan")
    assert ledger.cleanup_orphan_backups() == 1
    assert not orphan.exists()
    assert record.backup_ref is not None
    assert (tmp_path / "mutation-backups" / f"{record.backup_ref}.bin").is_file()
