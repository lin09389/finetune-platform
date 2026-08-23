from __future__ import annotations

import json
from pathlib import Path

import pytest


class _FakeCloudProviderRepository:
    """Grant assembly source: stable non-secret test credentials only."""

    def get(self, provider_id: str) -> dict[str, object]:
        return {
            "api_key": "facts-test-grant-secret",
            "base_url": "http://127.0.0.1:9/v1",
            "interface_format": "openai",
        }


@pytest.fixture(autouse=True)
def _native_model_grant_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_runtime.pi_provider._cloud_provider_repository",
        lambda: _FakeCloudProviderRepository(),
    )
from agent_runtime.contracts import RuntimeCapabilities, RuntimeIdentity
from agent_runtime.pi_provider import PiRuntimeProvider, PiRuntimeSelectionError
from agent_runtime.protocol import decode_frame
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import WorkerRegistry
from agent_session.models import AgentPromptRequest, AgentSessionCreate
from agent_session.repository import AgentSessionRepository
from agent_session.service import AgentSessionService

from api import workspace as workspace_api
from api.workspace import DEFAULT_WORKSPACE_ID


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


def _provider(
    service: AgentSessionService,
) -> tuple[AgentRuntimeRepository, WorkerRegistry, PiRuntimeProvider]:
    runtime_repository = AgentRuntimeRepository(service.repository.db_path)
    registry = WorkerRegistry(repository=runtime_repository)
    _register(registry)
    return (
        runtime_repository,
        registry,
        PiRuntimeProvider(
            registry=registry,
            repository=runtime_repository,
            session_repository=service.repository,
        ),
    )


def _service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    configured: bool = True,
    models: list[str] | None = None,
    capabilities: dict[str, object] | None = None,
) -> AgentSessionService:
    (tmp_path / "AGENTS.md").write_text("trusted workspace context\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_api.settings, "agent_default_project_path", str(tmp_path)
    )

    def saved_model(_provider: str) -> dict[str, object]:
        if not configured:
            return {}
        result: dict[str, object] = {
            "api_key": "provider-secret",
            "default_model": "gpt-test",
            "models": models or ["gpt-test"],
        }
        if capabilities is not None:
            result["model_capabilities"] = capabilities
        return result

    monkeypatch.setattr(
        "agent_session.services.session_lifecycle.cloud_provider_repository.get",
        saved_model,
    )
    return AgentSessionService(AgentSessionRepository(str(tmp_path / "agent.db")))


def _create(
    service: AgentSessionService,
    *,
    task_mode: str = "build",
    workspace_id: str | None = DEFAULT_WORKSPACE_ID,
    project_path: str | None = None,
    model: str = "gpt-test",
) -> object:
    return service.create_session(
        AgentSessionCreate(
            title="production Pi session",
            workspace_id=workspace_id,
            project_path=project_path,
            task_mode=task_mode,  # type: ignore[arg-type]
            provider="openai",
            model=model,
            metadata={"runtime_provider": "pi"},
        ),
        user_id="user-1",
    )


@pytest.mark.asyncio
async def test_create_session_compiles_facts_and_provider_accepts_coding_agent_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    service = _service(tmp_path, monkeypatch)
    session = _create(service)
    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    facts = persisted["metadata"]["pi_adapter_facts"]
    assert facts["model"]["provider"] == persisted["provider"] == "openai"
    assert facts["model"]["modelId"] == persisted["model"] == "gpt-test"
    assert facts["workspace"] == {"workspaceId": DEFAULT_WORKSPACE_ID}
    assert facts["approval"] == {"policyVersion": "approval.v1"}
    assert facts["resources"]["schemaVersion"] == "platform.resource-manifest.v1"
    assert facts["resources"]["resources"] == [
        {
            "kind": "context",
            "canonicalReference": "AGENTS.md",
            "precedence": 0,
            "trustOrigin": "workspace",
        }
    ]

    repository, registry, provider = _provider(service)
    handle = await provider.start_turn(session.id, "read the workspace")
    grant_frame = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    assert grant_frame.type.value == "model.grant"
    frame = decode_frame(registry.require("runtime-1").connection.pop_outbound(0.1))
    marker = next(
        tool["__pi_runtime_adapter_facts__"]
        for tool in frame.payload.turn.tools
        if "__pi_runtime_adapter_facts__" in tool
    )

    assert marker["model"]["provider"] == "openai"
    assert marker["model"]["modelId"] == "gpt-test"
    assert marker["workspace"] == {"workspaceId": DEFAULT_WORKSPACE_ID}
    assert marker["resources"]["resources"][0]["canonicalReference"] == "AGENTS.md"
    assert marker["resources"]["resources"][0]["byteSize"] == len(
        (tmp_path / "AGENTS.md").read_bytes()
    )
    assert "provider-secret" not in repr(marker)
    assert str(tmp_path.resolve()) not in json.dumps(
        repository.list_journal(session.id), ensure_ascii=False
    )
    assert handle.operation_id == frame.operation_id


