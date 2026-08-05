from __future__ import annotations

from pathlib import Path

import pytest
from agent_runtime.mutation_ledger import (
    MutationConcurrentChange,
    MutationLedger,
    MutationRestoreApprovalRequired,
    MutationSessionMismatch,
)
from agent_runtime.repository import AgentRuntimeRepository
from agent_session.repository import AgentSessionRepository


def _ledger(tmp_path: Path) -> tuple[MutationLedger, AgentSessionRepository, Path]:
    db_path = str(tmp_path / "runtime.db")
    sessions = AgentSessionRepository(db_path)
    for session_id in ("session-1", "session-2"):
        sessions.create_session(
            {"id": session_id, "agent_id": "build", "status": "idle", "metadata": {}}
        )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return (
        MutationLedger(
            AgentRuntimeRepository(db_path),
            workspace_root=workspace,
            workspace_id="workspace-1",
            backup_root=tmp_path / "mutation-backups",
            max_backup_bytes=4096,
        ),
        sessions,
        workspace,
    )


def _apply(
    ledger: MutationLedger,
    target: Path,
    *,
    invocation_id: str,
    path: str,
    content: str | None,
    mutation_kind: str = "edit",
):
    intent = ledger.begin_intent(
        session_id="session-1",
        operation_id=f"op-{invocation_id}",
        invocation_id=invocation_id,
        path=path,
        mutation_kind=mutation_kind,
    )
    ledger.assert_precondition(intent.mutation_id, session_id="session-1")
    if content is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return ledger.complete(intent.mutation_id, session_id="session-1")


def test_restore_requires_approval_and_rejects_cross_session(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path)
    target = workspace / "app.py"
    target.write_text("before", encoding="utf-8")
    applied = _apply(ledger, target, invocation_id="one", path="/workspace/app.py", content="after")
    with pytest.raises(MutationRestoreApprovalRequired):
        ledger.restore(applied.mutation_id, session_id="session-1", approved=False)
    with pytest.raises(MutationSessionMismatch):
        ledger.restore(applied.mutation_id, session_id="session-2", approved=True)
    assert target.read_text(encoding="utf-8") == "after"


def test_restore_reverses_multiple_changes_and_handles_new_and_deleted_files(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path)
    target = workspace / "app.py"
    target.write_text("v1", encoding="utf-8")
    _apply(ledger, target, invocation_id="one", path="/workspace/app.py", content="v2")
    _apply(ledger, target, invocation_id="two", path="/workspace/app.py", content="v3")
    new_file = workspace / "new.py"
    _apply(
        ledger,
        new_file,
        invocation_id="new",
        path="/workspace/new.py",
        content="created",
        mutation_kind="write",
    )
    deleted = workspace / "deleted.py"
    deleted.write_text("restore me", encoding="utf-8")
    _apply(
        ledger,
        deleted,
        invocation_id="delete",
        path="/workspace/deleted.py",
        content=None,
        mutation_kind="delete",
    )

    restored = ledger.restore_session("session-1", approved=True)
    assert len(restored) == 4
    assert target.read_text(encoding="utf-8") == "v1"
    assert not new_file.exists()
    assert deleted.read_text(encoding="utf-8") == "restore me"
    assert all(item.status == "restored" for item in restored)


def test_restore_refuses_concurrent_external_change_and_marks_manual_review(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path)
    target = workspace / "app.py"
    target.write_text("before", encoding="utf-8")
    applied = _apply(ledger, target, invocation_id="one", path="/workspace/app.py", content="agent")
    target.write_text("external", encoding="utf-8")

    with pytest.raises(MutationConcurrentChange):
        ledger.restore(applied.mutation_id, session_id="session-1", approved=True)
    assert target.read_text(encoding="utf-8") == "external"
    assert ledger.get(applied.mutation_id).status == "manual_review"


def test_recovery_classifies_crash_between_intent_write_and_completion(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path)
    untouched = workspace / "untouched.py"
    untouched.write_text("before", encoding="utf-8")
    no_write = ledger.begin_intent(
        session_id="session-1",
        operation_id="op-no-write",
        invocation_id="no-write",
        path="/workspace/untouched.py",
        mutation_kind="edit",
    )
    changed = workspace / "changed.py"
    changed.write_text("before", encoding="utf-8")
    unknown = ledger.begin_intent(
        session_id="session-1",
        operation_id="op-unknown",
        invocation_id="unknown",
        path="/workspace/changed.py",
        mutation_kind="edit",
    )
    changed.write_text("possibly-agent", encoding="utf-8")

    recovered = {item.mutation_id: item for item in ledger.recover_pending("session-1")}
    assert recovered[no_write.mutation_id].status == "no_change"
    assert recovered[unknown.mutation_id].status == "manual_review"
    restored = ledger.restore(unknown.mutation_id, session_id="session-1", approved=True)
    assert restored.status == "restored"
    assert changed.read_text(encoding="utf-8") == "before"


def test_bulk_restore_skips_manual_review_records(tmp_path: Path) -> None:
    ledger, _, workspace = _ledger(tmp_path)
    target = workspace / "app.py"
    target.write_text("before", encoding="utf-8")
    applied = _apply(ledger, target, invocation_id="one", path="/workspace/app.py", content="agent")
    target.write_text("external", encoding="utf-8")
    with pytest.raises(MutationConcurrentChange):
        ledger.restore(applied.mutation_id, session_id="session-1", approved=True)

    assert ledger.restore_session("session-1", approved=True) == ()
    assert target.read_text(encoding="utf-8") == "external"
