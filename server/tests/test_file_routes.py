"""Regression tests for the workspace-owned ``/files`` HTTP surface."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

from workspace import file_api
from workspace.models import FileInfo, FileType, FileUploadResult


def _workspace_app() -> FastAPI:
    app = FastAPI()
    app.include_router(file_api.router, prefix="/files")
    return app


@pytest.fixture(autouse=True)
def _clear_upload_sessions():
    file_api.upload_sessions.clear()
    yield
    file_api.upload_sessions.clear()


def test_files_upload_never_uses_unbounded_read(monkeypatch) -> None:
    read_sizes: list[int] = []
    original_read = UploadFile.read

    async def tracked_read(upload: UploadFile, size: int = -1) -> bytes:
        read_sizes.append(size)
        return await original_read(upload, size)

    monkeypatch.setattr(file_api, "MAX_FILE_SIZE", 3)
    monkeypatch.setattr(UploadFile, "read", tracked_read)

    response = TestClient(_workspace_app()).post(
        "/files/upload",
        files={"file": ("too-large.txt", b"abcd", "text/plain")},
        data={"project_id": "project-1", "file_path": "too-large.txt"},
    )

    assert response.status_code == 413
    assert -1 not in read_sizes


@pytest.mark.parametrize(
    "payload",
    [
        {"file_size": 0, "chunk_count": 1, "chunk_size": 1},
        {"file_size": 1, "chunk_count": 0, "chunk_size": 1},
        {"file_size": 1, "chunk_count": 1, "chunk_size": 0},
    ],
)
def test_chunk_upload_init_rejects_non_positive_sizes(monkeypatch, payload) -> None:
    class FakeProjectManager:
        def get_project(self, _project_id: str):
            return object()

    class FakeFileManager:
        def get_file_by_path(self, _project_id: str, _file_path: str):
            return None

    monkeypatch.setattr(file_api, "get_project_manager", lambda: FakeProjectManager())
    monkeypatch.setattr(file_api, "get_file_manager", lambda: FakeFileManager())

    response = TestClient(_workspace_app()).post(
        "/files/upload/chunk/init",
        json={"project_id": "project-1", "file_path": "model.bin", **payload},
    )

    assert response.status_code == 422


def test_chunk_upload_init_rejects_inconsistent_plan(monkeypatch) -> None:
    class FakeProjectManager:
        def get_project(self, _project_id: str):
            return object()

    class FakeFileManager:
        def get_file_by_path(self, _project_id: str, _file_path: str):
            return None

    monkeypatch.setattr(file_api, "get_project_manager", lambda: FakeProjectManager())
    monkeypatch.setattr(file_api, "get_file_manager", lambda: FakeFileManager())

    response = TestClient(_workspace_app()).post(
        "/files/upload/chunk/init",
        json={
            "project_id": "project-1",
            "file_path": "model.bin",
            "file_size": 10,
            "chunk_count": 1,
            "chunk_size": 4,
        },
    )

    assert response.status_code == 400


def test_chunk_upload_never_uses_unbounded_read(monkeypatch) -> None:
    read_sizes: list[int] = []
    original_read = UploadFile.read

    async def tracked_read(upload: UploadFile, size: int = -1) -> bytes:
        read_sizes.append(size)
        return await original_read(upload, size)

    file_api.upload_sessions["upload-test"] = {
        "project_id": "project-1",
        "file_path": "model.bin",
        "file_size": 3,
        "file_hash": None,
        "chunk_count": 1,
        "chunk_size": 3,
        "uploaded_chunks": [],
        "chunks": {},
        "created_at": "2026-08-10T00:00:00",
    }
    monkeypatch.setattr(UploadFile, "read", tracked_read)

    response = TestClient(_workspace_app()).post(
        "/files/upload/chunk/upload-test/0",
        files={"chunk": ("chunk.bin", b"abcd", "application/octet-stream")},
    )

    assert response.status_code == 400
    assert -1 not in read_sizes


def test_chunk_upload_rejects_short_non_final_chunk() -> None:
    file_api.upload_sessions["upload-test"] = {
        "project_id": "project-1",
        "file_path": "model.bin",
        "file_size": 4,
        "file_hash": None,
        "chunk_count": 2,
        "chunk_size": 3,
        "uploaded_chunks": [],
        "chunks": {},
        "created_at": "2026-08-10T00:00:00",
    }

    response = TestClient(_workspace_app()).post(
        "/files/upload/chunk/upload-test/0",
        files={"chunk": ("chunk.bin", b"ab", "application/octet-stream")},
    )

    assert response.status_code == 400
    assert file_api.upload_sessions["upload-test"]["uploaded_chunks"] == []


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


def test_files_upload_rejects_invalid_workspace_path_without_leaking_detail(monkeypatch) -> None:
    class FakeFileManager:
        def upload_file(self, **_kwargs):
            raise ValueError(r"invalid path C:\private\secret.txt")

    monkeypatch.setattr(file_api, "get_file_manager", lambda: FakeFileManager())

    response = TestClient(_workspace_app()).post(
        "/files/upload",
        files={"file": ("secret.txt", b"abc", "text/plain")},
        data={"project_id": "project-1", "file_path": "../../secret.txt"},
    )

    assert response.status_code == 400
    assert "C:\\private" not in str(response.json())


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
