"""Task 16C automated Pi Coding Agent SDK product acceptance (Python side).

Product-shaped compositions over the Python authority with the explicit
``PI_SESSION_HOST=coding-agent`` host selection.  Every composition drives the
public ``PiRuntimeProvider`` seams (``start_turn`` / ``handle_frame`` /
approval coordinator / maintenance commands) against a disposable SQLite
database and the fake Worker transport exposed by ``WorkerRegistry``.  No real
model, network endpoint, credential, or GUI is involved.

These are acceptance compositions, not unit re-assertions: each test composes a
full SDK-host turn flow and verifies the durable facts that the product
contract requires (journal authority, public outbox projection, worker frame
shape, fail-closed behavior).
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.approval_resume import (
    PiApprovalStale,
    PiRestoreStateUnavailable,
)
from agent_runtime.contracts import (
    CanonicalToolInvocation,
    ModelCompletion,
    ModelRequest,
    RuntimeCapabilities,
    RuntimeIdentity,
)
from agent_runtime.pi_provider import (
    PiRuntimeProvider,
    PiRuntimeSelectionError,
)
from agent_runtime.protocol import (
    FrameType,
    ModelGrantFrame,
    TurnCompletedFrame,
    TurnFailedFrame,
    TurnStartedFrame,
    decode_frame,
)
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.repository import AgentSessionRepository

NOW = datetime(2026, 8, 12, 0, 0, tzinfo=UTC)
SDK_VERSION = "0.83.0"
ACCEPTANCE_GRANT_SECRET = "acceptance-grant-secret"


@pytest.fixture(autouse=True)
def _coding_agent_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every acceptance composition runs the SDK host explicitly."""

    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")


