from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_runtime.approval_resume import PiApprovalStale
from agent_runtime.contracts import (
    CanonicalToolInvocation,
    ModelCompletion,
    ModelRequest,
    RuntimeCapabilities,
    RuntimeIdentity,
)
from agent_runtime.pi_provider import PiRuntimeProvider
from agent_runtime.protocol import ToolInvokeFrame, decode_frame
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository
from agent_session.services.approval_service import ApprovalService
from fastapi import BackgroundTasks

from tests.test_pi_steering_queue import _FakeCloudProviderRepository

NOW = datetime(2026, 8, 5, 3, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a stable, non-secret provider record for native Pi grants."""

    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


def _runtime(
    tmp_path: Path,
    *,
    allowed_tools: tuple[str, ...] = ("workspace.write_file", "workspace.edit_file"),
) -> tuple[AgentRuntimeRepository, WorkerRegistry, PiRuntimeProvider]:
    db_path = str(tmp_path / "pi-approval.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi approval",
            "provider": "openai",
            "model": "server-authoritative-model",
            "project_path": str(tmp_path),
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "autonomy_mode": "safe_auto",
                "workspace": {"id": "workspace-1", "path": str(tmp_path)},
                "tool_projection": {
                    "application": "controlled",
                    "allowed_tools": list(allowed_tools),
                },
                "pi_adapter_facts": {
                    "model": {
                        "schemaVersion": "platform.model.v1",
                        "provider": "openai",
                        "modelId": "server-authoritative-model",
                        "api": "openai-completions",
                        "name": "Server authoritative model",
                        "reasoning": False,
                        "input": ["text"],
                        "contextWindow": 4096,
                        "maxTokens": 512,
                    },
                    "workspace": {"workspaceId": "workspace-1"},
                    "approval": {"policyVersion": "approval.v1"},
                    "resources": {
                        "schemaVersion": "platform.resource-manifest.v1",
                        "resources": [],
                    },
                },
            },
        }
    )
    repository = AgentRuntimeRepository(db_path)
    registry = WorkerRegistry(repository=repository)
    _register(registry, "runtime-1", "process-1", "connection-1")
    return (
        repository,
        registry,
        PiRuntimeProvider(registry=registry, repository=repository),
    )


def _register(
    registry: WorkerRegistry, instance: str, process: str, connection: str
) -> None:
    grant = registry.bootstrap(
        identity=RuntimeIdentity(
            runtime_name="pi",
            runtime_version="0.83.0",
            instance_id=instance,
            process_binding_id=process,
        ),
        capabilities=RuntimeCapabilities(),
    )
    registry.register(
        identity=grant.identity,
        capabilities=grant.capabilities,
        token=grant.token.reveal(),
        connection_id=connection,
    )


def _drain_start_frames(registry: WorkerRegistry, instance: str = "runtime-1") -> None:
    connection = registry.require(instance).connection
    assert decode_frame(connection.pop_outbound(0.1)).type.value == "model.grant"
    assert decode_frame(connection.pop_outbound(0.1)).type.value == "runtime.start_turn"


def _persist_tool_call(
    repository: AgentRuntimeRepository,
    *,
    operation_id: str,
    turn_id: str,
    invocation: CanonicalToolInvocation,
) -> None:
    request = ModelRequest(
        request_id="request-1",
        operation_id=operation_id,
        session_id="session-1",
        turn_id=turn_id,
        model_ref="server-authoritative-model",
        messages=({"role": "user", "content": "write the file"},),
        tools=({"name": invocation.canonical_tool_name},),
        idempotency_key="model-request-1",
        sequence=1,
        requested_at=NOW,
    )
    repository.append_model_request(
        session_id="session-1",
        frame_id="model-request-1",
        operation_id=operation_id,
        request=request.model_dump(mode="json"),
    )
    completion = ModelCompletion(
        request_id="request-1",
        operation_id=operation_id,
        session_id="session-1",
        stop_reason="tool_use",
        assistant_message={
            "role": "assistant",
            "content": [
                {
                    "type": "toolCall",
                    "id": invocation.tool_call_id,
                    "name": invocation.canonical_tool_name,
                    "arguments": dict(invocation.arguments),
                }
            ],
        },
        completed_at=NOW,
    )
    repository.append_model_event(
        session_id="session-1",
        frame_id="model-completion-1",
        operation_id=operation_id,
        request_id="request-1",
        event_type="model.completion",
        payload={"completion": completion.model_dump(mode="json")},
        status="completed",
    )


async def _suspend_write(
    tmp_path: Path,
) -> tuple[
    AgentRuntimeRepository,
    WorkerRegistry,
    PiRuntimeProvider,
    CanonicalToolInvocation,
    str,
]:
    repository, registry, provider = _runtime(tmp_path)
    handle = await provider.start_turn("session-1", "write the file")
    _drain_start_frames(registry)
    invocation = CanonicalToolInvocation(
        invocation_id="invocation-write-1",
        tool_call_id="call-write-1",
        operation_id=handle.operation_id,
        session_id="session-1",
        turn_id=handle.turn_id,
        canonical_tool_name="workspace.write_file",
        arguments={"file_path": "/workspace/output.txt", "content": "approved content"},
        idempotency_key="invocation-write-1",
        sequence=2,
        requested_at=NOW,
    )
    _persist_tool_call(
        repository,
        operation_id=handle.operation_id,
        turn_id=handle.turn_id,
        invocation=invocation,
    )
    await provider.handle_frame(
        ToolInvokeFrame(
            frame_id="tool-invoke-write-1",
            correlation_id=invocation.invocation_id,
            session_id="session-1",
            operation_id=handle.operation_id,
            sequence=2,
            sent_at=NOW,
            payload={"invocation": invocation},
        ),
        runtime_instance_id="runtime-1",
    )
    approvals = repository.list_approvals("session-1")
    parts = AgentSessionRepository(repository.db_path).list_parts("session-1")
    assert len(approvals) == 1 and approvals[0]["decision"] == "pending"
    assert len(parts) == 1 and parts[0]["status"] == "pending"
    return repository, registry, provider, invocation, str(parts[0]["id"])


async def _suspend_execute(
    tmp_path: Path,
    command: str,
) -> tuple[
    AgentRuntimeRepository,
    WorkerRegistry,
    PiRuntimeProvider,
    CanonicalToolInvocation,
    str,
]:
    repository, registry, provider = _runtime(
        tmp_path,
        allowed_tools=("workspace.execute", "workspace.run_tests"),
    )
    handle = await provider.start_turn("session-1", "run the approved command")
    _drain_start_frames(registry)
    invocation = CanonicalToolInvocation(
        invocation_id="invocation-execute-1",
        tool_call_id="call-execute-1",
        operation_id=handle.operation_id,
        session_id="session-1",
        turn_id=handle.turn_id,
        canonical_tool_name="workspace.execute",
        arguments={"command": command, "timeout": 10},
        idempotency_key="invocation-execute-1",
        sequence=2,
        requested_at=NOW,
    )
    _persist_tool_call(
        repository,
        operation_id=handle.operation_id,
        turn_id=handle.turn_id,
        invocation=invocation,
    )
    await provider.handle_frame(
        ToolInvokeFrame(
            frame_id="tool-invoke-execute-1",
            correlation_id=invocation.invocation_id,
            session_id="session-1",
            operation_id=handle.operation_id,
            sequence=2,
            sent_at=NOW,
            payload={"invocation": invocation},
        ),
        runtime_instance_id="runtime-1",
    )
    parts = AgentSessionRepository(repository.db_path).list_parts("session-1")
    assert len(parts) == 1 and parts[0]["status"] == "pending"
    return repository, registry, provider, invocation, str(parts[0]["id"])


@pytest.mark.parametrize(
    "failure_step",
    [
        "journal",
        "invocation",
        "approval",
        "permission_part",
        "session_status",
        "projection",
        "outbox",
    ],
)
@pytest.mark.asyncio
async def test_approval_suspension_rolls_back_every_authority_write(
    tmp_path: Path,
    failure_step: str,
) -> None:
    repository, registry, provider = _runtime(tmp_path)
    handle = await provider.start_turn("session-1", "write the file")
    registry.require("runtime-1").connection.pop_outbound(0.1)
    invocation = CanonicalToolInvocation(
        invocation_id="failure-invocation",
        tool_call_id="failure-call",
        operation_id=handle.operation_id,
        session_id="session-1",
        turn_id=handle.turn_id,
        canonical_tool_name="workspace.write_file",
        arguments={"file_path": "/workspace/output.txt", "content": "never"},
        idempotency_key="failure-invocation",
        sequence=2,
        requested_at=NOW,
    )
    repository.append_runtime_event(
        session_id="session-1",
        frame_id="failure-invocation-requested",
        operation_id=handle.operation_id,
        event_type="invocation.requested",
        payload={"invocation": invocation.model_dump(mode="json")},
        invocation=invocation.model_dump(mode="json"),
    )
    baseline_journal = len(repository.list_journal("session-1"))

    def inject(step: str) -> None:
        if step == failure_step:
            raise RuntimeError(f"injected after {step}")

    with pytest.raises(RuntimeError, match=failure_step), repository.unit_of_work(
        failure_injector=inject,
    ) as uow:
        uow.suspend_tool_approval(
            session_id="session-1",
            frame_id="failure-approval-suspend",
            operation_id=handle.operation_id,
            invocation_id=invocation.invocation_id,
            approval={
                "approval_id": "failure-approval",
                "invocation_id": invocation.invocation_id,
                "tool_call_id": invocation.tool_call_id,
                "operation_id": invocation.operation_id,
                "session_id": invocation.session_id,
                "decision": "pending",
                "canonical_tool_name": invocation.canonical_tool_name,
            },
            title="Confirm write",
            content="Paused before dispatch.",
            public_event={
                "event_type": "permission_asked",
                "message": "Pi tool requires approval",
                "payload": {"runtime": "pi"},
            },
        )

    sessions = AgentSessionRepository(repository.db_path)
    assert len(repository.list_journal("session-1")) == baseline_journal
    assert repository.get_invocation(invocation.invocation_id)["status"] == "requested"
    assert repository.list_approvals("session-1") == []
    assert sessions.list_parts("session-1") == []
    assert sessions.get_session("session-1")["status"] == "running"


@pytest.mark.parametrize(
    "failure_step",
    ["approval_resolution", "invocation_resolution", "permission_part_resolution"],
)
@pytest.mark.asyncio
async def test_approval_resolution_rolls_back_decision_and_dispatchability(
    tmp_path: Path,
    failure_step: str,
) -> None:
    repository, _registry, _provider, invocation, part_id = await _suspend_write(
        tmp_path
    )
    approval = repository.list_approvals("session-1")[0]
    baseline_journal = len(repository.list_journal("session-1"))
    operation_id = f"failure-resolution-{failure_step}"

    def inject(step: str) -> None:
        if step == failure_step:
            raise RuntimeError(f"injected after {step}")

    with pytest.raises(RuntimeError, match=failure_step), repository.unit_of_work(
        failure_injector=inject,
    ) as uow:
        uow.resolve_tool_approval(
            session_id="session-1",
            frame_id=f"frame-{operation_id}",
            operation_id=operation_id,
            approval_id=str(approval["approval_id"]),
            part_id=part_id,
            decision="approve",
            resolution={
                "approval_id": approval["approval_id"],
                "invocation_id": invocation.invocation_id,
                "tool_call_id": invocation.tool_call_id,
                "operation_id": operation_id,
                "session_id": "session-1",
                "decision": "approve",
                "idempotency_key": operation_id,
                "resolved_at": NOW.isoformat(),
            },
            public_event={
                "event_type": "permission_decided",
                "message": "Pi tool approval was resolved",
                "payload": {"runtime": "pi"},
            },
        )

    sessions = AgentSessionRepository(repository.db_path)
    assert len(repository.list_journal("session-1")) == baseline_journal
    assert repository.get_operation("session-1", operation_id) is None
    assert (
        repository.get_approval(str(approval["approval_id"]))["decision"] == "pending"
    )
    assert (
        repository.get_invocation(invocation.invocation_id)["status"]
        == "pending_approval"
    )
    assert sessions.get_part(part_id)["status"] == "pending"
    assert sessions.get_session("session-1")["status"] == "waiting_approval"


@pytest.mark.asyncio
async def test_write_suspends_before_dispatch_and_approved_invocation_runs_once(
    tmp_path: Path,
) -> None:
    repository, registry, provider, invocation, part_id = await _suspend_write(tmp_path)
    assert not (tmp_path / "output.txt").exists()

    prepared = provider.prepare_approval(part_id, approved=True)
    assert prepared.restore_state.system_prompt
    assert "Build" in prepared.restore_state.system_prompt
    await provider.resume_approval(part_id, prepared)

    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "approved content"
    assert repository.get_invocation(invocation.invocation_id)["status"] == "success"
    frames = [
        decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1)),
        decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1)),
    ]
    assert [frame.type.value for frame in frames] == [
        "runtime.resolve_approval",
        "tool.result",
    ]

    duplicate = provider.prepare_approval(part_id, approved=True)
    assert duplicate.duplicate is True
    await provider.resume_approval(part_id, duplicate)
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "approved content"


@pytest.mark.asyncio
async def test_rejected_write_never_dispatches(tmp_path: Path) -> None:
    repository, registry, provider, invocation, part_id = await _suspend_write(tmp_path)
    prepared = provider.prepare_approval(part_id, approved=False)
    await provider.resume_approval(part_id, prepared)
    assert not (tmp_path / "output.txt").exists()
    assert repository.get_invocation(invocation.invocation_id)["status"] == "cancelled"
    assert (
        decode_frame(
            registry.require("runtime-1").connection.pop_outbound(0.1)
        ).type.value
        == "runtime.resolve_approval"
    )
    assert (
        decode_frame(
            registry.require("runtime-1").connection.pop_outbound(0.1)
        ).type.value
        == "tool.error"
    )


@pytest.mark.asyncio
async def test_agent_permission_endpoint_prepares_then_resumes_the_exact_pi_invocation(
    tmp_path: Path,
) -> None:
    repository, _registry, provider, invocation, part_id = await _suspend_write(
        tmp_path
    )
    sessions = AgentSessionRepository(repository.db_path)

    class EventService:
        @staticmethod
        def _attach_recovery_diagnostics(value):
            return value

    failures: list[tuple[str, Exception]] = []
    service = SimpleNamespace(
        repository=sessions,
        event_service=EventService(),
        pi_runtime_provider=provider,
        background_manager=SimpleNamespace(
            record_prompt_failure=lambda session_id, exc: failures.append(
                (session_id, exc)
            ),
        ),
    )
    background = BackgroundTasks()
    response = await ApprovalService(service).decide_permission_async(
        part_id,
        [{"type": "approve"}],
        background,
    )

    # The HTTP-facing decision is durable before the background dispatcher is
    # scheduled, but the mutation has not run yet.
    assert response.status == "running"
    assert repository.get_invocation(invocation.invocation_id)["status"] == "running"
    assert not (tmp_path / "output.txt").exists()

    await background()
    assert not failures
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "approved content"
    assert repository.get_invocation(invocation.invocation_id)["status"] == "success"


@pytest.mark.asyncio
async def test_stale_conflicting_approval_is_rejected_without_dispatch(
    tmp_path: Path,
) -> None:
    repository, _registry, provider, invocation, part_id = await _suspend_write(
        tmp_path
    )
    prepared = provider.prepare_approval(part_id, approved=True)

    with pytest.raises(PiApprovalStale, match="stale or already resolved differently"):
        provider.prepare_approval(part_id, approved=False)

    assert not (tmp_path / "output.txt").exists()
    assert repository.get_invocation(invocation.invocation_id)["status"] == "running"
    await provider.resume_approval(part_id, prepared)
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "approved content"


@pytest.mark.asyncio
async def test_approved_execute_dispatches_once_through_the_managed_boundary(
    tmp_path: Path,
) -> None:
    script = tmp_path / "approved_command.py"
    script.write_text(
        "from pathlib import Path\nPath('command-result.txt').write_text('once', encoding='utf-8')\n",
        encoding="utf-8",
    )
    repository, registry, provider, invocation, part_id = await _suspend_execute(
        tmp_path,
        f'"{sys.executable}" "{script.name}"',
    )
    assert not (tmp_path / "command-result.txt").exists()
    assert not any(
        item["event_type"] == "invocation.dispatched"
        for item in repository.list_journal("session-1")
    )

    prepared = provider.prepare_approval(part_id, approved=True)
    await provider.resume_approval(part_id, prepared)

    assert (tmp_path / "command-result.txt").read_text(encoding="utf-8") == "once"
    assert repository.get_invocation(invocation.invocation_id)["status"] == "success"
    assert (
        sum(
            item["event_type"] == "invocation.dispatched"
            for item in repository.list_journal("session-1")
        )
        == 1
    )
    frames = [
        decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1)),
        decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1)),
    ]
    assert [frame.type.value for frame in frames] == [
        "runtime.resolve_approval",
        "tool.result",
    ]


@pytest.mark.asyncio
async def test_worker_loss_after_command_approval_never_replays_the_command(
    tmp_path: Path,
) -> None:
    repository, registry, provider, invocation, part_id = await _suspend_execute(
        tmp_path,
        "echo must-not-run",
    )
    provider.prepare_approval(part_id, approved=True)
    assert registry.disconnect("runtime-1", "connection-1") is True

    await provider.handle_worker_disconnect("runtime-1")

    stored = repository.get_invocation(invocation.invocation_id)
    assert stored is not None
    assert stored["status"] == "error"
    assert stored["payload"]["result"]["error_code"] == "unknown_mutation_outcome"
    recovery = [
        item
        for item in repository.list_journal("session-1")
        if item["event_type"] == "recovery.classified"
    ]
    assert recovery[-1]["payload"]["classification"] == "needs_manual_review"
    assert recovery[-1]["payload"]["auto_retry"] is False


@pytest.mark.asyncio
async def test_node_restart_restores_original_tool_call_before_result(
    tmp_path: Path,
) -> None:
    repository, registry, provider, invocation, part_id = await _suspend_write(tmp_path)
    assert registry.disconnect("runtime-1", "connection-1") is True
    await provider.handle_worker_disconnect("runtime-1")
    _register(registry, "runtime-2", "process-2", "connection-2")

    prepared = provider.prepare_approval(part_id, approved=True)
    await provider.resume_approval(part_id, prepared)

    frames = [
        decode_frame(registry.require("runtime-2").connection.pop_outbound(0.1))
        for _ in range(4)
    ]
    assert [frame.type.value for frame in frames] == [
        "model.grant",
        "runtime.restore",
        "runtime.resolve_approval",
        "tool.result",
    ]
    restore = frames[1].payload.restore_state
    assert restore is not None
    assert restore.pending_invocation.invocation_id == invocation.invocation_id
    assert restore.messages[-1]["role"] == "assistant"
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "approved content"


@pytest.mark.asyncio
async def test_restart_after_committed_approval_never_replays_unknown_mutation(
    tmp_path: Path,
) -> None:
    repository, registry, provider, invocation, part_id = await _suspend_write(tmp_path)
    provider.prepare_approval(part_id, approved=True)
    restarted = PiRuntimeProvider(registry=registry, repository=repository)
    duplicate = restarted.prepare_approval(part_id, approved=True)
    assert duplicate.duplicate is True

    await restarted.resume_approval(part_id, duplicate)

    assert not (tmp_path / "output.txt").exists()
    stored = repository.get_invocation(invocation.invocation_id)
    assert stored is not None
    assert stored["status"] == "error"
    assert stored["payload"]["result"]["error_code"] == "unknown_mutation_outcome"