def test_unknown_model_uses_conservative_capability_baseline_without_name_guessing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path, monkeypatch, models=["vision-reasoning-model"])
    session = _create(service, model="vision-reasoning-model")

    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    model_fact = persisted["metadata"]["pi_adapter_facts"]["model"]
    assert model_fact["reasoning"] is False
    assert model_fact["input"] == ["text"]
    assert model_fact["contextWindow"] == 4096
    assert model_fact["maxTokens"] == 512


def test_pi_session_population_includes_bounded_context_skills_templates_and_policy_fragments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only root context and explicit resource directories are authoritative."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("root context\n", encoding="utf-8")
    (workspace / "src").mkdir()
    (workspace / "src" / "AGENTS.md").write_text("nested context\n", encoding="utf-8")
    (workspace / "skills" / "review").mkdir(parents=True)
    (workspace / "skills" / "review" / "SKILL.md").write_text(
        "---\nname: review\ndescription: review\n---\nUse review.\n",
        encoding="utf-8",
    )
    (workspace / "prompts").mkdir()
    (workspace / "prompts" / "review.md").write_text(
        "---\ndescription: review\n---\nReview $ARGUMENTS\n",
        encoding="utf-8",
    )
    (workspace / "append-prompts").mkdir()
    (workspace / "append-prompts" / "approved.md").write_text(
        "Use approved tools only.\n", encoding="utf-8"
    )
    (workspace / "append.md").write_text(
        "ordinary root append must not load\n", encoding="utf-8"
    )
    (workspace / "append-prompt.md").write_text(
        "ordinary root append-prompt must not load\n", encoding="utf-8"
    )
    (workspace / "policy.md").write_text("Use only approved tools.\n", encoding="utf-8")
    monkeypatch.setattr(workspace_api.settings, "agent_default_project_path", str(workspace))
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")

    service = _service(workspace, monkeypatch)
    session = _create(service, project_path=str(workspace))
    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    resources = persisted["metadata"]["pi_adapter_facts"]["resources"]["resources"]

    assert [(item["kind"], item["canonicalReference"]) for item in resources] == [
        ("context", "AGENTS.md"),
        ("skill", "skills/review/SKILL.md"),
        ("template", "prompts/review.md"),
        ("append_prompt", "append-prompts/approved.md"),
    ]


def test_persisted_model_capability_override_controls_pi_model_fact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(
        tmp_path,
        monkeypatch,
        models=["vision-reasoning-model"],
        capabilities={
            "vision-reasoning-model": {
                "reasoning": True,
                "input": ["text", "image"],
                "context_window": 8192,
                "max_tokens": 2048,
            }
        },
    )
    session = _create(service, model="vision-reasoning-model")

    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    model_fact = persisted["metadata"]["pi_adapter_facts"]["model"]
    assert model_fact["reasoning"] is True
    assert model_fact["input"] == ["text", "image"]
    assert model_fact["contextWindow"] == 8192
    assert model_fact["maxTokens"] == 2048


@pytest.mark.parametrize(
    "capabilities",
    [
        {
            "vision-reasoning-model": {
                "reasoning": True,
                "input": ["text"],
                "context_window": 9_000_000,
                "max_tokens": 2048,
            }
        },
        {
            "vision-reasoning-model": {
                "reasoning": True,
                "input": ["text"],
                "context_window": 8192,
                "max_tokens": 2048,
                "api_key": "capability-secret",
            }
        },
    ],
)
def test_malformed_or_secret_model_capability_override_falls_back_to_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capabilities: dict[str, object],
) -> None:
    service = _service(
        tmp_path,
        monkeypatch,
        models=["vision-reasoning-model"],
        capabilities=capabilities,
    )
    session = _create(service, model="vision-reasoning-model")

    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    model_fact = persisted["metadata"]["pi_adapter_facts"]["model"]
    assert model_fact["reasoning"] is False
    assert model_fact["input"] == ["text"]
    assert model_fact["contextWindow"] == 4096
    assert model_fact["maxTokens"] == 512
    assert "capability-secret" not in json.dumps(persisted, ensure_ascii=False)


