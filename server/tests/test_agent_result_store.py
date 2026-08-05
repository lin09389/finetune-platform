from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent_runtime.contracts import ResultArtifactKind
from agent_runtime.result_store import (
    ManagedResultExpired,
    ManagedResultIntegrityError,
    ManagedResultNotFound,
    ManagedResultOwnershipError,
    ManagedResultRangeError,
    ManagedResultStore,
    ManagedResultTooLarge,
)

NOW = datetime(2026, 8, 5, 1, 0, tzinfo=UTC)


def _store(tmp_path: Path, *, now: datetime = NOW, max_artifact_bytes: int = 4096) -> ManagedResultStore:
    return ManagedResultStore(
        tmp_path / "managed-results",
        max_artifact_bytes=max_artifact_bytes,
        max_read_bytes=32,
        default_ttl=timedelta(hours=1),
        clock=lambda: now,
    )


def test_store_returns_opaque_reference_and_reads_authorized_ranges(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result_ref = store.put_text(
        session_id="session-1",
        workspace_id="workspace-1",
        text="alpha-beta-gamma",
        artifact_kind=ResultArtifactKind.TOOL_OUTPUT,
        content_type="application/json",
    )

    assert result_ref.ref_id.startswith("res_")
    assert str(tmp_path) not in repr(result_ref)
    first = store.read_text(
        result_ref.ref_id,
        session_id="session-1",
        workspace_id="workspace-1",
        offset=0,
        limit=5,
    )
    assert first.content == "alpha"
    assert first.offset == 0
    assert first.next_offset == 5
    assert first.total_bytes == len("alpha-beta-gamma")
    assert first.eof is False


def test_store_redacts_credentials_and_host_paths_before_persistence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result_ref = store.put_text(
        session_id="session-1",
        workspace_id="workspace-1",
        text='{"api_key":"secret-value","path":"C:\\\\Users\\\\JHJ\\\\private.txt"}',
    )

    stored = store.read_text(
        result_ref.ref_id,
        session_id="session-1",
        workspace_id="workspace-1",
        offset=0,
        limit=32,
    ).content
    assert "secret-value" not in stored
    assert "C:\\Users" not in stored


def test_store_rejects_oversized_payload_and_read_range(tmp_path: Path) -> None:
    store = _store(tmp_path, max_artifact_bytes=16)
    with pytest.raises(ManagedResultTooLarge):
        store.put_text(session_id="session-1", workspace_id="workspace-1", text="x" * 17)

    result_ref = store.put_text(session_id="session-1", workspace_id="workspace-1", text="x" * 16)
    with pytest.raises(ManagedResultRangeError):
        store.read_text(
            result_ref.ref_id,
            session_id="session-1",
            workspace_id="workspace-1",
            offset=0,
            limit=33,
        )


def test_store_keeps_utf8_ranges_on_character_boundaries(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result_ref = store.put_text(session_id="session-1", workspace_id="workspace-1", text="甲乙丙")
    first = store.read_text(
        result_ref.ref_id,
        session_id="session-1",
        workspace_id="workspace-1",
        offset=0,
        limit=4,
    )
    assert first.content == "甲"
    assert first.next_offset == 3
    with pytest.raises(ManagedResultRangeError, match="UTF-8 boundary"):
        store.read_text(
            result_ref.ref_id,
            session_id="session-1",
            workspace_id="workspace-1",
            offset=1,
            limit=3,
        )


@pytest.mark.parametrize(
    ("session_id", "workspace_id"),
    (("session-2", "workspace-1"), ("session-1", "workspace-2")),
)
def test_store_rejects_cross_owner_reads(tmp_path: Path, session_id: str, workspace_id: str) -> None:
    store = _store(tmp_path)
    result_ref = store.put_text(session_id="session-1", workspace_id="workspace-1", text="owned")

    with pytest.raises(ManagedResultOwnershipError):
        store.read_text(
            result_ref.ref_id,
            session_id=session_id,
            workspace_id=workspace_id,
            offset=0,
            limit=5,
        )


@pytest.mark.parametrize("ref_id", ("../escape", "res_/escape", "C:\\escape", "not-an-id"))
def test_store_rejects_traversal_and_unknown_references(tmp_path: Path, ref_id: str) -> None:
    store = _store(tmp_path)
    with pytest.raises(ManagedResultNotFound):
        store.read_text(
            ref_id,
            session_id="session-1",
            workspace_id="workspace-1",
            offset=0,
            limit=1,
        )


def test_store_expires_and_cleans_up_artifacts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result_ref = store.put_text(
        session_id="session-1",
        workspace_id="workspace-1",
        text="temporary",
        ttl=timedelta(seconds=1),
    )
    expired_store = _store(tmp_path, now=NOW + timedelta(seconds=2))

    with pytest.raises(ManagedResultExpired):
        expired_store.read_text(
            result_ref.ref_id,
            session_id="session-1",
            workspace_id="workspace-1",
            offset=0,
            limit=8,
        )
    assert expired_store.cleanup_expired() == 1
    with pytest.raises(ManagedResultNotFound):
        expired_store.read_text(
            result_ref.ref_id,
            session_id="session-1",
            workspace_id="workspace-1",
            offset=0,
            limit=8,
        )


def test_store_detects_missing_and_corrupt_artifacts_without_exposing_paths(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ManagedResultNotFound) as missing:
        store.read_text(
            "res_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            session_id="session-1",
            workspace_id="workspace-1",
            offset=0,
            limit=1,
        )
    assert str(tmp_path) not in str(missing.value)

    result_ref = store.put_text(session_id="session-1", workspace_id="workspace-1", text="original")
    content_path = next((tmp_path / "managed-results").glob("*.txt"))
    content_path.write_text("tampered", encoding="utf-8")
    with pytest.raises(ManagedResultIntegrityError) as corrupt:
        store.read_text(
            result_ref.ref_id,
            session_id="session-1",
            workspace_id="workspace-1",
            offset=0,
            limit=8,
        )
    assert str(tmp_path) not in str(corrupt.value)
