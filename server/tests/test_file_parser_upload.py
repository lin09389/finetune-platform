"""Security and scheduling contracts for the file parser upload routes."""
from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import Headers, UploadFile

from api import file_parser as file_parser_api
from core import file_parser as core_file_parser
from core.file_parser import FileType, ParsedFile


class TrackingUploadFile(UploadFile):
    """UploadFile test double that records bounded read requests."""

    def __init__(self, content: bytes, filename: str, content_type: str) -> None:
        super().__init__(
            file=io.BytesIO(content),
            filename=filename,
            headers=Headers({"content-type": content_type}),
        )
        self.read_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return await super().read(size)


class FakeParser:
    def __init__(self) -> None:
        self.parse_thread_id: int | None = None
        self.save_thread_id: int | None = None
        self.seen_filenames: list[str] = []
        self.saved: list[tuple[str, str]] = []

    def is_supported(self, filename: str) -> bool:
        return filename.lower().endswith(".txt")

    async def parse_file(self, file_path: str, filename: str) -> ParsedFile:
        self.parse_thread_id = threading.get_ident()
        self.seen_filenames.append(filename)
        content = Path(file_path).read_text(encoding="utf-8")
        return ParsedFile(
            file_id=f"file-{len(self.seen_filenames)}",
            filename=filename,
            file_type=FileType.TXT,
            file_size=len(content.encode("utf-8")),
            content=content,
            chunks=[],
        )

    def save_file_content(self, file_id: str, content: str) -> None:
        self.save_thread_id = threading.get_ident()
        self.saved.append((file_id, content))


class FakeVectorService:
    def __init__(self) -> None:
        self.thread_id: int | None = None

    async def index_file(self, parsed_file: ParsedFile) -> tuple[str, list[str]]:
        self.thread_id = threading.get_ident()
        return "files-test", [parsed_file.file_id]


class ConcurrentParser(FakeParser):
    """Parser double that detects overlap across parse and save operations."""

    def __init__(self) -> None:
        super().__init__()
        self._state_lock = threading.Lock()
        self._parse_barrier = threading.Barrier(2)
        self.active_operations = 0
        self.max_active_operations = 0

    async def parse_file(self, file_path: str, filename: str) -> ParsedFile:
        with self._state_lock:
            self.active_operations += 1
            self.max_active_operations = max(
                self.max_active_operations,
                self.active_operations,
            )
        with contextlib.suppress(threading.BrokenBarrierError):
            self._parse_barrier.wait(timeout=0.25)
        time.sleep(0.01)
        return await super().parse_file(file_path, filename)

    def save_file_content(self, file_id: str, content: str) -> None:
        time.sleep(0.01)
        try:
            super().save_file_content(file_id, content)
        finally:
            with self._state_lock:
                self.active_operations -= 1


class ConcurrentVectorService(FakeVectorService):
    """Vector service double that detects concurrent index calls."""

    def __init__(self) -> None:
        super().__init__()
        self._state_lock = threading.Lock()
        self._index_barrier = threading.Barrier(2)
        self.active_calls = 0
        self.max_active_calls = 0

    async def index_file(self, parsed_file: ParsedFile) -> tuple[str, list[str]]:
        with self._state_lock:
            self.active_calls += 1
            self.max_active_calls = max(self.max_active_calls, self.active_calls)
        with contextlib.suppress(threading.BrokenBarrierError):
            self._index_barrier.wait(timeout=0.25)
        try:
            time.sleep(0.01)
            return await super().index_file(parsed_file)
        finally:
            with self._state_lock:
                self.active_calls -= 1


def _upload(content: bytes, filename: str = "notes.txt") -> TrackingUploadFile:
    return TrackingUploadFile(content, filename, "application/octet-stream")


@pytest.fixture
def fake_parser(monkeypatch: pytest.MonkeyPatch) -> FakeParser:
    parser = FakeParser()
    monkeypatch.setattr(core_file_parser, "get_file_parser", lambda: parser)
    return parser


@pytest.fixture
def temp_directories(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Path]:
    created: list[Path] = []

    def make_temp_dir() -> str:
        path = tmp_path / f"upload-{len(created)}"
        path.mkdir()
        created.append(path)
        return str(path)

    monkeypatch.setattr(file_parser_api.tempfile, "mkdtemp", make_temp_dir)
    return created