class _FakeCloudProviderRepository:
    """Model-center stand-in: stable non-secret-test credentials only."""

    def get(self, provider_id: str) -> dict[str, object]:
        return {
            "api_key": ACCEPTANCE_GRANT_SECRET,
            "base_url": "http://127.0.0.1:9/v1",
            "interface_format": "openai",
        }


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grant assembly reads a fake model-center record (no real credential)."""

    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )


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


class _SdkHostHarness:
    """Disposable product harness: one SQLite authority plus a fake Worker."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        session_ids: tuple[str, ...] = ("session-1",),
        allowed_tools: tuple[str, ...] = ("workspace.read_file",),
        adapter_facts: bool = True,
        resource_declarations: list[dict[str, object]] | None = None,
        trusted_platform_root: Path | None = None,
        pin_session_runtimes: bool = False,
        provider: str = "openai",
    ) -> None:
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        (self.workspace / "AGENTS.md").write_text(
            "# trusted context\n", encoding="utf-8"
        )
        db_path = str(tmp_path / "pi-sdk-acceptance.db")
        sessions = AgentSessionRepository(db_path)
        # One supervised worker process per session: the durable runtime
        # binding keys process_binding_id to exactly one session.
        self.session_runtimes: dict[str, str] = {}
        for index, session_id in enumerate(session_ids, start=1):
            instance = f"runtime-{index}"
            self.session_runtimes[session_id] = instance
            metadata: dict[str, object] = {
                "runtime_provider": "pi",
                "task_mode": "build",
                "workspace": {"id": "workspace-1", "path": str(self.workspace)},
                "tool_projection": {
                    "application": "controlled",
                    "allowed_tools": list(allowed_tools),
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
            if pin_session_runtimes:
                # Deterministic routing only for compositions that must prove
                # per-session worker isolation; production relies on the
                # registry's worker selection.
                metadata["pi_runtime_instance_id"] = instance
            sessions.create_session(
                {
                    "id": session_id,
                    "agent_id": "build",
                    "status": "idle",
                    "title": f"SDK acceptance {session_id}",
                    "provider": provider,
                    "model": "persisted-model",
                    "project_path": str(self.workspace),
                    "metadata": dict(metadata),
                }
            )
        self.db_path = db_path
        self.session_repository = sessions
        self.repository = AgentRuntimeRepository(db_path)
        self.registry = WorkerRegistry(repository=self.repository)
        self.provider = PiRuntimeProvider(
            registry=self.registry,
            repository=self.repository,
            trusted_platform_root=trusted_platform_root,
        )
        for index in range(1, len(session_ids) + 1):
            self.register_worker(
                f"runtime-{index}", f"process-{index}", f"connection-{index}"
            )

    def register_worker(self, instance: str, process: str, connection: str) -> None:
        grant = self.registry.bootstrap(
            identity=RuntimeIdentity(
                runtime_name="pi",
                runtime_version=SDK_VERSION,
                instance_id=instance,
                process_binding_id=process,
            ),
            capabilities=RuntimeCapabilities(),
        )
        self.registry.register(
            identity=grant.identity,
            capabilities=grant.capabilities,
            token=grant.token.reveal(),
            connection_id=connection,
        )

    async def start(self, prompt: str, *, session_id: str = "session-1"):
        handle = await self.provider.start_turn(session_id, prompt)
        runtime = self.session_runtimes[session_id]
        # The grant must precede the turn frame on the ordered transport and
        # is never journaled; keeping it here lets tests assert its hygiene.
        grant_frame = self.pop_worker_frame(runtime=runtime)
        assert grant_frame.type is FrameType.MODEL_GRANT
        self.last_grant: ModelGrantFrame = grant_frame
        start_frame = self.pop_worker_frame(runtime=runtime)
        assert start_frame.type is FrameType.RUNTIME_START_TURN
        return handle

    async def start_expect_grant_failure(
        self, prompt: str, *, session_id: str = "session-1"
    ):
        with pytest.raises(PiRuntimeSelectionError):
            await self.provider.start_turn(session_id, prompt)
        assert self.drain_worker_frames(runtime=self.session_runtimes[session_id]) == []

    def pop_worker_frame(self, *, runtime: str = "runtime-1"):
        return decode_frame(self.registry.require(runtime).connection.pop_outbound(0.1))

    def pop_worker_frames(self, count: int, *, runtime: str = "runtime-1") -> list:
        return [self.pop_worker_frame(runtime=runtime) for _ in range(count)]

    def drain_worker_frames(self, *, runtime: str = "runtime-1") -> list:
        frames = []
        while True:
            try:
                frames.append(self.pop_worker_frame(runtime=runtime))
            except TimeoutError:
                return frames

    async def lifecycle(
        self,
        frame_type: type,
        handle,
        *,
        session_id: str = "session-1",
        runtime: str = "runtime-1",
        sequence: int = 0,
        detail: str | None = None,
        final_message_id: str | None = None,
    ) -> None:
        payload: dict[str, object] = {"turn_id": handle.turn_id}
        if detail is not None:
            payload["detail"] = detail
        if final_message_id is not None:
            payload["final_message_id"] = final_message_id
        await self.provider.handle_frame(
            frame_type(
                frame_id=f"{frame_type.__name__}-{sequence}-{session_id}",
                correlation_id=handle.turn_id,
                session_id=session_id,
                operation_id=handle.operation_id,
                sequence=sequence,
                sent_at=NOW,
                payload=payload,
            ),
            runtime_instance_id=runtime,
        )

    async def complete_turn(self, handle, *, session_id: str = "session-1") -> None:
        await self.lifecycle(
            TurnStartedFrame, handle, session_id=session_id, sequence=0
        )
        await self.lifecycle(
            TurnCompletedFrame,
            handle,
            session_id=session_id,
            sequence=1,
            final_message_id=f"{session_id}-final-message",
        )

    async def invoke_tool(
        self,
        handle,
        invocation: CanonicalToolInvocation,
        *,
        sequence: int = 2,
        session_id: str = "session-1",
        runtime: str = "runtime-1",
    ) -> None:
        await self.provider.handle_frame(
            _tool_invoke_frame(invocation, sequence=sequence, session_id=session_id),
            runtime_instance_id=runtime,
        )

    def persist_tool_call(
        self,
        handle,
        invocation: CanonicalToolInvocation,
        *,
        session_id: str = "session-1",
    ) -> None:
        request = ModelRequest(
            request_id=f"request-{invocation.invocation_id}",
            operation_id=handle.operation_id,
            session_id=session_id,
            turn_id=handle.turn_id,
            model_ref="persisted-model",
            messages=({"role": "user", "content": "sdk acceptance"},),
            tools=({"name": invocation.canonical_tool_name},),
            idempotency_key=f"model-{invocation.invocation_id}",
            sequence=1,
            requested_at=NOW,
        )
        self.repository.append_model_request(
            session_id=session_id,
            frame_id=f"model-request-{invocation.invocation_id}",
            operation_id=handle.operation_id,
            request=request.model_dump(mode="json"),
        )
        completion = ModelCompletion(
            request_id=request.request_id,
            operation_id=handle.operation_id,
            session_id=session_id,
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
        self.repository.append_model_event(
            session_id=session_id,
            frame_id=f"model-completion-{invocation.invocation_id}",
            operation_id=handle.operation_id,
            request_id=request.request_id,
            event_type="model.completion",
            payload={"completion": completion.model_dump(mode="json")},
            status="completed",
        )

    def invocation(
        self,
        handle,
        name: str,
        arguments: dict[str, object],
        *,
        invocation_id: str,
        session_id: str = "session-1",
    ) -> CanonicalToolInvocation:
        return CanonicalToolInvocation(
            invocation_id=invocation_id,
            tool_call_id=f"call-{invocation_id}",
            operation_id=handle.operation_id,
            session_id=session_id,
            turn_id=handle.turn_id,
            canonical_tool_name=name,
            arguments=arguments,
            idempotency_key=invocation_id,
            sequence=2,
            requested_at=NOW,
        )

    def journal(self, session_id: str = "session-1") -> list[dict]:
        return self.repository.list_journal(session_id)

    def public_event_types(self, session_id: str = "session-1") -> list[str]:
        return [
            str(row["event_type"])
            for row in self.repository.list_public_outbox(
                session_id, after_sequence=-1, limit=512
            )
        ]


def _tool_invoke_frame(
    invocation: CanonicalToolInvocation,
    *,
    sequence: int,
    session_id: str,
):
    from agent_runtime.protocol import ToolInvokeFrame

    return ToolInvokeFrame(
        frame_id=f"tool-invoke-{invocation.invocation_id}",
        correlation_id=invocation.invocation_id,
        session_id=session_id,
        operation_id=invocation.operation_id,
        sequence=sequence,
        sent_at=NOW,
        payload={"invocation": invocation},
    )


def _harness(tmp_path: Path, **kwargs) -> _SdkHostHarness:
    return _SdkHostHarness(tmp_path, **kwargs)


async def test_model_grant_precedes_start_and_stays_out_of_journal(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    handle = await harness.start("grant hygiene probe")

    grant = harness.last_grant.payload.grant
    assert grant.provider_id == "openai"
    assert grant.model_id == "persisted-model"
    assert grant.api == "openai-completions"
    assert grant.base_url == "http://127.0.0.1:9/v1"
    assert grant.api_key == ACCEPTANCE_GRANT_SECRET

    # The secret-free adapter facts marker stays the journaled identity.
    marker = harness.session_repository.get_session("session-1")["metadata"][
        "pi_adapter_facts"
    ]
    assert "api_key" not in str(marker)
    for row in harness.repository.list_journal("session-1"):
        assert ACCEPTANCE_GRANT_SECRET not in str(row)
    assert handle.session_host == "coding-agent"


async def test_model_grant_fails_closed_without_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _EmptyRepository:
        def get(self, provider_id: str) -> dict[str, object]:
            return {}

    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _EmptyRepository(),
    )
    harness = _harness(tmp_path)
    await harness.start_expect_grant_failure("no credentials configured")
    # Journal-first: the start command row may exist, but no grant and no
    # credential may ever be journaled, and the transport stays silent.
    for row in harness.repository.list_journal("session-1"):
        assert "model.grant" not in str(row.get("operation_type", ""))
        assert "api_key" not in str(row)


async def test_model_grant_local_provider_uses_inference_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.config import settings

    monkeypatch.setattr(settings, "inference_execution_mode", "service")
    monkeypatch.setattr(settings, "inference_service_url", "http://127.0.0.1:8020")
    monkeypatch.setattr(
        settings, "inference_internal_api_key", "local-inference-test-key"
    )
    harness = _harness(tmp_path, provider="local")
    await harness.start("local model turn")
    grant = harness.last_grant.payload.grant
    assert grant.provider_id == "local"
    assert grant.base_url == "http://127.0.0.1:8020/v1"
    assert grant.api_key == "local-inference-test-key"
    assert grant.api == "openai-completions"


async def _suspend_write(harness: _SdkHostHarness, *, session_id: str = "session-1"):
    handle = await harness.start("write the file", session_id=session_id)
    invocation = harness.invocation(
        handle,
        "workspace.write_file",
        {"file_path": "/workspace/approved.txt", "content": "sdk acceptance content"},
        invocation_id=f"inv-write-{session_id}",
        session_id=session_id,
    )
    harness.persist_tool_call(handle, invocation, session_id=session_id)
    await harness.invoke_tool(handle, invocation, session_id=session_id)
    parts = harness.session_repository.list_parts(session_id)
    assert len(parts) == 1 and parts[0]["status"] == "pending"
    return handle, invocation, str(parts[0]["id"])


# ── Host selection ──────────────────────────────────────────────────


async def test_sdk_host_selection_is_explicit_and_persisted(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    assert harness.provider.bootstrap_session_host() == "coding-agent"

    handle = await harness.start("read the workspace")

    assert handle.session_host == "coding-agent"
    journal = harness.journal()
    assert journal[0]["event_type"] == "runtime.command.accepted"
    assert journal[0]["operation_id"] == handle.operation_id
    tools = journal[0]["payload"]["payload"]["turn"]["tools"]
    marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in tools
        if "__pi_runtime_adapter_facts__" in tool
    )
    assert marker["host"] == "coding-agent"
    assert marker["model"]["provider"] == "python-provider"
    assert marker["workspace"] == {"workspaceId": "workspace-1"}
    marker_repr = repr(marker).lower()
    assert "api_key" not in marker_repr
    assert "secret" not in marker_repr


async def test_sdk_host_fails_closed_without_complete_adapter_facts(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, adapter_facts=False)

    with pytest.raises(PiRuntimeSelectionError, match="adapter facts"):
        await harness.provider.start_turn("session-1", "read the workspace")
    assert harness.journal() == []


async def test_invalid_host_selection_fails_closed_before_dispatch(
    tmp_path: Path,
) -> None:
    original = os.environ["PI_SESSION_HOST"]
    os.environ["PI_SESSION_HOST"] = "deepagents"
    try:
        harness = _harness(tmp_path)
        with pytest.raises(PiRuntimeSelectionError, match="host selection"):
            await harness.provider.start_turn("session-1", "read the workspace")
        assert harness.journal() == []
        assert harness.drain_worker_frames() == []
    finally:
        os.environ["PI_SESSION_HOST"] = original


# ── Turn compositions ───────────────────────────────────────────────


async def test_no_tool_turn_completes_with_zero_tools(tmp_path: Path) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    handle = await harness.start("summarize without tools")
    assert handle.tools == ()

    await harness.lifecycle(TurnStartedFrame, handle, sequence=0)
    await harness.lifecycle(
        TurnCompletedFrame, handle, sequence=1, final_message_id="final-message-1"
    )

    assert [event["event_type"] for event in harness.journal()] == [
        "runtime.command.accepted",
        "turn.started",
        "turn.completed",
    ]
    assert [event["sequence"] for event in harness.journal()] == [0, 1, 2]
    assert harness.session_repository.get_session("session-1")["status"] == "completed"
    public_types = harness.public_event_types()
    assert public_types[0] == "conversation.user.recorded.v1"
    assert public_types[-1] == "conversation.turn.completed.v1"
    assert all(
        event_type not in {"tool.started", "tool.completed", "permission_asked"}
        for event_type in public_types
    )


async def test_read_turn_returns_content_through_gateway(tmp_path: Path) -> None:
    harness = _harness(tmp_path, allowed_tools=("workspace.read_file",))
    (harness.workspace / "notes.md").write_text(
        "sdk acceptance read\n", encoding="utf-8"
    )
    handle = await harness.start("read notes.md")
    await harness.lifecycle(TurnStartedFrame, handle, sequence=0)

    invocation = harness.invocation(
        handle,
        "workspace.read_file",
        {"file_path": "/workspace/notes.md", "offset": 0, "limit": 64},
        invocation_id="inv-read-1",
    )
    await harness.invoke_tool(handle, invocation, sequence=2)

    result_frame = harness.pop_worker_frame()
    assert result_frame.type.value == "tool.result"
    assert result_frame.payload.result.status == "success"
    assert "sdk acceptance read" in str(result_frame.payload.result.output)
    assert harness.repository.get_invocation("inv-read-1")["status"] == "success"

    await harness.lifecycle(
        TurnCompletedFrame, handle, sequence=3, final_message_id="final-message-3"
    )
    public_types = harness.public_event_types()
    assert "tool.started" in public_types
    assert "tool.completed" in public_types
    assert "conversation.turn.completed.v1" in public_types


async def test_large_read_returns_result_reference_not_inline(tmp_path: Path) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.read_file", "workspace.read_result")
    )
    (harness.workspace / "large.txt").write_text(
        "needle-" + "x" * 70_000, encoding="utf-8"
    )
    handle = await harness.start("read large.txt")
    invocation = harness.invocation(
        handle,
        "workspace.read_file",
        {"file_path": "/workspace/large.txt", "offset": 0, "limit": 10},
        invocation_id="inv-large-read",
    )
    await harness.invoke_tool(handle, invocation, sequence=2)

    result_frame = harness.pop_worker_frame()
    result = result_frame.payload.result
    assert result.status == "success"
    assert result.result_ref is not None
    assert result.result_ref.ref_id
    assert result.output is None
    assert len((result.inline_text or "").encode("utf-8")) < 1024
    frame_repr = repr(result_frame)
    assert str(harness.workspace.resolve()) not in frame_repr
    assert "needle-xxxxxxxx" not in frame_repr


# ── Approval-gated mutations ────────────────────────────────────────


async def test_write_suspends_for_approval_and_resumes_exactly_once(
    tmp_path: Path,
) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.write_file", "workspace.edit_file")
    )
    handle, invocation, part_id = await _suspend_write(harness)

    # part_id is the persisted, session-bound permission identity.
    assert part_id.startswith("agp_")
    assert harness.session_repository.get_part(part_id)["session_id"] == "session-1"
    assert not (harness.workspace / "approved.txt").exists()
    assert (
        harness.session_repository.get_session("session-1")["status"]
        == "waiting_approval"
    )

    prepared = harness.provider.prepare_approval(part_id, approved=True)
    assert prepared.restore_state.system_prompt
    await harness.provider.resume_approval(part_id, prepared)

    assert (harness.workspace / "approved.txt").read_text(encoding="utf-8") == (
        "sdk acceptance content"
    )
    assert (
        harness.repository.get_invocation(invocation.invocation_id)["status"]
        == "success"
    )
    frames = harness.pop_worker_frames(2)
    assert [frame.type.value for frame in frames] == [
        "runtime.resolve_approval",
        "tool.result",
    ]

    duplicate = harness.provider.prepare_approval(part_id, approved=True)
    assert duplicate.duplicate is True
    await harness.provider.resume_approval(part_id, duplicate)
    assert (harness.workspace / "approved.txt").read_text(encoding="utf-8") == (
        "sdk acceptance content"
    )

    public_types = harness.public_event_types()
    assert "permission_asked" in public_types
    assert "permission_decided" in public_types


async def test_rejected_write_never_dispatches(tmp_path: Path) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.write_file", "workspace.edit_file")
    )
    _handle, invocation, part_id = await _suspend_write(harness)

    prepared = harness.provider.prepare_approval(part_id, approved=False)
    await harness.provider.resume_approval(part_id, prepared)

    assert not (harness.workspace / "approved.txt").exists()
    assert (
        harness.repository.get_invocation(invocation.invocation_id)["status"]
        == "cancelled"
    )
    frames = harness.pop_worker_frames(2)
    assert [frame.type.value for frame in frames] == [
        "runtime.resolve_approval",
        "tool.error",
    ]