def test_create_session_replaces_caller_adapter_facts_with_server_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path, monkeypatch)
    session = service.create_session(
        AgentSessionCreate(
            title="caller facts are ignored",
            workspace_id=DEFAULT_WORKSPACE_ID,
            task_mode="build",
            provider="openai",
            model="gpt-test",
            metadata={
                "runtime_provider": "pi",
                "pi_adapter_facts": {
                    "model": {
                        "provider": "caller",
                        "modelId": "caller",
                        "api_key": "caller-secret",
                    },
                    "workspace": {"workspaceId": "caller-workspace"},
                    "approval": {"policyVersion": "caller-policy"},
                    "resources": {
                        "schemaVersion": "platform.resource-manifest.v1",
                        "resources": [],
                    },
                },
            },
        ),
        user_id="user-1",
    )
    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    facts = persisted["metadata"]["pi_adapter_facts"]
    assert facts["model"]["provider"] == "openai"
    assert facts["model"]["modelId"] == "gpt-test"
    assert facts["workspace"] == {"workspaceId": DEFAULT_WORKSPACE_ID}
    assert "caller-secret" not in json.dumps(persisted, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fact_key", "error_fragment"),
    [
        ("model", "model fact"),
        ("workspace", "workspace fact"),
        ("approval", "approval fact"),
        ("resources", "resource fact"),
    ],
)
async def test_coding_agent_start_fails_closed_when_persisted_fact_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fact_key: str,
    error_fragment: str,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    service = _service(tmp_path, monkeypatch)
    session = _create(service)
    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    facts = dict(persisted["metadata"]["pi_adapter_facts"])
    facts[fact_key] = {}
    metadata = dict(persisted["metadata"])
    metadata["pi_adapter_facts"] = facts
    service.repository.update_session(session.id, metadata=metadata)

    repository, registry, provider = _provider(service)
    with pytest.raises(PiRuntimeSelectionError, match=error_fragment):
        await provider.start_turn(session.id, "read the workspace")
    assert not repository.list_journal(session.id)
    with pytest.raises(TimeoutError):
        registry.require("runtime-1").connection.pop_outbound(0.01)


@pytest.mark.asyncio
async def test_create_session_without_configured_model_does_not_persist_stale_pi_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    service = _service(tmp_path, monkeypatch, configured=False)
    session = _create(service)
    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    assert "pi_adapter_facts" not in persisted["metadata"]

    repository, registry, provider = _provider(service)
    with pytest.raises(PiRuntimeSelectionError, match="adapter facts"):
        await provider.start_turn(session.id, "read the workspace")
    assert not repository.list_journal(session.id)
    with pytest.raises(TimeoutError):
        registry.require("runtime-1").connection.pop_outbound(0.01)


@pytest.mark.parametrize("task_mode", ["train", "hybrid"])
def test_train_and_hybrid_sessions_do_not_receive_pi_adapter_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_mode: str,
) -> None:
    service = _service(tmp_path, monkeypatch)
    session = _create(service, task_mode=task_mode)
    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    assert "pi_adapter_facts" not in persisted["metadata"]


@pytest.mark.asyncio
async def test_pi_project_path_without_workspace_identity_fails_closed_at_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
    service = _service(tmp_path, monkeypatch)
    session = _create(service, workspace_id=None, project_path=str(tmp_path))
    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    assert "pi_adapter_facts" not in persisted["metadata"]

    repository, registry, provider = _provider(service)
    with pytest.raises(PiRuntimeSelectionError, match="adapter facts"):
        await provider.start_turn(session.id, "read the workspace")
    assert not repository.list_journal(session.id)
    with pytest.raises(TimeoutError):
        registry.require("runtime-1").connection.pop_outbound(0.01)


def test_prompt_start_refreshes_facts_after_persisted_model_selection_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path, monkeypatch, models=["gpt-test", "gpt-next"])
    session = _create(service)
    response = service.start_prompt_background(
        session.id,
        AgentPromptRequest(
            content="use the next model", provider="openai", model="gpt-next"
        ),
        None,
    )

    persisted = service.repository.get_session(session.id)
    assert persisted is not None
    assert response.status == "running"
    assert persisted["provider"] == "openai"
    assert persisted["model"] == "gpt-next"
    assert persisted["metadata"]["pi_adapter_facts"]["model"]["modelId"] == "gpt-next"


def test_prompt_start_removes_pi_facts_when_saved_model_is_no_longer_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path, monkeypatch)
    session = _create(service)
    assert "pi_adapter_facts" in (service.repository.get_session(session.id) or {}).get(
        "metadata", {}
    )
    monkeypatch.setattr(
        "agent_session.services.session_lifecycle.cloud_provider_repository.get",
        lambda _provider: {},
    )

    response = service.start_prompt_background(
        session.id, AgentPromptRequest(content="the key was removed"), None
    )

    persisted = service.repository.get_session(session.id)
    assert response.status == "running"
    assert persisted is not None
    assert "pi_adapter_facts" not in persisted["metadata"]