def test_http_upload_rejects_oversize_direct_api_request(
    monkeypatch: pytest.MonkeyPatch,
    fake_parser: FakeParser,
    temp_directories: list[Path],
) -> None:
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 5)
    app = FastAPI()
    app.include_router(file_parser_api.router, prefix="/file-parser")

    response = TestClient(app).post(
        "/file-parser/upload",
        files={"file": ("notes.txt", b"123456", "application/octet-stream")},
        data={"enable_vectorization": "false"},
    )

    assert response.status_code == 413
    assert fake_parser.parse_thread_id is None
    assert temp_directories and not temp_directories[0].exists()


@pytest.mark.asyncio
async def test_single_upload_enforces_configured_limit_with_bounded_reads(
    monkeypatch: pytest.MonkeyPatch,
    fake_parser: FakeParser,
    temp_directories: list[Path],
) -> None:
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 5)
    upload = _upload(b"123456")

    with pytest.raises(HTTPException) as raised:
        await file_parser_api.upload_file(upload, enable_vectorization=False)

    assert raised.value.status_code == 413
    assert upload.read_sizes
    assert -1 not in upload.read_sizes
    assert max(upload.read_sizes) <= 6
    assert fake_parser.parse_thread_id is None
    assert temp_directories and not temp_directories[0].exists()


@pytest.mark.asyncio
async def test_single_upload_preserves_extension_semantics_and_offloads_work(
    monkeypatch: pytest.MonkeyPatch,
    fake_parser: FakeParser,
    temp_directories: list[Path],
) -> None:
    vector_service = FakeVectorService()
    monkeypatch.setattr(core_file_parser, "get_file_vector_service", lambda: vector_service)
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)
    request_thread_id = threading.get_ident()

    response = await file_parser_api.upload_file(_upload(b"hello"), enable_vectorization=True)

    assert response.file_id == "file-1"
    assert response.filename == "notes.txt"
    assert response.file_type == "txt"
    assert response.file_size == 5
    assert fake_parser.parse_thread_id != request_thread_id
    assert fake_parser.save_thread_id != request_thread_id
    assert vector_service.thread_id != request_thread_id
    assert temp_directories and not temp_directories[0].exists()


@pytest.mark.asyncio
async def test_concurrent_uploads_serialize_shared_parser_parse_and_save(
    monkeypatch: pytest.MonkeyPatch,
    temp_directories: list[Path],
) -> None:
    parser = ConcurrentParser()
    monkeypatch.setattr(core_file_parser, "get_file_parser", lambda: parser)
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)

    responses = await asyncio.gather(
        file_parser_api.upload_file(_upload(b"first", "first.txt"), enable_vectorization=False),
        file_parser_api.upload_file(_upload(b"second", "second.txt"), enable_vectorization=False),
    )

    assert parser.max_active_operations == 1
    assert {response.filename for response in responses} == {"first.txt", "second.txt"}
    assert {content for _, content in parser.saved} == {"first", "second"}
    assert len(temp_directories) == 2
    assert all(not path.exists() for path in temp_directories)


@pytest.mark.asyncio
async def test_concurrent_uploads_serialize_shared_vector_indexing(
    monkeypatch: pytest.MonkeyPatch,
    fake_parser: FakeParser,
    temp_directories: list[Path],
) -> None:
    vector_service = ConcurrentVectorService()
    monkeypatch.setattr(core_file_parser, "get_file_vector_service", lambda: vector_service)
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)

    responses = await asyncio.gather(
        file_parser_api.upload_file(_upload(b"first", "first.txt"), enable_vectorization=True),
        file_parser_api.upload_file(_upload(b"second", "second.txt"), enable_vectorization=True),
    )

    assert vector_service.max_active_calls == 1
    assert {response.filename for response in responses} == {"first.txt", "second.txt"}
    assert len(fake_parser.saved) == 2
    assert len(temp_directories) == 2
    assert all(not path.exists() for path in temp_directories)