async def test_command_requires_approval_and_runs_once_through_boundary(
    tmp_path: Path,
) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.execute", "workspace.run_tests")
    )
    script = harness.workspace / "command-script.py"
    script.write_text(
        "from pathlib import Path\n"
        "Path('command-output.txt').write_text('once', encoding='utf-8')\n",
        encoding="utf-8",
    )
    handle = await harness.start("run the approved command")
    invocation = harness.invocation(
        handle,
        "workspace.execute",
        {"command": f'"{sys.executable}" "{script.name}"', "timeout": 60},
        invocation_id="inv-execute-1",
    )
    harness.persist_tool_call(handle, invocation)
    await harness.invoke_tool(handle, invocation, sequence=2)

    parts = harness.session_repository.list_parts("session-1")
    assert len(parts) == 1 and parts[0]["status"] == "pending"
    assert not (harness.workspace / "command-output.txt").exists()
    assert not any(
        event["event_type"] == "invocation.dispatched" for event in harness.journal()
    )

    part_id = str(parts[0]["id"])
    prepared = harness.provider.prepare_approval(part_id, approved=True)
    await harness.provider.resume_approval(part_id, prepared)

    assert (harness.workspace / "command-output.txt").read_text(
        encoding="utf-8"
    ) == "once"
    assert harness.repository.get_invocation("inv-execute-1")["status"] == "success"
    assert (
        sum(
            event["event_type"] == "invocation.dispatched"
            for event in harness.journal()
        )
        == 1
    )


