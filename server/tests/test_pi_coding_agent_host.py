from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.contracts import RuntimeCapabilities, RuntimeIdentity
from agent_runtime.pi_provider import PiRuntimeProvider, PiRuntimeSelectionError
from agent_runtime.protocol import (
    LifecyclePayload,
    ToolStartedFrame,
    TurnCompletedFrame,
    TurnStartedFrame,
    decode_frame,
)
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository


class _FakeCloudProviderRepository:
    """Grant assembly source: stable non-secret test credentials only."""

    def get(self, provider_id: str) -> dict[str, object]:
        return {
            "api_key": "host-test-grant-secret",
            "base_url": "http://127.0.0.1:9/v1",
            "interface_format": "openai",
        }


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


NOW = datetime(2026, 8, 9, 0, 0, tzinfo=UTC)


def _model_fact() -> dict[str, object]:
    return {
        "schemaVersion": "platform.model.v1",
        "provider": "python-provider",
        "modelId": "persisted-model",
        "api": "openai-completions",
        "name": "Persisted model",
        "reasoning": False,
        "input": ["text"],
        "contextWindow": 4096,
        "maxTokens": 512,
    }


def _register(registry: WorkerRegistry) -> None:
    grant = registry.bootstrap(
        identity=RuntimeIdentity(
            runtime_name="pi",
            runtime_version="0.83.0",
            instance_id="runtime-1",
            process_binding_id="process-1",
        ),
        capabilities=RuntimeCapabilities(),
    )
    registry.register(
        identity=grant.identity,
        capabilities=grant.capabilities,
        token=grant.token.reveal(),
        connection_id="connection-1",
    )


def _runtime(
    tmp_path: Path,
    *,
    adapter_facts: bool,
    resource_declarations: list[dict[str, object]] | None = None,
    trusted_platform_root: Path | None = None,
) -> tuple[AgentRuntimeRepository, WorkerRegistry, PiRuntimeProvider]:
    db_path = str(tmp_path / "pi-coding-agent-host.db")
    sessions = AgentSessionRepository(db_path)
    metadata: dict[str, object] = {
        "runtime_provider": "pi",
        "task_mode": "build",
        "workspace": {"id": "workspace-1", "path": str(tmp_path)},
        "tool_projection": {
            "application": "controlled",
            "allowed_tools": ["workspace.read_file"],
        },
    }
    if adapter_facts:
        metadata["pi_adapter_facts"] = {
            "model": _model_fact(),
            "workspace": {"workspaceId": "workspace-1"},
            "approval": {"policyVersion": "approval.v1"},
            "resources": {
                "schemaVersion": "platform.resource-manifest.v1",
                "resources": resource_declarations or [],
            },
        }
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Coding Agent Host",
            "provider": "openai",
            "model": "persisted-model",
            "project_path": str(tmp_path),
            "metadata": metadata,
        }
    )
    repository = AgentRuntimeRepository(db_path)
    registry = WorkerRegistry(repository=repository)
    _register(registry)
    return (
        repository,
        registry,
        PiRuntimeProvider(
            registry=registry,
            repository=repository,
            trusted_platform_root=trusted_platform_root,
        ),
    )


@pytest.mark.asyncio
async def test_default_host_is_coding_agent_and_requires_the_sdk_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PI_SESSION_HOST", raising=False)
    repository, registry, provider = _runtime(tmp_path, adapter_facts=True)
    handle = await provider.start_turn("session-1", "read the file")
    grant = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    frame = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert grant.type.value == "model.grant"
    assert frame.type.value == "runtime.start_turn"
    assert handle.turn_id == frame.payload.turn.turn_id
    assert any(
        "__pi_runtime_adapter_facts__" in tool for tool in frame.payload.turn.tools
    )
    assert len(repository.list_journal("session-1")) == 1


@pytest.mark.asyncio
async def test_coding_agent_host_requires_complete_facts_and_persists_safe_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    repository, registry, provider = _runtime(tmp_path, adapter_facts=True)
    handle = await provider.start_turn("session-1", "read the file")
    grant_frame = decode_frame(
        registry.require("runtime-1").connection.pop_outbound(0.1)
    )
    assert grant_frame.type.value == "model.grant"
    frame = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in frame.payload.turn.tools
        if "__pi_runtime_adapter_facts__" in tool
    )
    assert marker["host"] == "coding-agent"
    assert marker["model"]["provider"] == "python-provider"
    assert marker["workspace"] == {"workspaceId": "workspace-1"}
    assert "api_key" not in repr(marker).lower()
    assert handle.operation_id == frame.operation_id
    assert len(repository.list_journal("session-1")) == 1


@pytest.mark.asyncio
async def test_coding_agent_host_compiles_nonempty_resources_and_redacts_private_roots_from_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    (tmp_path / "AGENTS.md").write_text("trusted context\n", encoding="utf-8")
    declarations = [
        {
            "kind": "context",
            "canonicalReference": "AGENTS.md",
            "precedence": 0,
            "trustOrigin": "workspace",
        }
    ]
    repository, registry, provider = _runtime(
        tmp_path,
        adapter_facts=True,
        resource_declarations=declarations,
    )

    handle = await provider.start_turn("session-1", "read the file")
    grant_frame = decode_frame(
        registry.require("runtime-1").connection.pop_outbound(0.1)
    )
    assert grant_frame.type.value == "model.grant"
    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in outbound.payload.turn.tools
        if "__pi_runtime_adapter_facts__" in tool
    )
    resources = marker["resources"]
    assert resources["resources"][0]["canonicalReference"] == "AGENTS.md"
    assert resources["resources"][0]["byteSize"] == len(
        (tmp_path / "AGENTS.md").read_bytes()
    )
    assert len(resources["manifestDigest"]) == 64
    assert resources["workspaceRoot"] == str(tmp_path.resolve())
    assert "platformRoot" not in resources

    journal = repository.list_journal("session-1")
    journal_text = repr(journal)
    assert str(tmp_path.resolve()) not in journal_text
    durable_marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in journal[0]["payload"]["payload"]["turn"]["tools"]
        if "__pi_runtime_adapter_facts__" in tool
    )
    assert "workspaceRoot" not in durable_marker["resources"]
    assert "platformRoot" not in durable_marker["resources"]
    assert durable_marker["resources"]["manifestDigest"] == resources["manifestDigest"]
    assert handle.operation_id == outbound.operation_id


