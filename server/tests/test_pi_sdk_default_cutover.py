"""Task 17 default-host and legacy transport cutover gates.

These tests intentionally describe the post-cutover contract before the
implementation is changed.  They are structural release gates, not a
substitute for the real Task 16 desktop evidence.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from agent_runtime.pi_provider import PiRuntimeSelectionError, _session_host

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_missing_host_defaults_to_coding_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PI_SESSION_HOST", raising=False)

    assert _session_host() == "coding-agent"


def test_core_is_not_a_post_cutover_host_or_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "core")

    with pytest.raises(PiRuntimeSelectionError):
        _session_host()


def test_agent_session_api_has_no_legacy_sse_stream_routes() -> None:
    source_path = REPO_ROOT / "server" / "api" / "agent_sessions.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))
    function_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }

    assert "stream_agent_session_events" not in function_names
    assert "stream_all_agent_session_events" not in function_names
    assert "text/event-stream" not in source
    assert "/events/stream" not in source
    assert "since_event_id" not in source


def test_legacy_renderer_stream_module_is_removed_from_the_production_closure() -> None:
    route_source = (
        REPO_ROOT / "client" / "src" / "agent" / "workbench" / "AgentWorkbenchRoute.tsx"
    ).read_text(encoding="utf-8")

    assert "AgentWorkbenchPage" not in route_source
    assert "agentTransport" not in route_source
    assert not (REPO_ROOT / "client" / "src" / "utils" / "agentSessionStream.ts").exists()


def test_legacy_workbench_transport_closure_is_deleted_not_stubbed() -> None:
    legacy_only_paths = (
        REPO_ROOT / "client" / "src" / "agent" / "transport" / "agentTransport.ts",
        REPO_ROOT / "client" / "src" / "agent" / "runtime" / "useAgentWorkbench.ts",
        REPO_ROOT / "client" / "src" / "agent" / "workbench" / "AgentWorkbenchPage.tsx",
    )

    for path in legacy_only_paths:
        assert not path.exists(), f"legacy production closure remains: {path}"


def test_agent_source_has_no_legacy_transport_symbols_or_compatibility_shim() -> None:
    source_root = REPO_ROOT / "client" / "src" / "agent"
    forbidden = (
        "AgentWorkbenchPage",
        "useAgentWorkbench",
        "agentTransport",
        "legacy_transport_removed",
    )

    matches = []
    for path in source_root.rglob("*.ts"):
        source = path.read_text(encoding="utf-8")
        matches.extend(f"{path.relative_to(REPO_ROOT)}:{token}" for token in forbidden if token in source)
    for path in source_root.rglob("*.tsx"):
        source = path.read_text(encoding="utf-8")
        matches.extend(f"{path.relative_to(REPO_ROOT)}:{token}" for token in forbidden if token in source)

    assert matches == []


def test_agent_route_has_no_legacy_transport_compatibility_prop() -> None:
    route_source = (
        REPO_ROOT / "client" / "src" / "agent" / "workbench" / "AgentWorkbenchRoute.tsx"
    ).read_text(encoding="utf-8")

    assert "transport?:" not in route_source