async def test_stale_conflicting_approval_fails_closed(tmp_path: Path) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.write_file", "workspace.edit_file")
    )
    _handle, _invocation, part_id = await _suspend_write(harness)
    harness.provider.prepare_approval(part_id, approved=True)

    with pytest.raises(PiApprovalStale, match="stale or already resolved differently"):
        harness.provider.prepare_approval(part_id, approved=False)
    assert not (harness.workspace / "approved.txt").exists()


# ── Resource provenance ─────────────────────────────────────────────


async def test_resource_provenance_covers_context_template_and_skill(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    workspace = harness.workspace
    templates = workspace / "templates"
    templates.mkdir()
    (templates / "review.md").write_text("# template review\n", encoding="utf-8")
    skills = workspace / "skills" / "declarative-skill"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("# declarative skill\n", encoding="utf-8")
    current_metadata = harness.session_repository.get_session("session-1")["metadata"]
    harness.session_repository.update_session(
        "session-1",
        metadata={
            **current_metadata,
            "pi_adapter_facts": {
                **current_metadata["pi_adapter_facts"],
                "resources": {
                    "schemaVersion": "platform.resource-manifest.v1",
                    "resources": [
                        {
                            "kind": "context",
                            "canonicalReference": "AGENTS.md",
                            "precedence": 0,
                            "trustOrigin": "workspace",
                        },
                        {
                            "kind": "template",
                            "canonicalReference": "templates/review.md",
                            "precedence": 1,
                            "trustOrigin": "workspace",
                        },
                        {
                            "kind": "skill",
                            "canonicalReference": "skills/declarative-skill/SKILL.md",
                            "precedence": 2,
                            "trustOrigin": "workspace",
                        },
                    ],
                },
            },
        },
    )

    await harness.provider.start_turn("session-1", "inspect resources")

    journal = harness.journal()
    tools = journal[0]["payload"]["payload"]["turn"]["tools"]
    marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in tools
        if "__pi_runtime_adapter_facts__" in tool
    )
    resources = marker["resources"]
    assert set(resources) == {
        "schemaVersion",
        "resourceCount",
        "kindCounts",
        "totalByteSize",
        "manifestDigest",
    }
    assert resources["schemaVersion"] == "platform.resource-manifest.v1"
    assert resources["resourceCount"] == 3
    assert resources["kindCounts"] == {
        "context": 1,
        "append_prompt": 0,
        "template": 1,
        "skill": 1,
    }
    assert resources["totalByteSize"] == sum(
        (workspace / reference).stat().st_size
        for reference in (
            "AGENTS.md",
            "templates/review.md",
            "skills/declarative-skill/SKILL.md",
        )
    )
    assert len(resources["manifestDigest"]) == 64
    assert "resources" not in resources
    assert "workspaceRoot" not in resources
    assert "platformRoot" not in resources
    assert str(workspace.resolve()) not in repr(journal)