@pytest.mark.asyncio
async def test_coding_agent_default_provider_rejects_platform_origin_without_trusted_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    workspace = tmp_path / "workspace"
    platform = tmp_path / "platform"
    workspace.mkdir()
    platform.mkdir()
    (platform / "append.md").write_text("platform-only\n", encoding="utf-8")
    declarations = [
        {
            "kind": "append_prompt",
            "canonicalReference": "append.md",
            "precedence": 0,
            "trustOrigin": "platform",
        }
    ]
    repository, registry, provider = _runtime(
        workspace,
        adapter_facts=True,
        resource_declarations=declarations,
    )

    with pytest.raises(PiRuntimeSelectionError, match="resource fact"):
        await provider.start_turn("session-1", "read the file")
    assert not repository.list_journal("session-1")
    with pytest.raises(TimeoutError):
        registry.require("runtime-1").connection.pop_outbound(0.01)


@pytest.mark.asyncio
async def test_coding_agent_explicit_python_trusted_platform_root_allows_platform_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    workspace = tmp_path / "workspace"
    platform = tmp_path / "platform"
    workspace.mkdir()
    platform.mkdir()
    (platform / "append.md").write_text("platform-only\n", encoding="utf-8")
    declarations = [
        {
            "kind": "append_prompt",
            "canonicalReference": "append.md",
            "precedence": 0,
            "trustOrigin": "platform",
        }
    ]
    repository, registry, provider = _runtime(
        workspace,
        adapter_facts=True,
        resource_declarations=declarations,
        trusted_platform_root=platform,
    )

    handle = await provider.start_turn("session-1", "read the file")
    grant_frame = decode_frame(
        registry.require("runtime-1").connection.pop_outbound(0.1)
    )
    assert grant_frame.type.value == "model.grant"
    outbound = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in outbound.payload.turn.tools
        if "__pi_runtime_adapter_facts__" in tool
    )
    assert marker["resources"]["workspaceRoot"] == str(workspace.resolve())
    assert marker["resources"]["platformRoot"] == str(platform.resolve())
    journal = repository.list_journal("session-1")
    durable_marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in journal[0]["payload"]["payload"]["turn"]["tools"]
        if "__pi_runtime_adapter_facts__" in tool
    )
    assert "platformRoot" not in durable_marker["resources"]
    assert handle.operation_id == outbound.operation_id


@pytest.mark.asyncio
async def test_coding_agent_host_fails_closed_before_accept_when_facts_are_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    repository, registry, provider = _runtime(tmp_path, adapter_facts=False)
    with pytest.raises(PiRuntimeSelectionError, match="adapter facts"):
        await provider.start_turn("session-1", "read the file")
    assert not any(
        event.get("event_type") == "runtime.command.accepted"
        for event in repository.list_journal("session-1")
    )


@pytest.mark.asyncio
async def test_invalid_python_host_selection_fails_closed_before_worker_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "deepagents")
    repository, registry, provider = _runtime(tmp_path, adapter_facts=False)
    with pytest.raises(PiRuntimeSelectionError, match="host selection"):
        await provider.start_turn("session-1", "read the file")
    assert not repository.list_journal("session-1")


@pytest.mark.asyncio
async def test_coding_agent_inbound_domains_are_journaled_in_arrival_order_not_dropped_by_local_sequences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    repository, registry, provider = _runtime(tmp_path, adapter_facts=True)
    handle = await provider.start_turn("session-1", "read the file")
    registry.require("runtime-1").connection.pop_outbound(0.1)
    registry.require("runtime-1").connection.pop_outbound(0.1)

    await provider.handle_frame(
        TurnStartedFrame(
            frame_id="lifecycle-start",
            correlation_id=handle.turn_id,
            session_id="session-1",
            operation_id=handle.operation_id,
            sequence=900,
            sent_at=NOW,
            payload=LifecyclePayload(turn_id=handle.turn_id),
        ),
        runtime_instance_id="runtime-1",
    )
    await provider.handle_frame(
        ToolStartedFrame(
            frame_id="lifecycle-tool",
            correlation_id="tool-call-1",
            session_id="session-1",
            operation_id=handle.operation_id,
            sequence=0,
            sent_at=NOW,
            payload=LifecyclePayload(
                turn_id=handle.turn_id, tool_call_id="tool-call-1"
            ),
        ),
        runtime_instance_id="runtime-1",
    )
    await provider.handle_frame(
        TurnCompletedFrame(
            frame_id="lifecycle-completed",
            correlation_id=handle.turn_id,
            session_id="session-1",
            operation_id=handle.operation_id,
            sequence=1,
            sent_at=NOW,
            payload=LifecyclePayload(
                turn_id=handle.turn_id, final_message_id="message-completed-1"
            ),
        ),
        runtime_instance_id="runtime-1",
    )

    journal = repository.list_journal("session-1")
    assert [event["event_type"] for event in journal] == [
        "runtime.command.accepted",
        "turn.started",
        "tool.started",
        "turn.completed",
    ]
    assert [event["sequence"] for event in journal] == list(range(len(journal)))
