"""Path-containment regressions for workspace file persistence."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from workspace.file_manager import FileManager


def _manager(storage_dir: Path) -> FileManager:
    manager = object.__new__(FileManager)
    manager._storage_dir = storage_dir
    return manager


@pytest.mark.parametrize(
    ("project_id", "file_path"),
    [
        ("project-1", "../../outside.txt"),
        ("../outside-project", "file.txt"),
        ("project-1", str(Path.cwd().anchor + "outside.txt")),
    ],
)
def test_workspace_file_path_cannot_escape_storage_root(
    tmp_path: Path,
    project_id: str,
    file_path: str,
) -> None:
    manager = _manager(tmp_path / "workspaces")

    with pytest.raises(ValueError, match="workspace file path"):
        manager._get_file_path(project_id, file_path)


def test_workspace_file_path_normalizes_portable_separators(tmp_path: Path) -> None:
    storage_dir = tmp_path / "workspaces"
    manager = _manager(storage_dir)

    resolved = manager._get_file_path("project-1", r"docs\readme.md")

    assert resolved == storage_dir / "project-1" / "files" / "docs" / "readme.md"


def test_invalid_upload_path_is_rejected_before_project_or_cache_mutation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manager = _manager(tmp_path / "workspaces")
    manager._files = {}
    manager._files_lock = threading.RLock()
    project_lookups: list[str] = []

    class ProjectManagerProbe:
        def get_project(self, project_id: str):
            project_lookups.append(project_id)
            return object()

    monkeypatch.setattr(
        "workspace.file_manager.get_project_manager",
        lambda: ProjectManagerProbe(),
    )

    with pytest.raises(ValueError, match="workspace file path"):
        manager.upload_file("project-1", "../../outside.txt", b"blocked")

    assert project_lookups == []
    assert manager._files == {}