async def test_executable_package_and_provider_kinds_are_rejected(
    tmp_path: Path,
) -> None:
    harness = _harness(
        tmp_path,
        allowed_tools=(),
        resource_declarations=[
            {
                "kind": "executable_extension",
                "canonicalReference": "evil.py",
                "precedence": 0,
                "trustOrigin": "workspace",
            }
        ],
    )

    with pytest.raises((PiRuntimeSelectionError, ValueError)):
        await harness.provider.start_turn("session-1", "load extension")
    assert harness.journal() == []
    assert harness.drain_worker_frames() == []


# ── Maintenance: compaction, tree, steering, cancel ────────────────


async def test_compaction_is_durable_and_dispatched_to_worker(tmp_path: Path) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    handle = await harness.start("inspect then compact")
    await harness.complete_turn(handle)

    accepted = await harness.provider.compact_session(
        "session-1", idempotency_key="compact-idem-1"
    )
    assert accepted["status"] == "accepted"

    frame = harness.pop_worker_frame()
    assert frame.type.value == "runtime.compact"
    assert frame.payload.compact.idempotency_key == "compact-idem-1"
    assert "session.compaction" in harness.public_event_types()

    duplicate = await harness.provider.compact_session(
        "session-1", idempotency_key="compact-idem-1"
    )
    assert duplicate["operation_id"] == accepted["operation_id"]
    assert duplicate["duplicate"] is True


