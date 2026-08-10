from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_runtime.resource_manifest import (
    RESOURCE_MANIFEST_SCHEMA_VERSION,
    ResourceManifestError,
    build_trusted_resource_manifest,
)
from cloud_models import CloudProviderRepository

from agent_session.model_capabilities import agent_model_tool_calling_status
from agent_session.models import (
    AgentMemoryFileResponse,
    AgentSessionCreate,
    AgentSessionOverviewResponse,
    AgentSessionPreferences,
    AgentSessionPreferencesUpdate,
    AgentSessionResponse,
)
from agent_session.permission import (
    default_deepagents_permission_metadata,
    normalize_autonomy_mode,
    permission_policy_for_agent,
)
from agent_session.runtime_contract import resolve_runtime_provider
from agent_session.runtime_policy import build_agent_runtime_policy
from agent_session.state import ensure_session_state
from api.workspace import resolve_agent_workspace
from core.config import settings
from security.encryption import secure_storage
from workspace.path_policy import require_valid_project_path, resolve_default_project_path

if TYPE_CHECKING:
    from agent_session.service import AgentSessionService

SAVED_CLOUD_PROVIDER_PRIORITY = ("deepseek", "openrouter", "openai")
_CALLER_METADATA_KEYS = frozenset({"orchestration_mode", "runtime_provider"})
_ORCHESTRATION_MODES = frozenset({"legacy", "shadow", "controlled"})
_RUNTIME_PROVIDERS = frozenset({"deepagents", "pi"})
_PI_ADAPTER_FACTS_KEY = "pi_adapter_facts"
_PI_MODEL_FACT_SCHEMA = "platform.model.v1"
_PI_APPROVAL_POLICY_VERSION = "approval.v1"
_PI_MODEL_API_OPENAI = "openai-completions"
_PI_MODEL_API_ANTHROPIC = "anthropic-messages"
# Optional server-maintained data in the secure provider record; it is not a
# field accepted from AgentSessionCreate metadata.
_PI_MODEL_CAPABILITIES_KEY = "model_capabilities"
_PI_MODEL_CAPABILITY_KEYS = frozenset(
    {"reasoning", "input", "context_window", "max_tokens"}
)
_PI_MODEL_CONTEXT_WINDOW_BASELINE = 4_096
_PI_MODEL_MAX_TOKENS_BASELINE = 512
_PI_MODEL_CONTEXT_WINDOW_MAX = 1_048_576
_PI_MODEL_MAX_TOKENS_MAX = 131_072
cloud_provider_repository = CloudProviderRepository(secure_storage)


def _safe_pi_fact_identity(value: object) -> str | None:
    """Accept only persisted provider/model identities safe for the Pi fact."""

    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > 256:
        return None
    lowered = candidate.lower()
    if any(
        marker in lowered
        for marker in (
            "api_key",
            "apikey",
            "authorization",
            "bearer ",
            "credential",
            "password",
            "provider_secret",
            "runtime_token",
            "secret",
            "token",
            "https://",
            "http://",
        )
    ):
        return None
    if any(character in candidate for character in ("?", "&", "#", "=", "\\", "\r", "\n")):
        return None
    return candidate


