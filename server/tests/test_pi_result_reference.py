from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent_runtime.contracts import CanonicalToolInvocation
from agent_runtime.result_store import ManagedResultStore
from agent_runtime.tool_bridge import PiToolBridge

NOW = datetime(2026, 8, 5, 2, 0, tzinfo=UTC)


def _invocation(
    name: str,
    arguments: dict[str, object],
    *,
    invocation_id: str,
    session_id: str = "session-1",
) -> CanonicalToolInvocation:
    return CanonicalToolInvocation(
        invocation_id=invocation_id,
        tool_call_id=f"call-{invocation_id}",
        operation_id="operation-1",
        session_id=session_id,
        turn_id="turn-1",
        canonical_tool_name=name,
        arguments=arguments,
        idempotency_key=f"key-{invocation_id}",
        sequence=0,
        requested_at=NOW,
    )


def _bridge(tmp_path: Path, *, session_id: str = "session-1", workspace_id: str = "workspace-1") -> PiToolBridge:
    return PiToolBridge.for_session(
        {
            "id": session_id,
            "agent_id": "build",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "workspace": {"id": workspace_id, "path": str(tmp_path)},
            },
        },
        project_root=tmp_path,
        result_store=ManagedResultStore(
            tmp_path / ".managed-results",
            max_artifact_bytes=256_000,
            max_read_bytes=32_000,
            default_ttl=timedelta(hours=1),
            clock=lambda: NOW,
        ),
    )


@pytest.mark.asyncio
async def test_large_gateway_output_returns_result_ref_and_managed_reader(tmp_path: Path) -> None:
    (tmp_path / "large.txt").write_text("needle-" + "x" * 70_000, encoding="utf-8")
    bridge = _bridge(tmp_path)

    result = await bridge.invoke(
        _invocation(
            "workspace.read_file",
            {"file_path": "/workspace/large.txt", "offset": 0, "limit": 10},
            invocation_id="large-read",
        )
    )

    assert result.status == "success"
    assert result.result_ref is not None
    assert result.output is None
    assert result.inline_text is not None
    assert len(result.inline_text.encode("utf-8")) < 1024
    assert str(tmp_path) not in repr(result)
    assert "workspace.read_result" in bridge.projection.tool_names

    chunk = await bridge.invoke(
        _invocation(
            "workspace.read_result",
            {"ref_id": result.result_ref.ref_id, "offset": 0, "limit": 1024},
            invocation_id="managed-read",
        )
    )
    assert chunk.status == "success"
    assert chunk.output is not None
    assert "needle-" in str(chunk.output["content"])
    assert chunk.output["eof"] is False


@pytest.mark.asyncio
async def test_result_reference_is_not_readable_by_another_session_or_workspace(tmp_path: Path) -> None:
    (tmp_path / "large.txt").write_text("x" * 70_000, encoding="utf-8")
    owner = _bridge(tmp_path)
    result = await owner.invoke(
        _invocation(
            "workspace.read_file",
            {"file_path": "/workspace/large.txt", "offset": 0, "limit": 10},
            invocation_id="owner-read",
        )
    )
    assert result.result_ref is not None

    other = _bridge(tmp_path, session_id="session-2", workspace_id="workspace-2")
    denied = await other.invoke(
        _invocation(
            "workspace.read_result",
            {"ref_id": result.result_ref.ref_id, "offset": 0, "limit": 32},
            invocation_id="cross-read",
            session_id="session-2",
        )
    )
    assert denied.status == "error"
    assert denied.error_code == "handler_error"
    assert str(tmp_path) not in repr(denied)


@pytest.mark.asyncio
async def test_small_gateway_output_stays_inline(tmp_path: Path) -> None:
    (tmp_path / "small.txt").write_text("small", encoding="utf-8")
    bridge = _bridge(tmp_path)
    result = await bridge.invoke(
        _invocation(
            "workspace.read_file",
            {"file_path": "/workspace/small.txt", "offset": 0, "limit": 10},
            invocation_id="small-read",
        )
    )

    assert result.status == "success"
    assert result.result_ref is None
    assert result.output is not None
    assert result.output["content"] == "small"