async def test_tree_branch_navigates_and_restores(tmp_path: Path) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    handle = await harness.start("first turn")
    await harness.complete_turn(handle)

    accepted = await harness.provider.branch_session(
        "session-1", "root", summarize=True, idempotency_key="branch-idem-1"
    )
    assert accepted["status"] == "accepted"
    assert accepted["target_id"] == "root"

    frame = harness.pop_worker_frame()
    assert frame.type.value == "runtime.navigate_tree"
    assert frame.payload.navigate.target_id == "root"
    assert frame.payload.navigate.summarize is True
    assert "session.branch" in harness.public_event_types()


async def test_steering_and_followup_are_durable_and_replayed_after_reconnect(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    handle = await harness.start("long inspection")
    await harness.lifecycle(TurnStartedFrame, handle, sequence=0)

    steering = await harness.provider.enqueue_steering(
        "session-1", "Focus on acceptance.", idempotency_key="steer-acc-1"
    )
    followup = await harness.provider.enqueue_followup(
        "session-1", "Then summarize.", idempotency_key="followup-acc-1"
    )
    assert steering["state"] == "accepted"
    assert followup["state"] == "accepted"

    frames = harness.pop_worker_frames(2)
    assert [frame.type.value for frame in frames] == [
        "runtime.enqueue_steering",
        "runtime.enqueue_followup",
    ]

    # Worker transport drops and the same durable instance identity
    # reconnects on a fresh connection: the SQLite queue is the replay
    # authority, and each pending entry is delivered exactly once.
    assert harness.registry.disconnect("runtime-1", "connection-1") is True
    await harness.provider.handle_worker_disconnect("runtime-1")
    harness.register_worker("runtime-1", "process-1", "connection-2")
    replayed = await harness.provider.replay_pending_interventions("runtime-1")
    assert replayed == 2

    replay_frames = harness.pop_worker_frames(2, runtime="runtime-1")
    assert [frame.type.value for frame in replay_frames] == [
        "runtime.enqueue_steering",
        "runtime.enqueue_followup",
    ]
    for frame, row in zip(replay_frames, (steering, followup), strict=False):
        payload = (
            frame.payload.steering
            if frame.type.value.endswith("steering")
            else frame.payload.followup
        )
        assert payload.command_id == row["command_id"]
        assert payload.text in {"Focus on acceptance.", "Then summarize."}


async def test_cancellation_is_terminal_and_late_frames_do_not_resurrect(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    handle = await harness.start("cancel me")
    await harness.lifecycle(TurnStartedFrame, handle, sequence=0)

    await harness.provider.cancel_turn("session-1")
    cancel_frame = harness.pop_worker_frame()
    assert cancel_frame.type.value == "runtime.cancel"
    assert (
        harness.session_repository.get_session("session-1")["status"] == "interrupted"
    )

    # A well-formed turn.completed already in flight must not resurrect the session.
    await harness.lifecycle(
        TurnCompletedFrame, handle, sequence=1, final_message_id="late-final-message"
    )
    assert (
        harness.session_repository.get_session("session-1")["status"] == "interrupted"
    )


# ── Failure, recovery, isolation ────────────────────────────────────


async def test_turn_failure_is_terminal_without_auto_retry_loop(tmp_path: Path) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    handle = await harness.start("this turn will fail")
    await harness.lifecycle(TurnStartedFrame, handle, sequence=0)

    await harness.lifecycle(
        TurnFailedFrame, handle, sequence=1, detail="model unavailable"
    )

    assert harness.session_repository.get_session("session-1")["status"] == "failed"
    assert (
        sum(event["event_type"] == "turn.started" for event in harness.journal()) == 1
    )
    assert "turn.failed" in harness.public_event_types()
    # No auto-retry loop re-dispatched the turn to the worker.
    assert all(
        frame.type.value != "runtime.start_turn"
        for frame in harness.drain_worker_frames()
    )


async def test_worker_disconnect_with_pending_mutation_routes_to_manual_review(
    tmp_path: Path,
) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.write_file", "workspace.edit_file")
    )
    _handle, invocation, part_id = await _suspend_write(harness)
    harness.provider.prepare_approval(part_id, approved=True)

    assert harness.registry.disconnect("runtime-1", "connection-1") is True
    await harness.provider.handle_worker_disconnect("runtime-1")

    stored = harness.repository.get_invocation(invocation.invocation_id)
    assert stored["status"] == "error"
    assert stored["payload"]["result"]["error_code"] == "unknown_mutation_outcome"
    recovery = [
        event
        for event in harness.journal()
        if event["event_type"] == "recovery.classified"
    ]
    assert recovery[-1]["payload"]["classification"] == "needs_manual_review"
    assert recovery[-1]["payload"]["auto_retry"] is False
    assert not (harness.workspace / "approved.txt").exists()


async def test_worker_reconnect_restores_pending_approval_exactly(
    tmp_path: Path,
) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.write_file", "workspace.edit_file")
    )
    _handle, invocation, part_id = await _suspend_write(harness)
    assert harness.registry.disconnect("runtime-1", "connection-1") is True
    await harness.provider.handle_worker_disconnect("runtime-1")
    harness.register_worker("runtime-2", "process-2", "connection-2")

    prepared = harness.provider.prepare_approval(part_id, approved=True)
    await harness.provider.resume_approval(part_id, prepared)

    frames = harness.pop_worker_frames(4, runtime="runtime-2")
    assert [frame.type.value for frame in frames] == [
        "model.grant",
        "runtime.restore",
        "runtime.resolve_approval",
        "tool.result",
    ]
    # The reconnect re-issues the in-memory grant before any restore frame.
    assert frames[0].payload.grant.api_key == ACCEPTANCE_GRANT_SECRET
    journal_rows = harness.repository.list_journal("session-1")
    assert all("acceptance-grant-secret" not in str(row) for row in journal_rows)
    restore_state = frames[1].payload.restore_state
    assert restore_state.pending_invocation.invocation_id == invocation.invocation_id
    assert restore_state.messages[-1]["role"] == "assistant"
    assert (harness.workspace / "approved.txt").read_text(encoding="utf-8") == (
        "sdk acceptance content"
    )


