from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)


def test_workspace_git_snapshot_reads_real_status_diff_and_commits(tmp_path: Path) -> None:
    from agent_runtime.workspace_git import WorkspaceGitService

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "agent@example.test")
    _git(tmp_path, "config", "user.name", "Agent Test")
    source = tmp_path / "app.py"
    source.write_text("print('one')\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "initial")
    source.write_text("print('two')\n", encoding="utf-8")

    snapshot = WorkspaceGitService(tmp_path).snapshot()

    assert snapshot["branch"]
    assert snapshot["dirty"] is True
    assert snapshot["files"] == [
        {"path": "app.py", "index_status": " ", "worktree_status": "M", "additions": 1, "deletions": 1}
    ]
    assert "print('two')" in snapshot["diff"]
    assert snapshot["commits"][0]["subject"] == "initial"
    assert str(tmp_path) not in repr(snapshot)


def test_workspace_git_typed_paths_reject_absolute_escape_and_git_internals(tmp_path: Path) -> None:
    from agent_runtime.workspace_git import WorkspaceGitError, WorkspaceGitService

    _git(tmp_path, "init")
    service = WorkspaceGitService(tmp_path)

    for value in (str(tmp_path / "app.py"), "../outside", ".git/config", "folder/../../outside"):
        with pytest.raises(WorkspaceGitError):
            service.normalize_paths([value])


def test_commit_and_discard_require_approval_and_discard_has_exact_recovery(tmp_path: Path) -> None:
    from agent_runtime.workspace_git import WorkspaceGitApprovalRequired, WorkspaceGitService

    repository = tmp_path / "repo"
    recovery = tmp_path / "managed-recovery"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "config", "user.email", "agent@example.test")
    _git(repository, "config", "user.name", "Agent Test")
    source = repository / "app.py"
    source.write_text("print('base')\n", encoding="utf-8")
    _git(repository, "add", "app.py")
    _git(repository, "commit", "-m", "initial")
    source.write_text("print('staged')\n", encoding="utf-8")
    _git(repository, "add", "app.py")
    source.write_text("print('working')\n", encoding="utf-8")
    extra = repository / "notes.txt"
    extra.write_bytes(b"untracked\x00bytes")
    service = WorkspaceGitService(repository, recovery_root=recovery)

    with pytest.raises(WorkspaceGitApprovalRequired):
        service.commit("unsafe", approved=False)
    with pytest.raises(WorkspaceGitApprovalRequired):
        service.discard(["app.py", "notes.txt"], approved=False)

    discarded = service.discard(["app.py", "notes.txt"], approved=True)
    assert discarded["recovery_id"].startswith("gitrec_")
    assert source.read_text(encoding="utf-8") == "print('base')\n"
    assert not extra.exists()

    restored = service.restore_recovery(discarded["recovery_id"], approved=True)
    assert restored["reverse_recovery_id"].startswith("gitrec_")
    assert source.read_text(encoding="utf-8") == "print('working')\n"
    assert extra.read_bytes() == b"untracked\x00bytes"
    assert "print('staged')" in service.snapshot()["staged_diff"]


def test_delete_branch_requires_approval_and_recovery_restores_ref(tmp_path: Path) -> None:
    from agent_runtime.workspace_git import WorkspaceGitApprovalRequired, WorkspaceGitService

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "agent@example.test")
    _git(tmp_path, "config", "user.name", "Agent Test")
    (tmp_path / "app.py").write_text("base\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "initial")
    _git(tmp_path, "branch", "feature/recover-me")
    service = WorkspaceGitService(tmp_path, recovery_root=tmp_path.parent / "recovery")

    with pytest.raises(WorkspaceGitApprovalRequired):
        service.delete_branch("feature/recover-me", approved=False)
    deleted = service.delete_branch("feature/recover-me", approved=True)
    assert deleted["recovery_id"].startswith("gitrec_")
    assert "feature/recover-me" not in service.list_branches()

    service.restore_recovery(deleted["recovery_id"], approved=True)
    assert "feature/recover-me" in service.list_branches()


def test_dirty_branch_switch_recovery_restores_branch_index_and_worktree(tmp_path: Path) -> None:
    from agent_runtime.workspace_git import WorkspaceGitService

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "agent@example.test")
    _git(tmp_path, "config", "user.name", "Agent Test")
    source = tmp_path / "app.py"
    source.write_text("base\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "initial")
    original_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()
    _git(tmp_path, "branch", "other")
    source.write_text("staged\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    source.write_text("working\n", encoding="utf-8")
    service = WorkspaceGitService(tmp_path, recovery_root=tmp_path.parent / "switch-recovery")

    switched = service.switch_branch("other", approved=True)
    recovery_id = switched["recovery_id"]
    assert service.snapshot()["branch"] == "other"
    service.restore_recovery(recovery_id, approved=True)

    restored = service.snapshot()
    assert restored["branch"] == original_branch
    assert source.read_text(encoding="utf-8") == "working\n"
    assert "staged" in restored["staged_diff"]
