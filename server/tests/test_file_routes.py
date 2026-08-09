"""Regression tests for the workspace-owned ``/files`` HTTP surface."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from workspace import file_api
from workspace.models import FileInfo, FileType, FileUploadResult


def _workspace_app() -> FastAPI:
    app = FastAPI()
    app.include_router(file_api.router, prefix="/files")
    return app


def test_files_upload_uses_workspace_project_and_relative_path_contract(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeFileManager:
        def upload_file(self, **kwargs):
            captured.update(kwargs)
            return FileUploadResult(
                file_id="file-workspace-1",
                path="docs/readme.md",
                size=3,
                version=1,
                is_new=True,
                message="上传成功",
            )

    monkeypatch.setattr(file_api, "get_file_manager", lambda: FakeFileManager())

    response = TestClient(_workspace_app()).post(
        "/files/upload",
        files={"file": ("readme.md", b"abc", "text/markdown")},
        data={"project_id": "project-1", "file_path": "docs/readme.md"},
    )

    assert response.status_code == 200
    assert response.json()["file_id"] == "file-workspace-1"
    assert captured == {
        "project_id": "project-1",
        "file_path": "docs/readme.md",
        "content": b"abc",
        "message": "上传文件 readme.md",
        "author": None,
    }


def test_files_search_is_project_scoped_and_matches_workspace_paths(monkeypatch) -> None:
    requested_projects: list[str] = []

    class FakeFileManager:
        def list_files(self, project_id: str):
            requested_projects.append(project_id)
            return [
                FileInfo(
                    project_id=project_id,
                    path="docs/readme.md",
                    name="readme.md",
                    file_type=FileType.DOCUMENT,
                ),
                FileInfo(
                    project_id=project_id,
                    path="src/app.py",
                    name="app.py",
                    file_type=FileType.CODE,
                ),
            ]

    monkeypatch.setattr(file_api, "get_file_manager", lambda: FakeFileManager())

    response = TestClient(_workspace_app()).post(
        "/files/search",
        json={"project_id": "project-1", "query": "readme"},
    )

    assert response.status_code == 200
    assert requested_projects == ["project-1"]
    assert response.json()["total"] == 1
    assert response.json()["results"][0]["file"]["path"] == "docs/readme.md"


def test_files_delete_uses_workspace_file_manager(monkeypatch) -> None:
    deleted: list[str] = []

    class FakeFileManager:
        def delete_file(self, file_id: str) -> bool:
            deleted.append(file_id)
            return True

    monkeypatch.setattr(file_api, "get_file_manager", lambda: FakeFileManager())

    response = TestClient(_workspace_app()).delete("/files/file-workspace-1")

    assert response.status_code == 200
    assert deleted == ["file-workspace-1"]
    assert response.json() == {
        "success": True,
        "file_id": "file-workspace-1",
        "message": "文件已删除",
    }