async def test_restart_after_committed_approval_never_replays_mutation(
    tmp_path: Path,
) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.write_file", "workspace.edit_file")
    )
    _handle, invocation, part_id = await _suspend_write(harness)
    harness.provider.prepare_approval(part_id, approved=True)

    restarted = PiRuntimeProvider(
        registry=harness.registry, repository=harness.repository
    )
    duplicate = restarted.prepare_approval(part_id, approved=True)
    assert duplicate.duplicate is True
    await restarted.resume_approval(part_id, duplicate)

    assert not (harness.workspace / "approved.txt").exists()
    stored = harness.repository.get_invocation(invocation.invocation_id)
    assert stored["status"] == "error"
    assert stored["payload"]["result"]["error_code"] == "unknown_mutation_outcome"


async def test_missing_restore_image_fails_closed(tmp_path: Path) -> None:
    harness = _harness(
        tmp_path, allowed_tools=("workspace.write_file", "workspace.edit_file")
    )
    # Suspend without persisting the model tool-call image: restore must fail
    # closed instead of dispatching an unverifiable mutation.
    handle = await harness.start("write without image")
    invocation = harness.invocation(
        handle,
        "workspace.write_file",
        {"file_path": "/workspace/no-image.txt", "content": "never"},
        invocation_id="inv-no-image",
    )
    await harness.invoke_tool(handle, invocation, sequence=2)
    parts = harness.session_repository.list_parts("session-1")
    part_id = str(parts[0]["id"])

    with pytest.raises(PiRestoreStateUnavailable):
        harness.provider.prepare_approval(part_id, approved=True)
    assert not (harness.workspace / "no-image.txt").exists()