class SessionLifecycleService:
    def __init__(self, service: AgentSessionService) -> None:
        self.service = service

    def _default_project_path(self) -> str:
        return resolve_default_project_path(settings)

    def validate_project_path(self, project_path: str | None) -> str:
        return require_valid_project_path(project_path, settings)

    def _validate_project_path(self, project_path: str | None) -> str:
        return self.validate_project_path(project_path)

    @staticmethod
    def _safe_request_metadata(raw_metadata: dict[str, Any] | None) -> dict[str, Any]:
        """Keep caller metadata to explicit, non-authoritative creation options.

        Approval state, tool trust, identity, workspace ownership and runtime
        facts are server-owned.  In particular, callers must not pre-populate
        ``session_tool_trust`` to turn a policy ``ask`` into an allow.
        """
        raw = dict(raw_metadata or {})
        safe: dict[str, Any] = {}
        mode = raw.get("orchestration_mode")
        if isinstance(mode, str):
            normalized = mode.strip().lower()
            if normalized in _ORCHESTRATION_MODES:
                safe["orchestration_mode"] = normalized
        provider = raw.get("runtime_provider")
        if isinstance(provider, str):
            normalized_provider = provider.strip().lower()
            if normalized_provider in _RUNTIME_PROVIDERS:
                safe["runtime_provider"] = normalized_provider
        return safe

    def refresh_pi_adapter_facts(
        self,
        session: Mapping[str, Any],
        *,
        provider: str | None,
        model: str | None,
        model_configured: bool,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Refresh server-owned Pi facts from the current persisted authority.

        Creation writes the first snapshot, while prompt startup calls this
        again after resolving any persisted model change.  Resource declarations
        stay declarative here; ``PiRuntimeProvider`` recompiles their content
        and digest through ``TrustedResourceManifest`` immediately before
        accepting a turn.
        """

        next_metadata = dict(metadata if metadata is not None else session.get("metadata") or {})
        next_metadata.pop(_PI_ADAPTER_FACTS_KEY, None)
        facts = self._compile_pi_adapter_facts(
            session,
            provider=provider,
            model=model,
            model_configured=model_configured,
            metadata=next_metadata,
        )
        if facts is not None:
            next_metadata[_PI_ADAPTER_FACTS_KEY] = facts
        return next_metadata

    def _compile_pi_adapter_facts(
        self,
        session: Mapping[str, Any],
        *,
        provider: str | None,
        model: str | None,
        model_configured: bool,
        metadata: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Compile the existing ``platform.agent-session-facts.v1`` payload.

        This compiler intentionally has no caller-facing input for facts.  The
        model identity comes from the session columns, Workspace identity/path
        is revalidated through the Workspace resolver, approval is exercised
        through the existing permission policy, and resources are fixed to
        server-selected Workspace declarations.
        """

        try:
            runtime_provider = resolve_runtime_provider(metadata)
        except ValueError:
            return None
        task_mode = str(metadata.get("task_mode") or "build").strip().lower()
        if (
            runtime_provider != "pi"
            or str(session.get("agent_id") or "build") != "build"
            or task_mode in {"train", "hybrid"}
            or not model_configured
        ):
            return None

        provider_identity = _safe_pi_fact_identity(provider)
        model_identity = _safe_pi_fact_identity(model)
        if provider_identity is None or model_identity is None:
            return None

        workspace_raw = metadata.get("workspace")
        workspace = workspace_raw if isinstance(workspace_raw, Mapping) else {}
        workspace_id = _safe_pi_fact_identity(workspace.get("id"))
        workspace_path = workspace.get("path")
        project_path = session.get("project_path")
        if (
            workspace_id is None
            or not isinstance(project_path, str)
            or not project_path.strip()
            or not isinstance(workspace_path, str)
            or not workspace_path.strip()
        ):
            return None
        user_id = metadata.get("user_id")
        user_id = user_id if isinstance(user_id, str) and user_id.strip() else None
        try:
            resolved_project_path, resolved_workspace_id = resolve_agent_workspace(
                workspace_id,
                project_path,
                user_id=user_id,
            )
            if resolved_workspace_id != workspace_id:
                return None
            if Path(resolved_project_path).resolve() != Path(project_path).resolve():
                return None
            if Path(workspace_path).resolve() != Path(resolved_project_path).resolve():
                return None
        except (OSError, RuntimeError, ValueError):
            return None

        agent_id = str(session.get("agent_id") or "build")
        agent = self.service.agent_registry.get(agent_id)
        if agent is None or not agent.can_start_directly:
            return None
        try:
            # Keep approval semantics in the existing policy implementation;
            # the Pi fact carries only its version, never a second policy.
            permission_policy = permission_policy_for_agent(agent, agent_id, dict(metadata))
            if permission_policy.autonomy_mode() not in {"safe_auto", "confirm_all", "read_only"}:
                return None
            permission_policy.interrupt_on()
        except Exception:
            return None

        resource_declarations = self._pi_workspace_resource_declarations(resolved_project_path)
        facts: dict[str, Any] = {
            "model": {
                "schemaVersion": _PI_MODEL_FACT_SCHEMA,
                "provider": provider_identity,
                "modelId": model_identity,
                "api": self._pi_model_api(provider_identity),
                "name": model_identity,
                **self._pi_model_capabilities(provider_identity, model_identity),
            },
            "workspace": {"workspaceId": workspace_id},
            "approval": {"policyVersion": _PI_APPROVAL_POLICY_VERSION},
            "resources": {
                "schemaVersion": RESOURCE_MANIFEST_SCHEMA_VERSION,
                "resources": resource_declarations,
            },
        }
        candidate_metadata = dict(metadata)
        candidate_metadata[_PI_ADAPTER_FACTS_KEY] = facts
        candidate_session = dict(session)
        candidate_session.update(
            {
                "project_path": resolved_project_path,
                "provider": provider_identity,
                "model": model_identity,
                "metadata": candidate_metadata,
            }
        )
        try:
            # This validates the server-selected declarations now.  The
            # provider intentionally repeats the read/hash at turn start so a
            # changed file cannot leave a stale manifest in the worker.
            build_trusted_resource_manifest(candidate_session)
        except ResourceManifestError:
            return None
        return facts

    @staticmethod
    def _pi_model_capability_baseline() -> dict[str, Any]:
        """Return an explicit safe model capability baseline.

        Unknown model capabilities must stay conservative.  In particular,
        model names never imply reasoning or image support, and this baseline
        is intentionally much smaller than the SDK's previous hard-coded
        budget.
        """

        return {
            "reasoning": False,
            "input": ["text"],
            "contextWindow": _PI_MODEL_CONTEXT_WINDOW_BASELINE,
            "maxTokens": _PI_MODEL_MAX_TOKENS_BASELINE,
        }

    @staticmethod
    def _validate_pi_model_capabilities(value: object) -> dict[str, Any] | None:
        """Validate the non-secret capability override stored by the server."""

        if not isinstance(value, Mapping) or set(value) != _PI_MODEL_CAPABILITY_KEYS:
            return None
        reasoning = value.get("reasoning")
        modalities = value.get("input")
        context_window = value.get("context_window")
        max_tokens = value.get("max_tokens")
        if not isinstance(reasoning, bool):
            return None
        if (
            not isinstance(modalities, list | tuple)
            or not modalities
            or any(
                not isinstance(item, str) or item not in {"text", "image"}
                for item in modalities
            )
            or len(set(modalities)) != len(modalities)
        ):
            return None
        if (
            isinstance(context_window, bool)
            or not isinstance(context_window, int)
            or not 1 <= context_window <= _PI_MODEL_CONTEXT_WINDOW_MAX
        ):
            return None
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or not 1 <= max_tokens <= _PI_MODEL_MAX_TOKENS_MAX
            or max_tokens > context_window
        ):
            return None
        return {
            "reasoning": reasoning,
            "input": list(modalities),
            "contextWindow": context_window,
            "maxTokens": max_tokens,
        }

    @classmethod
    def _pi_model_capabilities(cls, provider: str, model: str) -> dict[str, Any]:
        """Resolve a selected model's server-persisted capability override."""

        try:
            config = cloud_provider_repository.get(provider)
        except Exception:
            return cls._pi_model_capability_baseline()
        if not isinstance(config, Mapping):
            return cls._pi_model_capability_baseline()
        capability_records = config.get(_PI_MODEL_CAPABILITIES_KEY)
        if not isinstance(capability_records, Mapping):
            return cls._pi_model_capability_baseline()
        override = cls._validate_pi_model_capabilities(capability_records.get(model))
        return override or cls._pi_model_capability_baseline()

    @staticmethod
    def _pi_workspace_resource_declarations(project_path: str) -> list[dict[str, Any]]:
        """Return only the canonical Workspace context selected by the server."""

        try:
            root = Path(project_path).resolve(strict=True)
            agents_file = root / "AGENTS.md"
            if not agents_file.is_file():
                return []
        except (OSError, RuntimeError, ValueError):
            return []
        return [
            {
                "kind": "context",
                "canonicalReference": "AGENTS.md",
                "precedence": 0,
                "trustOrigin": "workspace",
            }
        ]

    @staticmethod
    def _pi_model_api(provider: str) -> str:
        if provider.strip().lower() == "anthropic":
            return _PI_MODEL_API_ANTHROPIC
        try:
            config = cloud_provider_repository.get(provider)
        except Exception:
            config = {}
        interface = str(config.get("interface_format") or "").strip().lower() if isinstance(config, dict) else ""
        return _PI_MODEL_API_ANTHROPIC if interface == "anthropic-messages" else _PI_MODEL_API_OPENAI

    def create_session(
        self,
        request: AgentSessionCreate,
        user_id: str | None = None,
        *,
        client_command_id: str | None = None,
    ) -> AgentSessionResponse:
        project_path, workspace_id = resolve_agent_workspace(
            request.workspace_id,
            request.project_path,
            user_id=user_id,
        )
        agent = self._require_direct_agent(request.agent_id)
        provider, model, model_configured = self.resolve_session_model_availability(agent.id, request.provider, request.model)
        enabled_skill_sources = self._normalize_enabled_skill_sources(request.enabled_skill_sources)
        autonomy_mode = normalize_autonomy_mode(request.autonomy_mode)
        # autonomy_mode → deepagents_interrupt_on defaults; explicit override still wins if set later.
        metadata: dict[str, Any] = {
            **default_deepagents_permission_metadata(autonomy_mode),
            "enabled_skill_sources": enabled_skill_sources,
            "model_configured": model_configured,
            "model_configuration": self.get_model_configuration_status(provider, model, model_configured),
            "workspace": {"id": workspace_id, "path": project_path},
            "task_mode": request.task_mode,
            # Only explicit, non-authoritative creation options are accepted
            # from callers. Security and recovery state stays server-owned.
            **self._safe_request_metadata(request.metadata),
        }
        if request.scope_paths or request.scope_notes:
            from agent_session.task_scope import apply_task_scope_to_metadata

            metadata = apply_task_scope_to_metadata(
                metadata,
                project_path,
                paths=request.scope_paths,
                notes=request.scope_notes,
            )
        if user_id:
            metadata["user_id"] = user_id
        if client_command_id is not None:
            normalized_command_id = client_command_id.strip()
            if not normalized_command_id or len(normalized_command_id) > 200:
                raise ValueError("client_command_id must be a non-empty bounded identifier")
            metadata["agent_client_command_id"] = normalized_command_id
        metadata = self.refresh_pi_adapter_facts(
            {
                "agent_id": agent.id,
                "project_path": project_path,
                "provider": provider,
                "model": model,
                "metadata": metadata,
            },
            provider=provider,
            model=model,
            model_configured=model_configured,
            metadata=metadata,
        )
        session = self.service.repository.create_session(
            {
                "chat_session_id": request.chat_session_id,
                "agent_id": agent.id,
                "title": request.title or "Agent Session",
                "project_path": project_path,
                "provider": provider,
                "model": model,
                "metadata": metadata,
            }
        )
        session["parts"] = []
        self.service.publish_task_context_initialized(
            session["id"],
            workspace_id=workspace_id,
            workspace_label=Path(project_path).name or "Workspace",
            task_mode=request.task_mode,
        )
        return self._session_response(session)

    def create_continuation_session(
        self,
        *,
        workspace_id: str,
        continuation_context: dict[str, Any],
        user_id: str,
        provider: str | None = None,
        model: str | None = None,
    ) -> AgentSessionResponse:
        """Create a fresh, policy-checked session from read-only import context.

        This intentionally calls the normal lifecycle rather than restoring a
        runtime snapshot.  In particular, the new DeepAgents thread, permission
        policy and tool trust are created by the current machine's defaults.
        """
        task_mode = continuation_context.get("mode")
        task_mode = task_mode if task_mode in {"build", "train", "hybrid"} else "build"
        title = str(continuation_context.get("title") or "Continued Agent task").strip()[:200]
        session = self.create_session(
            AgentSessionCreate(
                agent_id="build",
                title=title or "Continued Agent task",
                workspace_id=workspace_id,
                task_mode=task_mode,
                provider=provider,
                model=model,
                # No autonomy value is inherited: current local default wins.
                autonomy_mode=None,
            ),
            user_id=user_id,
        )
        metadata = dict(session.metadata or {})
        metadata["continuation"] = self._safe_continuation_metadata(continuation_context)
        # Defensive assertions against accidentally transferring authority when
        # a future context schema gains fields.
        for key in ("session_tool_trust", "approval", "approvals", "deepagents_checkpoint", "deepagents_thread_id"):
            metadata.pop(key, None)
        updated = self.service.repository.update_session(session.id, metadata=metadata)
        updated["parts"] = []
        return self._session_response(updated)

    @staticmethod
    def _safe_continuation_metadata(context: dict[str, Any]) -> dict[str, Any]:
        """An allowlist makes continuation context non-executable by design."""
        safe: dict[str, Any] = {}
        for key in (
            "source_task_fingerprint",
            "title",
            "mode",
            "status",
            "execution_plan",
            "summary",
            "changed_files",
            "verifications",
            "resource_references",
            "updated_at",
        ):
            value = context.get(key)
            if value is not None:
                safe[key] = value
        return safe

    def _require_direct_agent(self, agent_id: str):
        agent = self.service.agent_registry.get(agent_id)
        if agent is None:
            raise ValueError(f"Unknown agent id: {agent_id}")
        if not agent.can_start_directly:
            raise ValueError(f"Agent '{agent_id}' cannot be started directly in mode '{agent.mode}'")
        return agent

    def _resolve_session_model_defaults(self, agent_id: str, provider: str | None, model: str | None) -> tuple[str | None, str | None]:
        if provider and model:
            return provider, model
        if provider:
            saved_provider, saved_model = self._saved_cloud_provider_model(provider)
            if saved_provider and saved_model:
                return provider, model or saved_model
        if not provider and not model:
            saved_provider, saved_model = self._saved_cloud_provider_model()
            if saved_provider and saved_model:
                return saved_provider, saved_model
        agent = self.service.agent_registry.get(agent_id)
        return provider or (agent.default_provider if agent else None), model or (agent.default_model if agent else None)

    def resolve_session_model_availability(
        self,
        agent_id: str,
        provider: str | None,
        model: str | None,
    ) -> tuple[str | None, str | None, bool]:
        resolved_provider, resolved_model = self._resolve_session_model_defaults(agent_id, provider, model)
        tool_status = agent_model_tool_calling_status(resolved_provider, settings)
        has_identity = bool(resolved_provider and resolved_model)
        if self.service.model_call is not None:
            configured = True
        elif not has_identity or not tool_status.get("supported"):
            configured = False
        elif self._is_local_tool_capable_provider(resolved_provider):
            # Ollama (and future local tool backends): selecting provider:model is enough.
            # Do not require a cloud API key vault entry.
            configured = True
        else:
            configured = self._has_saved_cloud_model(resolved_provider, resolved_model)
        return resolved_provider, resolved_model, configured

    @staticmethod
    def _is_local_tool_capable_provider(provider: str | None) -> bool:
        """True for local providers that support Agent tools without cloud credentials."""
        status = agent_model_tool_calling_status(provider, settings)
        if not status.get("supported"):
            return False
        # Cloud path uses via=cloud_provider and still needs a saved API key.
        via = str(status.get("via") or "")
        return via not in {"", "cloud_provider"} and status.get("backend") in {"ollama"}

    def get_model_configuration_status(
        self,
        provider: str | None,
        model: str | None,
        configured: bool,
    ) -> dict[str, Any]:
        """Expose non-secret model readiness on the persisted session metadata."""
        tool_status = agent_model_tool_calling_status(provider, settings)
        message = tool_status["message"]
        if not configured and message is None:
            message = "Agent 模型未配置：请先在 Agent 工作台配置可用的 provider:model。"
        return {
            "configured": configured,
            "provider": provider,
            "model": model,
            "tool_calling_supported": bool(tool_status["supported"]),
            "message": message,
        }

    def _saved_cloud_provider_model(self, provider: str | None = None) -> tuple[str | None, str | None]:
        providers = [provider] if provider else list(SAVED_CLOUD_PROVIDER_PRIORITY)
        if not provider:
            for provider_id in cloud_provider_repository.custom_provider_ids():
                if provider_id not in providers:
                    providers.append(provider_id)

        for provider_id in providers:
            if not provider_id:
                continue
            key_data = cloud_provider_repository.get(provider_id)
            if not isinstance(key_data, dict) or not key_data.get("api_key"):
                continue
            model = str(key_data.get("default_model") or "").strip()
            if not model:
                models = key_data.get("models") or []
                if models:
                    model = str(models[0] or "").strip()
            if model:
                return str(provider_id), model
        return None, None

    def _has_saved_cloud_model(self, provider: str | None, model: str | None) -> bool:
        if not provider or not model:
            return False
        key_data = cloud_provider_repository.get(provider)
        if not isinstance(key_data, dict) or not key_data.get("api_key"):
            return False
        saved_model = str(key_data.get("default_model") or "").strip()
        models = [str(item or "").strip() for item in key_data.get("models") or []]
        return not saved_model or saved_model == model or model in models

    def get_session(self, session_id: str) -> AgentSessionResponse:
        session = self.service.repository.get_session(session_id)
        if not session:
            raise ValueError("Agent session not found")
        session["parts"] = self.service.repository.list_parts(session_id)
        return self._session_response(session)

    def update_session_preferences(
        self,
        session_id: str,
        request: AgentSessionPreferencesUpdate,
    ) -> AgentSessionResponse:
        session = self.service.repository.get_session(session_id)
        if not session:
            raise ValueError("Agent session not found")
        metadata = ensure_session_state(dict(session.get("metadata") or {}))
        preferences = self._session_preferences(metadata).model_dump()
        if request.display_title is not None:
            display_title = request.display_title.strip()
            if not display_title:
                preferences["display_title"] = None
            else:
                preferences["display_title"] = display_title[:80]
        if request.pinned is not None:
            preferences["pinned"] = bool(request.pinned)
        if request.archived is not None:
            preferences["archived"] = bool(request.archived)
        preferences["updated_at"] = datetime.now().isoformat()
        metadata["ui_preferences"] = preferences
        if request.clear_scope or request.scope_paths is not None or request.scope_notes is not None:
            from agent_session.task_scope import apply_task_scope_to_metadata, get_task_scope

            if request.clear_scope:
                metadata = apply_task_scope_to_metadata(
                    metadata,
                    session.get("project_path"),
                    clear=True,
                )
            else:
                existing = get_task_scope(metadata) or {}
                paths = (
                    request.scope_paths
                    if request.scope_paths is not None
                    else list(existing.get("paths") or [])
                )
                notes = (
                    request.scope_notes
                    if request.scope_notes is not None
                    else existing.get("notes")
                )
                metadata = apply_task_scope_to_metadata(
                    metadata,
                    session.get("project_path"),
                    paths=paths,
                    notes=notes if isinstance(notes, str) or notes is None else str(notes),
                )
        updated = self.service.repository.update_session(session_id, metadata=metadata)
        updated["parts"] = self.service.repository.list_parts(session_id)
        return self._session_response(updated)

    def list_sessions(self, user_id: str, include_all: bool = False, limit: int = 100) -> list[AgentSessionResponse]:
        sessions = self.service.repository.list_sessions(limit)
        visible = []
        for session in sessions:
            owner = str((session.get("metadata") or {}).get("user_id") or "").strip()
            if include_all or not owner or owner == user_id:
                session["parts"] = []
                visible.append(self._session_response(session))
        return visible

    def _session_response(self, session: dict[str, Any]) -> AgentSessionResponse:
        """Map persisted task-context metadata onto every session response."""
        hydrated = self.service.event_service._attach_recovery_diagnostics(session)
        metadata = dict(hydrated.get("metadata") or {})
        workspace = metadata.get("workspace")
        workspace = workspace if isinstance(workspace, dict) else {}
        workspace_id = workspace.get("id")
        task_mode = metadata.get("task_mode")
        hydrated["workspace_id"] = str(workspace_id).strip() if workspace_id else None
        hydrated["task_mode"] = task_mode if task_mode in {"build", "train", "hybrid"} else None
        return AgentSessionResponse(**hydrated)

    def get_overview(self, session_id: str) -> AgentSessionOverviewResponse:
        session = self.get_session(session_id)
        metadata = dict(session.metadata or {})
        diagnostics = dict(metadata.get("diagnostics") or {})
        return AgentSessionOverviewResponse(
            session=session,
            recent_events=list(diagnostics.get("recent_events") or []),
            artifacts=self.service.event_service._build_artifacts(session.parts),
            diagnostics=diagnostics,
        )

    def get_workspace(self, session_id: str) -> Any:
        return self.service.workspace_view_service.get_workspace(session_id)

    def list_memory_files(self, session_id: str) -> list[AgentMemoryFileResponse]:
        session = self.get_session(session_id)
        from memory.memory_service import get_memory_service

        service = get_memory_service()
        namespaces = self._resource_profile_for_session(session).memory.get("namespaces") or []
        files = []
        for namespace in namespaces:
            if not isinstance(namespace, dict):
                continue
            files.extend(service.list_files(str(namespace.get("scope") or ""), str(namespace.get("namespace") or "")))
        return [AgentMemoryFileResponse(**file) for file in files]

    def read_memory_file(self, session_id: str, path: str) -> AgentMemoryFileResponse:
        session = self.get_session(session_id)
        scope, namespace, relative_path = self._resolve_memory_file_path(
            path,
            resource_profile=self._resource_profile_for_session(session).model_dump(),
        )
        from memory.memory_service import get_memory_service

        try:
            file = get_memory_service().store.read_file_by_path(scope, namespace, relative_path)
        except (FileNotFoundError, ValueError) as exc:
            raise ValueError("Memory file not found") from exc
        return AgentMemoryFileResponse(**file)

    def _resource_profile_for_session(self, session: AgentSessionResponse):
        agent_id = str(session.agent_id or "build")
        agent = self.service.agent_registry.get(agent_id)
        policy = build_agent_runtime_policy(
            agent=agent,
            agent_id=agent_id,
            project_path=session.project_path or ".",
            metadata=dict(session.metadata or {}),
            provider=session.provider,
            model=session.model,
            runtime_kind="agent_session",
            thread_id=str((session.metadata or {}).get("deepagents_thread_id") or f"agent_session:{session.id}:deepagents"),
            checkpointer=True,
            agent_registry=self.service.agent_registry,
        )
        return policy.resource_profile

    @staticmethod
    def _session_preferences(metadata: dict[str, Any]) -> AgentSessionPreferences:
        raw = metadata.get("ui_preferences")
        raw = raw if isinstance(raw, dict) else {}
        display_title = raw.get("display_title")
        display_title = display_title.strip()[:80] if isinstance(display_title, str) and display_title.strip() else None
        return AgentSessionPreferences(
            display_title=display_title,
            pinned=bool(raw.get("pinned")),
            archived=bool(raw.get("archived")),
            updated_at=str(raw.get("updated_at") or "") or None,
        )

    @staticmethod
    def _normalize_enabled_skill_sources(enabled_skill_sources: list[str] | None) -> list[str] | None:
        if enabled_skill_sources is None:
            return None
        return [source for source in (str(item).strip() for item in enabled_skill_sources) if source]

    @staticmethod
    def _resolve_memory_file_path(
        path: str,
        *,
        resource_profile: dict[str, Any],
    ) -> tuple[str, str, str]:
        normalized = path.strip().replace("\\", "/")
        for namespace in dict(resource_profile.get("memory") or {}).get("namespaces") or []:
            if not isinstance(namespace, dict):
                continue
            mount = str(namespace.get("mount") or "").rstrip("/") + "/"
            if normalized.startswith(mount):
                relative = normalized.removeprefix(mount).lstrip("/")
                return (
                    str(namespace.get("scope") or ""),
                    str(namespace.get("namespace") or ""),
                    SessionLifecycleService._validate_memory_relative_path(relative),
                )
        raise ValueError("Unsupported memory path")

    @staticmethod
    def _validate_memory_relative_path(relative_path: str) -> str:
        candidate = relative_path.strip().replace("\\", "/")
        path = Path(candidate)
        if not candidate or path.is_absolute() or ".." in path.parts or not candidate.endswith(".md"):
            raise ValueError("Unsupported memory path")
        return candidate