@pytest.mark.asyncio
async def test_single_upload_uses_real_parser_and_persists_success(
    monkeypatch: pytest.MonkeyPatch,
    temp_directories: list[Path],
    tmp_path: Path,
) -> None:
    parser = core_file_parser.FileParser(storage_dir=str(tmp_path / "storage"))
    monkeypatch.setattr(core_file_parser, "get_file_parser", lambda: parser)
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)

    response = await file_parser_api.upload_file(
        _upload(b"real parser"), enable_vectorization=False
    )

    assert response.file_type == "txt"
    assert response.file_size == len(b"real parser")
    assert (tmp_path / "storage" / f"{response.file_id}.txt").read_text(
        encoding="utf-8"
    ) == "real parser"
    assert temp_directories and not temp_directories[0].exists()


@pytest.mark.asyncio
async def test_batch_upload_counts_known_oversize_as_failed_item_and_sanitizes_name(
    monkeypatch: pytest.MonkeyPatch,
    fake_parser: FakeParser,
    temp_directories: list[Path],
) -> None:
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 5)
    oversize = _upload(b"123456", "too-large.txt")
    oversize.size = 6

    response = await file_parser_api.upload_multiple_files(
        [
            _upload(b"ok", "nested/ok.txt"),
            oversize,
            _upload(b"later", "later.txt"),
        ],
        enable_vectorization=False,
    )

    assert response.total_files == 3
    assert response.success_count == 2
    assert response.failed_count == 1
    assert [item.filename for item in response.files] == ["ok.txt", "later.txt"]
    assert fake_parser.seen_filenames == ["ok.txt", "later.txt"]
    assert len(temp_directories) == 2
    assert all(not path.exists() for path in temp_directories)


@pytest.mark.asyncio
async def test_batch_upload_keeps_count_and_item_failure_semantics(
    monkeypatch: pytest.MonkeyPatch,
    fake_parser: FakeParser,
    temp_directories: list[Path],
) -> None:
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)

    response = await file_parser_api.upload_multiple_files(
        [_upload(b"ok"), _upload(b"ignored", "ignored.pdf")],
        enable_vectorization=False,
    )

    assert response.total_files == 2
    assert response.success_count == 1
    assert response.failed_count == 1
    assert [item.filename for item in response.files] == ["notes.txt"]
    assert len(temp_directories) == 1
    assert not temp_directories[0].exists()


@pytest.mark.asyncio
async def test_batch_failure_logs_no_temp_path_or_file_content(
    monkeypatch: pytest.MonkeyPatch,
    temp_directories: list[Path],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    class FailingParser(FakeParser):
        async def parse_file(self, file_path: str, filename: str) -> ParsedFile:
            raise RuntimeError(f"{file_path}: secret-content")

    parser = FailingParser()
    monkeypatch.setattr(core_file_parser, "get_file_parser", lambda: parser)
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)
    caplog.set_level(logging.ERROR, logger=file_parser_api.__name__)

    response = await file_parser_api.upload_multiple_files(
        [_upload(b"secret-content")],
        enable_vectorization=False,
    )

    assert response.success_count == 0
    assert response.failed_count == 1
    assert str(tmp_path) not in caplog.text
    assert "secret-content" not in caplog.text
    assert temp_directories and not temp_directories[0].exists()


@pytest.mark.asyncio
async def test_batch_upload_preserves_ten_file_limit_error(
    monkeypatch: pytest.MonkeyPatch,
    fake_parser: FakeParser,
) -> None:
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)
    files = [_upload(b"x") for _ in range(11)]

    with pytest.raises(HTTPException) as raised:
        await file_parser_api.upload_multiple_files(files, enable_vectorization=False)

    assert raised.value.status_code == 400
    assert fake_parser.seen_filenames == []


@pytest.mark.asyncio
async def test_upload_cancellation_waits_for_parser_before_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    temp_directories: list[Path],
) -> None:
    started = threading.Event()
    release = threading.Event()

    class BlockingParser(FakeParser):
        async def parse_file(self, file_path: str, filename: str) -> ParsedFile:
            started.set()
            while not release.is_set():
                await asyncio.sleep(0.005)
            return await super().parse_file(file_path, filename)

    parser = BlockingParser()
    monkeypatch.setattr(core_file_parser, "get_file_parser", lambda: parser)
    monkeypatch.setattr(file_parser_api.settings, "max_upload_size", 20)

    task = asyncio.create_task(
        file_parser_api.upload_file(_upload(b"ok"), enable_vectorization=False)
    )
    assert await asyncio.to_thread(started.wait, 1)
    task.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert temp_directories and not temp_directories[0].exists()