async def test_multi_session_turns_and_journals_are_isolated(tmp_path: Path) -> None:
    harness = _harness(
        tmp_path,
        session_ids=("session-1", "session-2"),
        allowed_tools=("workspace.read_file",),
        pin_session_runtimes=True,
    )
    (harness.workspace / "shared.md").write_text("shared\n", encoding="utf-8")

    first = await harness.start("session one turn", session_id="session-1")
    second = await harness.start("session two turn", session_id="session-2")

    invocation = harness.invocation(
        first,
        "workspace.read_file",
        {"file_path": "/workspace/shared.md", "offset": 0, "limit": 16},
        invocation_id="inv-session-1",
        session_id="session-1",
    )
    await harness.invoke_tool(first, invocation, session_id="session-1", sequence=2)
    result = harness.pop_worker_frame()
    assert result.payload.result.status == "success"

    await harness.complete_turn(first, session_id="session-1")
    await harness.lifecycle(
        TurnFailedFrame,
        second,
        session_id="session-2",
        runtime="runtime-2",
        sequence=0,
        detail="boom",
    )

    first_types = [event["event_type"] for event in harness.journal("session-1")]
    second_types = [event["event_type"] for event in harness.journal("session-2")]
    assert "runtime.command.accepted" in first_types
    assert "turn.completed" in first_types
    assert "turn.failed" in second_types
    assert "turn.completed" not in second_types
    assert harness.session_repository.get_session("session-1")["status"] == "completed"
    assert harness.session_repository.get_session("session-2")["status"] == "failed"

    assert "turn.failed" not in harness.public_event_types("session-1")
    assert "turn.completed" not in harness.public_event_types("session-2")


# ── Authority boundaries ────────────────────────────────────────────


async def test_sqlite_is_the_only_session_authority_no_jsonl(tmp_path: Path) -> None:
    harness = _harness(tmp_path, allowed_tools=("workspace.write_file",))
    _handle, _invocation, part_id = await _suspend_write(harness)
    prepared = harness.provider.prepare_approval(part_id, approved=True)
    await harness.provider.resume_approval(part_id, prepared)

    jsonl_files = list(tmp_path.rglob("*.jsonl"))
    assert jsonl_files == [], f"Pi must not create JSONL authority files: {jsonl_files}"
    assert Path(harness.db_path).is_file()
    assert harness.journal()


async def test_no_model_credentials_reach_worker_frames_or_journal(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, allowed_tools=())
    handle = await harness.start("credential probe")
    await harness.complete_turn(handle)

    journal_text = repr(harness.journal()).lower()
    for secret_marker in ("api_key", "apikey", "bearer ", "sk-", "authorization"):
        assert secret_marker not in journal_text
    assert "python-provider" in repr(harness.journal())  # provider id, not a credential

    for frame in harness.drain_worker_frames():
        frame_text = repr(frame).lower()
        for secret_marker in ("api_key", "apikey", "sk-", "bearer ", "authorization"):
            assert secret_marker not in frame_text
