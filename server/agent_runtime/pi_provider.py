"""Python-authoritative Pi Build turn provider.

This module owns the small Task 4 control-plane adapter: commands are written
to SQLite before they are queued, inbound tool calls become invocation facts
before the canonical gateway runs, and gateway/model/lifecycle results are
published only through committed runtime outbox rows.  It intentionally does
not import or invoke the DeepAgents execution loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_session.repository import AgentSessionRepository
from agent_session.runtime_contract import PI_BUILD_PROMPT, resolve_runtime_provider
from cloud_models import CloudProviderRepository

from core.config import settings
from security.encryption import secure_storage

from .approval_resume import (
    PiApprovalResolution,
    PiApprovalResumeCoordinator,
    PiRestoreStateUnavailable,
)
from .contracts import (
    CancellationRequest,
    CancelReason,
    CanonicalToolResult,
    CompactionCommand,
    NavigateTreeCommand,
    PlatformSessionState,
    TurnRequest,
    thaw_json,
    verify_platform_session_state_digest,
)
from .intervention import PiInterventionService
from .memory_context import (
    MemoryContextError,
    memory_scope,
    memory_summary,
    select_memory_snapshot,
)
from .protocol import (
    AssistantMessageCompletedPayload,
    AssistantTextDeltaPayload,
    CancelFrame,
    CompactFrame,
    CompactPayload,
    FrameType,
    LifecyclePayload,
    ModelGrantData,
    ModelGrantFrame,
    ModelGrantPayload,
    NavigateTreeFrame,
    NavigateTreePayload,
    ResolveApprovalFrame,
    RestoreFrame,
    RuntimeFrame,
    SessionStateFrame,
    SnapshotCandidateFrame,
    StartTurnFrame,
    ToolErrorFrame,
    ToolInvokeFrame,
    ToolResultFrame,
)
from .recovery import PiRecoveryCoordinator, PiRecoveryDispatch
from .repository import (
    AgentRuntimeRepository,
    RuntimeIdentityConflict,
    sanitize_public_payload,
)
from .resource_manifest import (
    ResourceManifestError,
    TrustedResourceManifest,
    build_trusted_resource_manifest,
    default_platform_resource_root,
)
from .tool_bridge import PI_MUTATING_TOOL_NAMES, PiToolApprovalRequired, PiToolBridge
from .worker_registry import WorkerNotReadyError, WorkerRegistry


class PiRuntimeError(RuntimeError):
    """Safe, stable Pi provider error."""


class PiRuntimeSelectionError(PiRuntimeError):
    """The session is not an explicit, supported Pi Build session."""


class PiRuntimeUnavailable(PiRuntimeError):
    """The explicit Pi provider cannot currently reach a worker."""


@dataclass(frozen=True, slots=True)
class PiTurnHandle:
    session_id: str
    operation_id: str
    turn_id: str
    runtime_instance_id: str
    tools: tuple[dict[str, Any], ...]
    session_host: str = "coding-agent"


_LIFECYCLE_TYPES: frozenset[FrameType] = frozenset(
    {
        FrameType.TURN_STARTED,
        FrameType.TURN_COMPLETED,
        FrameType.TURN_FAILED,
        FrameType.MESSAGE_STARTED,
        FrameType.MESSAGE_COMPLETED,
        FrameType.ASSISTANT_TEXT_DELTA,
        FrameType.ASSISTANT_MESSAGE_COMPLETED,
        FrameType.TOOL_STARTED,
        FrameType.TOOL_COMPLETED,
        FrameType.QUEUE_ACCEPTED,
        FrameType.QUEUE_CONSUMED,
    }
)
_DEFAULT_PROVIDER: PiRuntimeProvider | None = None


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _safe_public(value: object) -> object:
    return sanitize_public_payload(value)


_PI_SESSION_HOST_ENV = "PI_SESSION_HOST"
_PI_SESSION_HOSTS = frozenset({"coding-agent"})
_PI_RUNTIME_ADAPTER_FACTS_KEY = "__pi_runtime_adapter_facts__"
_PI_RUNTIME_ADAPTER_FACTS_SCHEMA = "platform.agent-session-facts.v1"
_PI_RESOURCE_FACTS_SCHEMA = "platform.resource-manifest.v1"
_SECRET_FACT_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "bearer",
        "credential",
        "password",
        "provider_secret",
        "runtime_token",
        "secret",
        "token",
    }
)


def _session_host() -> str:
    value = os.environ.get(_PI_SESSION_HOST_ENV, "coding-agent").strip().lower()
    if value not in _PI_SESSION_HOSTS:
        raise PiRuntimeSelectionError(
            "Pi session host selection is invalid; only Coding Agent SDK is supported"
        )
    return value


# Task 16F native-provider grant assembly. Python stays the credential
# authority; the worker receives one in-memory, session-scoped grant.
_MODEL_GRANT_API_OPENAI = "openai-completions"
_MODEL_GRANT_API_ANTHROPIC = "anthropic-messages"
_MODEL_GRANT_CONTEXT_WINDOW_BASELINE = 4_096
_MODEL_GRANT_MAX_TOKENS_BASELINE = 512
_LOCAL_INFERENCE_PROVIDERS = frozenset({"local", "ollama"})

_cloud_provider_repository_instance: CloudProviderRepository | None = None


def _cloud_provider_repository() -> CloudProviderRepository:
    """Lazy singleton over the encrypted model-center provider store."""

    global _cloud_provider_repository_instance
    if _cloud_provider_repository_instance is None:
        _cloud_provider_repository_instance = CloudProviderRepository(secure_storage)
    return _cloud_provider_repository_instance


def _model_grant_capabilities(provider: str, model: str) -> dict[str, Any]:
    """Conservative capability resolution mirroring the lifecycle fact path."""

    baseline: dict[str, Any] = {
        "reasoning": False,
        "input": ("text",),
        "context_window": _MODEL_GRANT_CONTEXT_WINDOW_BASELINE,
        "max_tokens": _MODEL_GRANT_MAX_TOKENS_BASELINE,
    }
    try:
        config = _cloud_provider_repository().get(provider)
    except Exception:  # noqa: BLE001 - unknown providers keep the baseline
        return baseline
    if not isinstance(config, Mapping):
        return baseline
    records = config.get("model_capabilities")
    if not isinstance(records, Mapping):
        return baseline
    override = records.get(model)
    if not isinstance(override, Mapping):
        return baseline
    reasoning = override.get("reasoning")
    modalities = override.get("input")
    context_window = override.get("context_window")
    max_tokens = override.get("max_tokens")
    if not isinstance(reasoning, bool):
        return baseline
    if (
        not isinstance(modalities, list | tuple)
        or not modalities
        or any(item not in {"text", "image"} for item in modalities)
    ):
        return baseline
    if (
        not isinstance(context_window, int)
        or isinstance(context_window, bool)
        or not 1 <= context_window <= 1_000_000_000
    ):
        return baseline
    if (
        not isinstance(max_tokens, int)
        or isinstance(max_tokens, bool)
        or not 1 <= max_tokens <= context_window
    ):
        return baseline
    return {
        "reasoning": reasoning,
        "input": tuple(modalities),
        "context_window": context_window,
        "max_tokens": max_tokens,
    }


def _assemble_model_grant(session: Mapping[str, Any]) -> ModelGrantData:
    """Build the session-scoped provider grant from persisted authority."""

    provider = str(session.get("provider") or "").strip()
    model = str(session.get("model") or "").strip()
    session_id = str(session.get("id") or session.get("session_id") or "").strip()
    if not provider or not model or not session_id:
        raise PiRuntimeSelectionError("Pi session model selection is incomplete")

    if provider in _LOCAL_INFERENCE_PROVIDERS:
        if settings.inference_execution_mode != "service":
            raise PiRuntimeSelectionError(
                "Pi native providers require the local inference service execution mode"
            )
        base_url = f"{settings.inference_service_url.rstrip('/')}/v1"
        api_key = settings.inference_internal_api_key
        api = _MODEL_GRANT_API_OPENAI
    else:
        try:
            config = _cloud_provider_repository().get(provider)
        except Exception as exc:  # noqa: BLE001 - fail closed, never fall back
            raise PiRuntimeSelectionError(
                "Pi model provider is not configured"
            ) from exc
        if not isinstance(config, Mapping):
            raise PiRuntimeSelectionError("Pi model provider is not configured")
        api_key = str(config.get("api_key") or "").strip()
        if not api_key:
            raise PiRuntimeSelectionError(
                "Pi model provider credentials are not configured"
            )
        raw_base_url = str(config.get("base_url") or "").strip().rstrip("/")
        base_url = raw_base_url or None
        interface = str(config.get("interface_format") or "").strip().lower()
        api = (
            _MODEL_GRANT_API_ANTHROPIC
            if provider.strip().lower() == "anthropic"
            or interface == "anthropic-messages"
            else _MODEL_GRANT_API_OPENAI
        )

    capabilities = _model_grant_capabilities(provider, model)
    return ModelGrantData(
        session_id=session_id,
        provider_id=provider,
        model_id=model,
        api=api,
        base_url=base_url,
        api_key=api_key,
        name=model,
        reasoning=capabilities["reasoning"],
        input=capabilities["input"],
        context_window=capabilities["context_window"],
        max_tokens=capabilities["max_tokens"],
    )


def _mapping(value: object, message: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PiRuntimeSelectionError(message)
    return value


def _assert_no_secret_fact_keys(value: object) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if str(key).lower().replace("-", "_") in _SECRET_FACT_KEYS:
                raise PiRuntimeSelectionError(
                    "Pi adapter facts contain a forbidden credential field"
                )
            _assert_no_secret_fact_keys(nested)
    elif isinstance(value, list | tuple):
        for nested in value:
            _assert_no_secret_fact_keys(nested)


def _exact_fact(
    record: Mapping[str, Any], keys: frozenset[str], message: str
) -> dict[str, Any]:
    _assert_no_secret_fact_keys(record)
    if set(record) != set(keys):
        raise PiRuntimeSelectionError(message)
    return {str(key): value for key, value in record.items()}


def _coding_agent_facts(
    session: Mapping[str, Any],
    *,
    resource_binding: TrustedResourceManifest | None = None,
    include_private_paths: bool = True,
) -> dict[str, Any]:
    metadata = session.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    raw = metadata.get("pi_adapter_facts")
    if not isinstance(raw, Mapping):
        raise PiRuntimeSelectionError("Pi adapter facts are incomplete")
    facts = _exact_fact(
        raw,
        frozenset({"model", "workspace", "approval", "resources"}),
        "Pi adapter facts are incomplete",
    )
    model_raw = _mapping(facts["model"], "Pi model fact is incomplete")
    _assert_no_secret_fact_keys(model_raw)
    model_keys = frozenset(
        {
            "schemaVersion",
            "provider",
            "modelId",
            "api",
            "name",
            "reasoning",
            "input",
            "contextWindow",
            "maxTokens",
            "baseUrl",
        }
    )
    if not set(model_raw).issubset(model_keys) or not set(model_raw).issuperset(
        model_keys - {"baseUrl"}
    ):
        raise PiRuntimeSelectionError("Pi model fact is incomplete")
    model = {str(key): value for key, value in model_raw.items()}
    if model["schemaVersion"] != "platform.model.v1":
        raise PiRuntimeSelectionError("Pi model fact is unsupported")
    if not all(
        isinstance(model[key], str) and str(model[key]).strip()
        for key in ("provider", "modelId", "api", "name")
    ):
        raise PiRuntimeSelectionError("Pi model fact is incomplete")
    if (
        not isinstance(model["reasoning"], bool)
        or not isinstance(model["input"], list | tuple)
        or not model["input"]
    ):
        raise PiRuntimeSelectionError("Pi model fact is incomplete")
    if any(item not in {"text", "image"} for item in model["input"]):
        raise PiRuntimeSelectionError("Pi model fact is incomplete")
    if "baseUrl" in model and (
        not isinstance(model["baseUrl"], str) or "?" in model["baseUrl"]
    ):
        raise PiRuntimeSelectionError("Pi model fact is incomplete")
    if any(
        not isinstance(model[key], int)
        or isinstance(model[key], bool)
        or model[key] < 0
        for key in ("contextWindow", "maxTokens")
    ):
        raise PiRuntimeSelectionError("Pi model fact is incomplete")
    workspace = _exact_fact(
        _mapping(facts["workspace"], "Pi workspace fact is incomplete"),
        frozenset({"workspaceId"}),
        "Pi workspace fact is incomplete",
    )
    if (
        not isinstance(workspace["workspaceId"], str)
        or not workspace["workspaceId"].strip()
    ):
        raise PiRuntimeSelectionError("Pi workspace fact is incomplete")
    approval = _exact_fact(
        _mapping(facts["approval"], "Pi approval fact is incomplete"),
        frozenset({"policyVersion"}),
        "Pi approval fact is incomplete",
    )
    if (
        not isinstance(approval["policyVersion"], str)
        or not approval["policyVersion"].strip()
    ):
        raise PiRuntimeSelectionError("Pi approval fact is incomplete")
    resources = _exact_fact(
        _mapping(facts["resources"], "Pi resource fact is incomplete"),
        frozenset({"schemaVersion", "resources"}),
        "Pi resource fact is incomplete",
    )
    if resources["schemaVersion"] != _PI_RESOURCE_FACTS_SCHEMA or not isinstance(
        resources["resources"], list | tuple
    ):
        raise PiRuntimeSelectionError("Pi resource fact is unsupported")
    try:
        resource_binding = resource_binding or build_trusted_resource_manifest(session)
        resource_wire = resource_binding.to_wire(include_private=include_private_paths)
    except ResourceManifestError as exc:
        raise PiRuntimeSelectionError("Pi resource fact is unsupported") from exc
    return {
        "schemaVersion": _PI_RUNTIME_ADAPTER_FACTS_SCHEMA,
        "host": "coding-agent",
        "model": model,
        "workspace": workspace,
        "approval": approval,
        "resources": resource_wire,
    }


def _adapter_markers(
    session: Mapping[str, Any],
    host: str,
    *,
    trusted_platform_root: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if host == "core":
        marker = {
            _PI_RUNTIME_ADAPTER_FACTS_KEY: {
                "schemaVersion": _PI_RUNTIME_ADAPTER_FACTS_SCHEMA,
                "host": "core",
            }
        }
        return marker, marker
    metadata = session.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    facts = metadata.get("pi_adapter_facts")
    facts = facts if isinstance(facts, Mapping) else {}
    if not isinstance(facts.get("resources"), Mapping):
        raise PiRuntimeSelectionError("Pi adapter facts are incomplete")
    try:
        binding = build_trusted_resource_manifest(
            session, platform_root=trusted_platform_root
        )
    except ResourceManifestError as exc:
        raise PiRuntimeSelectionError("Pi resource fact is unsupported") from exc
    return (
        {
            _PI_RUNTIME_ADAPTER_FACTS_KEY: _coding_agent_facts(
                session, resource_binding=binding
            )
        },
        {
            _PI_RUNTIME_ADAPTER_FACTS_KEY: _coding_agent_facts(
                session,
                resource_binding=binding,
                include_private_paths=False,
            )
        },
    )


def _adapter_marker(
    session: Mapping[str, Any],
    host: str,
    *,
    trusted_platform_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    return _adapter_markers(session, host, trusted_platform_root=trusted_platform_root)[
        0
    ]


def _host_from_tools(tools: object) -> str | None:
    marker = _adapter_facts_from_tools(tools)
    if not isinstance(marker, Mapping):
        return None
    host = marker.get("host")
    return str(host).strip().lower() if isinstance(host, str) else None


def _adapter_facts_from_tools(tools: object) -> Mapping[str, Any] | None:
    if not isinstance(tools, list | tuple):
        return None
    marker = next(
        (
            item.get(_PI_RUNTIME_ADAPTER_FACTS_KEY)
            for item in tools
            if isinstance(item, Mapping) and _PI_RUNTIME_ADAPTER_FACTS_KEY in item
        ),
        None,
    )
    return marker if isinstance(marker, Mapping) else None


def _resource_manifest_digest_from_facts(facts: object) -> str:
    if not isinstance(facts, Mapping):
        raise RuntimeIdentityConflict("Pi resource manifest correlation is incomplete")
    resources = facts.get("resources")
    if not isinstance(resources, Mapping):
        raise RuntimeIdentityConflict("Pi resource manifest correlation is incomplete")
    digest = resources.get("manifestDigest")
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        raise RuntimeIdentityConflict("Pi resource manifest correlation is invalid")
    return digest


def _tools_without_marker(tools: object) -> tuple[dict[str, Any], ...]:
    if not isinstance(tools, list | tuple):
        return ()
    return tuple(
        dict(item)
        for item in tools
        if isinstance(item, Mapping) and _PI_RUNTIME_ADAPTER_FACTS_KEY not in item
    )


def _restore_state_for_host(
    session: Mapping[str, Any],
    restore_state: Any,
    host: str,
    *,
    trusted_platform_root: str | os.PathLike[str] | None = None,
) -> Any:
    if host == "core":
        return restore_state
    marker = _adapter_marker(session, host, trusted_platform_root=trusted_platform_root)
    tools = list(_tools_without_marker(getattr(restore_state, "tools", ())))
    tools.append(marker)
    return restore_state.model_copy(update={"tools": tuple(tools)})


def _restore_adapter_facts_for_state(
    session: Mapping[str, Any],
    state: PlatformSessionState,
    *,
    trusted_platform_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Rebuild current trusted resources for a durable session-state image."""

    try:
        marker = _adapter_marker(
            session,
            "coding-agent",
            trusted_platform_root=trusted_platform_root,
        )
    except PiRuntimeSelectionError as exc:
        raise PiRestoreStateUnavailable(
            "Pi resource manifest could not be rebuilt",
            reason_code="resource_manifest_mismatch",
        ) from exc
    raw = marker.get(_PI_RUNTIME_ADAPTER_FACTS_KEY)
    if not isinstance(raw, Mapping):
        raise PiRestoreStateUnavailable(
            "Pi resource manifest could not be rebuilt",
            reason_code="resource_manifest_mismatch",
        )
    thawed = thaw_json(raw)
    if not isinstance(thawed, dict):
        raise PiRestoreStateUnavailable(
            "Pi resource manifest could not be rebuilt",
            reason_code="resource_manifest_mismatch",
        )
    facts = dict(thawed)
    resources = facts.get("resources")
    if (
        not isinstance(resources, Mapping)
        or resources.get("manifestDigest") != state.resource_manifest_digest
    ):
        raise PiRestoreStateUnavailable(
            "Pi resource manifest does not match the durable session state",
            reason_code="resource_manifest_mismatch",
        )
    if (
        state.model is None
        or state.workspace_id is None
        or state.approval_policy_version is None
    ):
        raise PiRestoreStateUnavailable("durable Pi adapter facts are incomplete")
    if facts.get("workspace") != {"workspaceId": state.workspace_id} or facts.get(
        "approval"
    ) != {"policyVersion": state.approval_policy_version}:
        raise PiRestoreStateUnavailable(
            "Pi Workspace or approval facts do not match the durable session state",
            reason_code="resource_manifest_mismatch",
        )
    # The model/thinking transition is part of the verified durable state.  The
    # resource roots and manifest bytes are rebuilt from the current Python
    # authority above and are never taken from the Worker state.
    facts["model"] = thaw_json(state.model)
    facts["workspace"] = {"workspaceId": state.workspace_id}
    facts["approval"] = {"policyVersion": state.approval_policy_version}
    return facts


class PiRuntimeProvider:
    """Durable Python control plane for explicit Pi Build sessions."""

    def __init__(
        self,
        *,
        registry: WorkerRegistry,
        repository: AgentRuntimeRepository,
        session_repository: AgentSessionRepository | None = None,
        tool_bridge_factory: Callable[[Mapping[str, Any]], PiToolBridge] | None = None,
        event_broadcast: Callable[[str], Any] | None = None,
        max_pending_queue_entries: int = 64,
        trusted_platform_root: str | os.PathLike[str] | None = None,
        recovery_coordinator: PiRecoveryCoordinator | None = None,
        recovery_timeout_seconds: float = 30.0,
    ) -> None:
        self.registry = registry
        self.repository = repository
        self.session_repository = session_repository or AgentSessionRepository(
            repository.db_path
        )
        self._tool_bridge_factory = tool_bridge_factory
        self._event_broadcast = event_broadcast
        # This is process construction authority only.  It is intentionally
        # never read from persisted session metadata or caller payloads.
        self._trusted_platform_root = (
            trusted_platform_root
            if trusted_platform_root is not None
            else default_platform_resource_root()
        )
        self._interventions = PiInterventionService(
            repository,
            max_pending=max_pending_queue_entries,
        )
        self._bridges: dict[str, PiToolBridge] = {}
        self._turns: dict[str, PiTurnHandle] = {}
        self._completion_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._approval_resume = PiApprovalResumeCoordinator(
            repository, self.session_repository
        )
        self._recovery = recovery_coordinator or PiRecoveryCoordinator(
            repository,
            self.session_repository,
            timeout_seconds=recovery_timeout_seconds,
        )
        self._recovery_timeout_tasks: dict[str, asyncio.Task[None]] = {}

    def bootstrap_session_host(self) -> str:
        """Return the process-authoritative host selected for new Pi workers."""

        return _session_host()

    def _session(self, session_id: str) -> dict[str, Any]:
        session = self.session_repository.get_session(session_id)
        if not isinstance(session, dict):
            raise PiRuntimeSelectionError("Pi session was not found")
        metadata = (
            session.get("metadata")
            if isinstance(session.get("metadata"), Mapping)
            else {}
        )
        try:
            provider = resolve_runtime_provider(metadata)
        except ValueError as exc:
            raise PiRuntimeSelectionError(
                "session runtime provider is invalid"
            ) from exc
        if provider != "pi" or str(session.get("agent_id") or "build") != "build":
            raise PiRuntimeSelectionError("session is not an explicit Pi Build session")
        if str(metadata.get("task_mode") or "build").strip().lower() != "build":
            raise PiRuntimeSelectionError("Pi runtime supports Build sessions only")
        return session

    def _worker(self, session: Mapping[str, Any]):
        metadata = session.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        requested = str(metadata.get("pi_runtime_instance_id") or "").strip()
        try:
            return (
                self.registry.require(requested)
                if requested
                else self.registry.require_any()
            )
        except WorkerNotReadyError as exc:
            raise PiRuntimeUnavailable("Pi worker is not ready") from exc

    def _bridge(self, session: Mapping[str, Any]) -> PiToolBridge:
        session_id = str(session.get("id") or session.get("session_id") or "")
        bridge = self._bridges.get(session_id)
        if bridge is None:
            if self._tool_bridge_factory is not None:
                bridge = self._tool_bridge_factory(session)
            else:
                bridge = PiToolBridge.for_session(
                    session, runtime_repository=self.repository
                )
        self._bridges[session_id] = bridge
        return bridge

    def _publish_committed(self, session_id: str) -> None:
        if self._event_broadcast is None:
            return
        with suppress(Exception):
            self._event_broadcast(session_id)
        # Fan-out failure leaves the committed row for the normal outbox retry
        # path; it must never retry the provider turn.

    def _send_model_grant(self, session: Mapping[str, Any], instance_id: str) -> None:
        """Push the session-scoped provider credential to the worker.

        Transport-only frame: never journaled, never replayed from the
        outbox, and idempotent from the worker's perspective (a re-sent
        grant simply replaces the in-memory entry).
        """

        grant = _assemble_model_grant(session)
        frame = ModelGrantFrame(
            frame_id=_new_id("pi-grant"),
            correlation_id=f"grant-{grant.session_id}",
            session_id=grant.session_id,
            operation_id=f"grant-{grant.session_id}",
            sequence=0,
            sent_at=datetime.now(UTC),
            payload=ModelGrantPayload(grant=grant),
        )
        self.registry.enqueue_outbound(instance_id, frame)

    async def start_turn(
        self,
        session_id: str,
        prompt_text: str,
        *,
        system_prompt: str | None = None,
        wait: bool = False,
    ) -> PiTurnHandle | dict[str, Any]:
        """Accept and send one Pi turn; the journal write precedes transport."""

        session = self._session(session_id)
        session_host = _session_host()
        adapter_marker, durable_adapter_marker = _adapter_markers(
            session,
            session_host,
            trusted_platform_root=self._trusted_platform_root,
        )
        worker = self._worker(session)
        bridge = self._bridge(session)
        now = datetime.now(UTC)
        operation_id = _new_id("pi-op")
        turn_id = _new_id("pi-turn")
        frame_id = _new_id("pi-start")
        idempotency_key = _new_id("pi-start-key")
        model_fact = adapter_marker[_PI_RUNTIME_ADAPTER_FACTS_KEY]["model"]
        memory = select_memory_snapshot(
            session,
            prompt_text,
            turn_id=turn_id,
            context_window=int(model_fact["contextWindow"]),
            max_output_tokens=int(model_fact["maxTokens"]),
        )
        adapter_marker[_PI_RUNTIME_ADAPTER_FACTS_KEY]["memory"] = memory
        durable_adapter_marker[_PI_RUNTIME_ADAPTER_FACTS_KEY][
            "memory"
        ] = memory_summary(memory)
        turn = TurnRequest(
            operation_id=operation_id,
            turn_id=turn_id,
            session_id=session_id,
            prompt_text=prompt_text,
            idempotency_key=idempotency_key,
            sequence=0,
            requested_at=now,
            model_ref="server-authoritative-model",
            # Keep the Pi system prompt server-owned.  A caller-provided
            # prompt must not smuggle host paths or control metadata into the
            # utility worker's turn image.
            system_prompt=PI_BUILD_PROMPT,
            tools=tuple(
                [*bridge.schemas, adapter_marker]
                if session_host == "coding-agent"
                else bridge.schemas
            ),
        )
        durable_turn = turn.model_copy(
            update={
                "tools": tuple(
                    [*bridge.schemas, durable_adapter_marker]
                    if session_host == "coding-agent"
                    else bridge.schemas
                )
            }
        )
        start = StartTurnFrame(
            frame_id=frame_id,
            correlation_id=turn_id,
            session_id=session_id,
            operation_id=operation_id,
            sequence=0,
            sent_at=now,
            payload={"turn": turn},
        )
        binding_id = f"binding-{session_id}"
        self.repository.bind_runtime(
            session_id=session_id,
            binding_id=binding_id,
            runtime_version=worker.identity.runtime_version,
            instance_id=worker.identity.instance_id,
            process_binding_id=worker.identity.process_binding_id,
            capabilities=worker.capabilities.model_dump(mode="json"),
        )
        public_event = {
            "event_type": "conversation.user.recorded.v1",
            "message": "User request",
            "payload": {
                "message_id": f"pi-user-{turn_id}",
                "turn_id": turn_id,
                "text": _safe_public(prompt_text),
            },
        }
        handle = PiTurnHandle(
            session_id=session_id,
            operation_id=operation_id,
            turn_id=turn_id,
            runtime_instance_id=worker.identity.instance_id,
            tools=tuple(bridge.schemas),
            session_host=session_host,
        )
        completion_future = asyncio.get_running_loop().create_future()
        # Register correlation before the first transport byte can be
        # delivered.  This closes the API/worker fast-completion race.
        self._turns[session_id] = handle
        self._completion_futures[turn_id] = completion_future
        try:
            self.repository.accept_command(
                session_id=session_id,
                frame_id=frame_id,
                operation_id=operation_id,
                idempotency_key=idempotency_key,
                operation_type=FrameType.RUNTIME_START_TURN.value,
                payload={"turn": durable_turn},
                session_status="running",
                public_event=public_event,
                memory_snapshot=memory,
            )
            self._publish_committed(session_id)
            # The grant must precede the first turn frame on the same ordered
            # transport so the native model runtime can be built at initialize.
            if session_host == "coding-agent":
                self._send_model_grant(session, worker.identity.instance_id)
            # ``send_command`` verifies the exact committed journal/operation
            # fact again immediately before queueing the frame.
            self.registry.send_command(worker.identity.instance_id, start)
        except Exception as exc:  # noqa: BLE001 - explicit Pi never falls back
            self._turns.pop(session_id, None)
            if not completion_future.done():
                completion_future.set_result(
                    {
                        "turn_id": turn_id,
                        "status": "failed",
                        "detail": "worker_unavailable",
                    }
                )
            self._record_transport_failure(
                session_id=session_id,
                operation_id=operation_id,
                turn_id=turn_id,
                reason="Pi worker is unavailable",
            )
            if isinstance(exc, PiRuntimeError):
                raise
            raise PiRuntimeUnavailable("Pi worker is unavailable") from exc

        if wait:
            return await self.wait_for_turn(handle)
        return handle

    def _memory_for_turn(
        self, session: Mapping[str, Any], turn_id: str | None
    ) -> dict[str, Any] | None:
        """Recover the admitted image, not a new search or caller metadata."""
        if not turn_id:
            return None
        session_id, owner, workspace = memory_scope(session)
        marker = None
        for event in self.repository.list_journal(session_id):
            payload = event.get("payload", {})
            turn = payload.get("payload", {}).get("turn", {})
            if (
                event.get("event_type") == "runtime.command.accepted"
                and turn.get("turn_id") == turn_id
            ):
                facts = _adapter_facts_from_tools(turn.get("tools"))
                marker = facts.get("memory") if facts is not None else None
                break
        # Pre-F admitted commands have no memory; never manufacture it later.
        if marker is None:
            if self.repository.get_memory_snapshot(session_id, turn_id) is not None:
                raise PiRestoreStateUnavailable(
                    "Pi memory snapshot marker is unavailable",
                    reason_code="memory_snapshot_mismatch",
                )
            return None
        try:
            snapshot = self.repository.get_memory_snapshot(session_id, turn_id)
            if (
                snapshot is None
                or memory_summary(snapshot) != marker
                or snapshot["ownerId"] != owner
                or snapshot["workspaceId"] != workspace
            ):
                raise MemoryContextError("memory_snapshot_mismatch")
        except (MemoryContextError, ValueError) as exc:
            raise PiRestoreStateUnavailable(
                "Pi memory snapshot is unavailable",
                reason_code="memory_snapshot_mismatch",
            ) from exc
        return snapshot

    def _restore_frame_memory(
        self, frame: RuntimeFrame, session: Mapping[str, Any], turn_id: str
    ) -> RuntimeFrame:
        memory = self._memory_for_turn(session, turn_id)
        if memory is None:
            return frame
        payload = thaw_json(frame.payload.model_dump(mode="python"))
        facts = payload.get("adapter_facts")
        if isinstance(facts, dict):
            facts["memory"] = memory
        pending = payload.get("restore_state")
        if isinstance(pending, dict):
            for item in pending.get("tools", []):
                if _PI_RUNTIME_ADAPTER_FACTS_KEY in item:
                    item[_PI_RUNTIME_ADAPTER_FACTS_KEY]["memory"] = memory
        return type(frame).model_validate(
            {**frame.model_dump(mode="python"), "payload": payload}
        )

    async def wait_for_turn(
        self, handle: PiTurnHandle, *, timeout: float = 300.0
    ) -> dict[str, Any]:
        future = self._completion_futures.get(handle.turn_id)
        if future is None:
            future = asyncio.get_running_loop().create_future()
            self._completion_futures[handle.turn_id] = future
        try:
            return await asyncio.wait_for(
                asyncio.shield(future), timeout=max(1.0, timeout)
            )
        finally:
            if future.done():
                self._completion_futures.pop(handle.turn_id, None)

    async def run_turn(
        self, session_id: str, prompt_text: str, *, timeout: float = 300.0
    ) -> dict[str, Any]:
        handle = await self.start_turn(session_id, prompt_text)
        assert isinstance(handle, PiTurnHandle)
        return await self.wait_for_turn(handle, timeout=timeout)

    def prepare_restart_recovery(self, session_id: str) -> dict[str, Any]:
        """Reconcile startup facts without requiring a live Worker yet."""

        return self._recovery.prepare_startup(session_id).as_dict()

    async def recover_for_worker(
        self,
        runtime_instance_id: str,
        *,
        timeout: float | None = None,
    ) -> dict[str, int]:
        """Claim and send committed Pi restores for a newly connected Worker.

        The coordinator performs all SQLite writes first.  A duplicate
        operation is deliberately not sent again: the deterministic frame is
        either already delivered or its previous delivery failed closed and
        must not be guessed at by replaying a potentially mutating turn.
        """

        registration = self.registry.require(runtime_instance_id)
        host = _session_host()

        def restore_state_transform(session_id: str, restore_state: Any) -> Any:
            session = self._session(session_id)
            self._memory_for_turn(session, restore_state.turn_id)
            return _restore_state_for_host(
                session,
                restore_state,
                host,
                trusted_platform_root=self._trusted_platform_root,
            )

        def restore_adapter_facts(
            session_id: str, state: PlatformSessionState
        ) -> Mapping[str, Any]:
            session = self._session(session_id)
            facts = _restore_adapter_facts_for_state(
                session,
                state,
                trusted_platform_root=self._trusted_platform_root,
            )
            memory = self._memory_for_turn(session, state.turn_id)
            if memory is not None:
                facts["memory"] = memory
            return facts

        dispatches = self._recovery.prepare_for_worker(
            registration,
            restore_state_transform=restore_state_transform
            if host == "coding-agent"
            else None,
            restore_adapter_facts=restore_adapter_facts
            if host == "coding-agent"
            else None,
            timeout_seconds=timeout,
        )
        summary = dict(self._recovery.last_summary)
        summary.setdefault("sent", 0)
        summary.setdefault("duplicate", 0)
        summary.setdefault("delivery_failed", 0)
        for dispatch in dispatches:
            self._install_recovery_handle(dispatch, registration.identity.instance_id)
            if dispatch.duplicate:
                summary["duplicate"] += 1
                continue
            try:
                if host == "coding-agent":
                    self._send_model_grant(
                        self._session(dispatch.session_id), runtime_instance_id
                    )
                # WorkerRegistry verifies the exact committed runtime.restore
                # operation immediately before putting the frame on the wire.
                self.registry.send_command(
                    runtime_instance_id,
                    self._restore_frame_memory(
                        dispatch.frame,
                        self._session(dispatch.session_id),
                        dispatch.turn_id,
                    ),
                )
            except Exception:  # noqa: BLE001 - explicit Pi fails closed
                self._recovery.mark_manual_review(
                    dispatch.session_id,
                    "restore_delivery_failed",
                    operation_id=dispatch.operation_id,
                )
                self._turns.pop(dispatch.session_id, None)
                summary["delivery_failed"] += 1
                summary["manual_review"] = summary.get("manual_review", 0) + 1
                continue
            summary["sent"] += 1
            self._schedule_recovery_timeout(dispatch)
        return summary

    def _install_recovery_handle(
        self, dispatch: PiRecoveryDispatch, runtime_instance_id: str
    ) -> None:
        session = self._session(dispatch.session_id)
        session_host = _session_host()
        handle = PiTurnHandle(
            session_id=dispatch.session_id,
            operation_id=str(dispatch.decision.operation_id or ""),
            turn_id=dispatch.turn_id,
            runtime_instance_id=runtime_instance_id,
            tools=tuple(self._bridge(session).schemas),
            session_host=session_host,
        )
        current = self._turns.get(dispatch.session_id)
        if current is not None and current != handle:
            raise RuntimeIdentityConflict("Pi recovery handle correlation conflict")
        self._turns[dispatch.session_id] = handle
        self._completion_futures.setdefault(
            dispatch.turn_id,
            asyncio.get_running_loop().create_future(),
        )

    def _schedule_recovery_timeout(self, dispatch: PiRecoveryDispatch) -> None:
        timeout = dispatch.timeout_seconds
        if timeout is None or timeout <= 0:
            return
        prior = self._recovery_timeout_tasks.pop(dispatch.session_id, None)
        if prior is not None and not prior.done():
            prior.cancel()

        async def wait_for_progress() -> None:
            try:
                await asyncio.sleep(timeout)
                session = self.session_repository.get_session(dispatch.session_id)
                metadata = (
                    session.get("metadata") if isinstance(session, Mapping) else {}
                )
                recovery = (
                    metadata.get("pi_recovery") if isinstance(metadata, Mapping) else {}
                )
                if (
                    not isinstance(recovery, Mapping)
                    or recovery.get("state") != "restore_committed"
                ):
                    return
                self._recovery.mark_timeout(
                    dispatch.session_id,
                    operation_id=dispatch.operation_id,
                )
                future = self._completion_futures.get(dispatch.turn_id)
                if future is not None and not future.done():
                    future.set_result(
                        {
                            "turn_id": dispatch.turn_id,
                            "status": "failed",
                            "detail": "recovery_timeout",
                        }
                    )
                self._turns.pop(dispatch.session_id, None)
            except asyncio.CancelledError:
                raise
            finally:
                current = self._recovery_timeout_tasks.get(dispatch.session_id)
                if current is asyncio.current_task():
                    self._recovery_timeout_tasks.pop(dispatch.session_id, None)

        self._recovery_timeout_tasks[dispatch.session_id] = asyncio.create_task(
            wait_for_progress()
        )

    def _cancel_recovery_timeout(self, session_id: str) -> None:
        task = self._recovery_timeout_tasks.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _durable_turn_identity(self, session_id: str) -> tuple[str, str]:
        """Find the one committed non-terminal Pi turn without trusting caller data."""

        handle = self._turns.get(session_id)
        if handle is not None:
            return handle.operation_id, handle.turn_id
        start: tuple[str, str] | None = None
        terminal_operations: set[str] = set()
        cancelled_targets: set[str] = set()
        for event in self.repository.list_journal(session_id):
            event_type = str(event.get("event_type") or "")
            operation_id = str(event.get("operation_id") or "")
            if event_type in {"turn.completed", "turn.failed"}:
                terminal_operations.add(operation_id)
            if event_type == "runtime.cancellation.applied":
                payload = event.get("payload")
                if isinstance(payload, Mapping):
                    target = str(payload.get("target_operation_id") or "")
                    if target:
                        cancelled_targets.add(target)
            if event_type != "runtime.command.accepted":
                continue
            payload = event.get("payload")
            if (
                not isinstance(payload, Mapping)
                or payload.get("operation_type") != FrameType.RUNTIME_START_TURN.value
            ):
                continue
            command = payload.get("payload")
            turn = command.get("turn") if isinstance(command, Mapping) else None
            if not isinstance(turn, Mapping):
                continue
            turn_id = str(turn.get("turn_id") or "")
            turn_session_id = str(turn.get("session_id") or "")
            if turn_id and turn_session_id == session_id:
                start = (operation_id, turn_id)
        if (
            start is None
            or start[0] in terminal_operations
            or start[0] in cancelled_targets
        ):
            raise PiRuntimeSelectionError("Pi session has no active turn")
        return start

    def _active_turn_handle(self, session_id: str) -> PiTurnHandle:
        session = self._session(session_id)
        status = str(session.get("status") or "idle")
        if status not in {"running", "waiting_approval"}:
            raise PiRuntimeSelectionError("Pi session has no active turn")
        operation_id, turn_id = self._durable_turn_identity(session_id)
        handle = self._turns.get(session_id)
        if handle is not None:
            if handle.operation_id != operation_id or handle.turn_id != turn_id:
                raise RuntimeIdentityConflict("Pi active turn correlation conflict")
            return handle
        worker = self._worker(session)
        return self._ensure_handle(
            session_id=session_id,
            operation_id=operation_id,
            turn_id=turn_id,
            runtime_instance_id=worker.identity.instance_id,
        )

    async def _enqueue_intervention(
        self,
        session_id: str,
        text: str,
        *,
        kind: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        handle = self._active_turn_handle(session_id)
        row = self._interventions.enqueue(
            session_id=session_id,
            turn_id=handle.turn_id,
            text=text,
            kind=kind,  # type: ignore[arg-type]
            idempotency_key=idempotency_key,
        )
        row_payload = row.get("payload")
        persisted_turn_id = (
            str(row_payload.get("turn_id") or "")
            if isinstance(row_payload, Mapping)
            else ""
        )
        if persisted_turn_id != handle.turn_id:
            raise RuntimeIdentityConflict("Pi intervention turn correlation conflict")
        # A consumed/cancelled durable row is a replay result, not a new
        # worker command.  Accepted rows may be resent after API reconnect.
        if str(row.get("state") or "") != "accepted":
            return row
        try:
            worker = self._worker(self._session(session_id))
            frame = self._interventions.frame_for(row)
            self.registry.send_command(worker.identity.instance_id, frame)
        except PiRuntimeError:
            raise
        except (
            Exception
        ) as exc:  # noqa: BLE001 - durable acceptance remains authoritative
            raise PiRuntimeUnavailable("Pi worker is unavailable") from exc
        return row

    async def enqueue_steering(
        self,
        session_id: str,
        text: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._enqueue_intervention(
            session_id,
            text,
            kind="steering",
            idempotency_key=idempotency_key,
        )

    async def enqueue_followup(
        self,
        session_id: str,
        text: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._enqueue_intervention(
            session_id,
            text,
            kind="followup",
            idempotency_key=idempotency_key,
        )

    async def replay_pending_interventions(self, runtime_instance_id: str) -> int:
        """Replay committed, unconsumed interventions after transport reconnect.

        All rows are validated before the first frame is queued so corrupt or
        stale persisted correlation fails closed instead of partially replaying
        a batch.
        """

        registration = self.registry.require(runtime_instance_id)
        frames: list[RuntimeFrame] = []
        for row in self.repository.list_accepted_interventions_for_runtime(
            runtime_instance_id
        ):
            session_id = str(row.get("session_id") or "")
            handle = self._active_turn_handle(session_id)
            row_payload = row.get("payload")
            persisted_turn_id = (
                str(row_payload.get("turn_id") or "")
                if isinstance(row_payload, Mapping)
                else ""
            )
            if (
                handle.runtime_instance_id != runtime_instance_id
                or persisted_turn_id != handle.turn_id
            ):
                raise RuntimeIdentityConflict(
                    "Pi intervention reconnect correlation conflict"
                )
            frames.append(self._interventions.frame_for(row))
        for frame in frames:
            self.registry.send_command(registration.identity.instance_id, frame)
        return len(frames)

    async def cancel_turn(
        self,
        session_id: str,
        *,
        reason: CancelReason = CancelReason.USER,
    ) -> dict[str, Any]:
        session = self._session(session_id)
        if str(session.get("status") or "") == "interrupted":
            for event in reversed(self.repository.list_journal(session_id)):
                if event.get("event_type") != "runtime.cancellation.applied":
                    continue
                payload_value = event.get("payload")
                payload: Mapping[str, Any] = (
                    payload_value if isinstance(payload_value, Mapping) else {}
                )
                return {
                    "session_id": session_id,
                    "turn_id": payload.get("turn_id"),
                    "status": "interrupted",
                    "detail": "cancelled",
                }
        if str(session.get("status") or "") not in {"running", "waiting_approval"}:
            raise PiRuntimeSelectionError("Pi session has no active turn")
        target_operation_id, target_turn_id = self._durable_turn_identity(session_id)
        digest = hashlib.sha256(
            f"{session_id}:{target_operation_id}:{reason.value}".encode()
        ).hexdigest()
        operation_id = f"pi-cancel-op-{digest}"
        frame_id = f"pi-cancel-{digest}"
        idempotency_key = f"pi-cancel:{digest}"
        now = datetime.now(UTC)
        cancel = CancellationRequest(
            operation_id=operation_id,
            session_id=session_id,
            target_operation_id=target_operation_id,
            reason=reason,
            idempotency_key=idempotency_key,
            requested_at=now,
        )
        frame = CancelFrame(
            frame_id=frame_id,
            correlation_id=target_turn_id,
            session_id=session_id,
            operation_id=operation_id,
            sequence=0,
            sent_at=now,
            payload={"cancel": cancel},
        )
        write = self.repository.cancel_turn(
            session_id=session_id,
            frame_id=frame_id,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            payload={"cancel": cancel},
            target_operation_id=target_operation_id,
            target_turn_id=target_turn_id,
            public_event={
                "event_type": "turn.failed",
                "message": "Pi turn cancelled",
                "payload": {
                    "turn_id": target_turn_id,
                    "status": "interrupted",
                    "reason": "cancelled",
                },
            },
        )
        self._publish_committed(session_id)
        self._turns.pop(session_id, None)
        future = self._completion_futures.get(target_turn_id)
        if future is not None and not future.done():
            future.set_result(
                {
                    "turn_id": target_turn_id,
                    "status": "interrupted",
                    "detail": "cancelled",
                    "journal_sequence": write.journal["sequence"],
                }
            )
        try:
            worker = self._worker(session)
            self.registry.send_command(worker.identity.instance_id, frame)
        except Exception as exc:  # noqa: BLE001 - durable interruption already exists
            raise PiRuntimeUnavailable("Pi worker is unavailable") from exc
        return {
            "session_id": session_id,
            "turn_id": target_turn_id,
            "status": "interrupted",
            "detail": "cancelled",
        }

    def _settled_session(self, session_id: str) -> dict[str, Any]:
        """Fail-closed gate for session-tree maintenance commands.

        Branch and compaction mutate the live worker-side SDK session, so the
        session must exist, must have durable runtime engagement (at least one
        committed turn), and must not have a turn in flight.  The native Pi
        tree navigation rejects streaming sessions and platform cancellation
        teardown leaves no live session to mutate.
        """

        session = self._session(session_id)
        status = str(session.get("status") or "idle")
        if status in {"running", "waiting_approval"}:
            raise PiRuntimeSelectionError("Pi session has an active turn")
        if status == "interrupted":
            raise PiRuntimeSelectionError("Pi session turn state is interrupted")
        for event in self.repository.list_journal(session_id):
            if event.get("event_type") != "runtime.command.accepted":
                continue
            payload = event.get("payload")
            if (
                isinstance(payload, Mapping)
                and payload.get("operation_type") == FrameType.RUNTIME_START_TURN.value
            ):
                return session
        raise PiRuntimeSelectionError("Pi session has no active turn")

    @staticmethod
    def _tree_target_id(value: str) -> str:
        target = str(value).strip()
        if not target or len(target) > 200:
            raise PiRuntimeSelectionError("Pi tree target_id is invalid")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in target):
            raise PiRuntimeSelectionError(
                "Pi tree target_id contains control characters"
            )
        return target

    @staticmethod
    def _maintenance_instructions(value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value)
        if not text.strip():
            raise PiRuntimeSelectionError("Pi custom instructions must be non-empty")
        if any(
            (ord(char) < 0x20 and char not in "\t\n\r") or ord(char) == 0x7F
            for char in text
        ):
            raise PiRuntimeSelectionError(
                "Pi custom instructions contain control characters"
            )
        return text

    async def _issue_session_maintenance(
        self,
        session: Mapping[str, Any],
        *,
        session_id: str,
        frame: RuntimeFrame,
        command: NavigateTreeCommand | CompactionCommand,
        payload_key: str,
        public_event: Mapping[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        # Resolve the worker before the durable write so an unschedulable
        # runtime fails closed without a dangling accepted command.
        worker = self._worker(session)
        # The durable identity of an idempotent branch/compaction command is its
        # intent (target, summarize, instructions, idempotency key), not the
        # wall-clock ``requested_at``.  Strip the volatile timestamp from the
        # digested/stored payload so a replay matches the original digest; the
        # frame sent to the worker still carries the real timestamp.
        command_value = command.model_dump(mode="json")
        command_value.pop("requested_at", None)
        write = self.repository.accept_command(
            session_id=session_id,
            frame_id=frame.frame_id,
            operation_id=frame.operation_id,
            idempotency_key=command.idempotency_key,
            operation_type=frame.type.value,
            payload={payload_key: command_value},
            public_event=public_event,
        )
        if not write.duplicate:
            self._publish_committed(session_id)
        # The committed fact is authoritative.  Like accepted interventions,
        # the frame may be resent on idempotent replay: the worker-side
        # operations are replay-safe (tree navigation to the same target is a
        # no-op and a repeated compaction is rejected by the SDK), so a crash
        # between commit and send never loses the command.
        try:
            self.registry.send_command(worker.identity.instance_id, frame)
        except PiRuntimeError:
            raise
        except (
            Exception
        ) as exc:  # noqa: BLE001 - durable acceptance remains authoritative
            raise PiRuntimeUnavailable("Pi worker is unavailable") from exc
        if write.duplicate:
            return {**result, "duplicate": True}
        return result

    async def branch_session(
        self,
        session_id: str,
        target_id: str,
        *,
        summarize: bool = False,
        custom_instructions: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Navigate the live Pi session tree to ``target_id`` and open a branch."""

        session = self._settled_session(session_id)
        target = self._tree_target_id(target_id)
        instructions = self._maintenance_instructions(custom_instructions)
        key = str(idempotency_key or uuid.uuid4().hex).strip()
        if not key:
            raise PiRuntimeSelectionError("Pi branch idempotency key is required")
        digest = hashlib.sha256(
            f"{session_id}\x00{FrameType.RUNTIME_NAVIGATE_TREE.value}\x00{key}".encode()
        ).hexdigest()
        operation_id = f"pi-branch-op-{digest}"
        frame_id = f"pi-branch-{digest}"
        command_id = f"pi-branch-cmd-{digest}"
        now = datetime.now(UTC)
        command = NavigateTreeCommand(
            command_id=command_id,
            operation_id=operation_id,
            session_id=session_id,
            target_id=target,
            summarize=bool(summarize),
            custom_instructions=instructions,
            idempotency_key=key,
            requested_at=now,
        )
        frame = NavigateTreeFrame(
            frame_id=frame_id,
            correlation_id=command_id,
            session_id=session_id,
            operation_id=operation_id,
            sequence=0,
            sent_at=now,
            payload=NavigateTreePayload(navigate=command),
        )
        result = {
            "session_id": session_id,
            "operation_id": operation_id,
            "command_id": command_id,
            "target_id": target,
            "summarize": bool(summarize),
            "status": "accepted",
            "detail": "branch",
        }
        return await self._issue_session_maintenance(
            session,
            session_id=session_id,
            frame=frame,
            command=command,
            payload_key="navigate",
            public_event={
                "event_type": "session.branch",
                "message": "Pi session branch requested",
                "payload": {
                    "operation_id": operation_id,
                    "target_id": target,
                    "summarize": bool(summarize),
                },
            },
            result=result,
        )

    async def compact_session(
        self,
        session_id: str,
        *,
        custom_instructions: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Compact the live Pi session context into a new authoritative snapshot."""

        session = self._settled_session(session_id)
        instructions = self._maintenance_instructions(custom_instructions)
        key = str(idempotency_key or uuid.uuid4().hex).strip()
        if not key:
            raise PiRuntimeSelectionError("Pi compaction idempotency key is required")
        digest = hashlib.sha256(
            f"{session_id}\x00{FrameType.RUNTIME_COMPACT.value}\x00{key}".encode()
        ).hexdigest()
        operation_id = f"pi-compact-op-{digest}"
        frame_id = f"pi-compact-{digest}"
        command_id = f"pi-compact-cmd-{digest}"
        now = datetime.now(UTC)
        command = CompactionCommand(
            command_id=command_id,
            operation_id=operation_id,
            session_id=session_id,
            custom_instructions=instructions,
            idempotency_key=key,
            requested_at=now,
        )
        frame = CompactFrame(
            frame_id=frame_id,
            correlation_id=command_id,
            session_id=session_id,
            operation_id=operation_id,
            sequence=0,
            sent_at=now,
            payload=CompactPayload(compact=command),
        )
        result = {
            "session_id": session_id,
            "operation_id": operation_id,
            "command_id": command_id,
            "status": "accepted",
            "detail": "compaction",
        }
        return await self._issue_session_maintenance(
            session,
            session_id=session_id,
            frame=frame,
            command=command,
            payload_key="compact",
            public_event={
                "event_type": "session.compaction",
                "message": "Pi session compaction requested",
                "payload": {"operation_id": operation_id},
            },
            result=result,
        )

    async def handle_frame(
        self, frame: RuntimeFrame, *, runtime_instance_id: str
    ) -> None:
        """Handle an authenticated worker frame after registry validation."""

        if frame.type is FrameType.TOOL_INVOKE:
            await self._handle_tool_invoke(
                frame, runtime_instance_id=runtime_instance_id
            )
            return
        if frame.type in {FrameType.QUEUE_ACCEPTED, FrameType.QUEUE_CONSUMED}:
            await self._handle_queue_lifecycle(
                frame, runtime_instance_id=runtime_instance_id
            )
            return
        if frame.type is FrameType.RUNTIME_SNAPSHOT_CANDIDATE:
            await self._handle_snapshot_candidate(
                frame, runtime_instance_id=runtime_instance_id
            )
            return
        if frame.type is FrameType.RUNTIME_SESSION_STATE:
            await self._handle_session_state(
                frame, runtime_instance_id=runtime_instance_id
            )
            return
        if frame.type in _LIFECYCLE_TYPES:
            await self._handle_lifecycle(frame, runtime_instance_id=runtime_instance_id)
            return

    async def _handle_snapshot_candidate(
        self,
        frame: RuntimeFrame,
        *,
        runtime_instance_id: str,
    ) -> None:
        if not isinstance(frame, SnapshotCandidateFrame):
            raise PiRuntimeError("invalid Pi snapshot candidate frame")
        candidate = frame.payload.snapshot
        handle = self._ensure_handle(
            session_id=frame.session_id,
            operation_id=candidate.operation_id,
            turn_id=None,
            runtime_instance_id=runtime_instance_id,
        )
        if (
            candidate.session_id != handle.session_id
            or candidate.operation_id != handle.operation_id
        ):
            raise RuntimeIdentityConflict("Pi snapshot candidate correlation conflict")
        self.repository.append_runtime_event(
            session_id=frame.session_id,
            frame_id=frame.frame_id,
            operation_id=frame.operation_id,
            event_type="runtime.snapshot.candidate",
            payload={
                "snapshot_id": candidate.snapshot_id,
                "sequence": candidate.sequence,
                "state_digest": candidate.state_digest,
                "created_at": candidate.created_at.isoformat(),
                "runtime": "pi",
            },
        )
        self._publish_committed(frame.session_id)

    async def _handle_session_state(
        self,
        frame: RuntimeFrame,
        *,
        runtime_instance_id: str,
    ) -> None:
        if not isinstance(frame, SessionStateFrame):
            raise PiRuntimeError("invalid Pi session-state frame")
        event = frame.payload.session_state
        handle = self._ensure_handle(
            session_id=frame.session_id,
            operation_id=event.operation_id,
            turn_id=event.state.turn_id,
            runtime_instance_id=runtime_instance_id,
        )
        if (
            event.session_id != handle.session_id
            or event.operation_id != handle.operation_id
            or event.state.session_id != handle.session_id
            or event.state.operation_id != handle.operation_id
        ):
            raise RuntimeIdentityConflict("Pi session-state correlation conflict")
        if not verify_platform_session_state_digest(event.state, event.state_digest):
            raise PiRuntimeError("Pi session-state digest mismatch")
        self.repository.record_pi_session_state(
            session_id=frame.session_id,
            frame_id=frame.frame_id,
            operation_id=frame.operation_id,
            phase=event.phase,
            native_event=event.native_event,
            state=thaw_json(event.state.model_dump(mode="python")),
            state_digest=event.state_digest,
        )
        self._publish_committed(frame.session_id)

    async def handle_worker_disconnect(self, runtime_instance_id: str) -> None:
        """Reconcile transport loss without replaying an unsafe Pi turn."""

        for session_id, handle in list(self._turns.items()):
            if handle.runtime_instance_id != runtime_instance_id:
                continue
            future = self._completion_futures.get(handle.turn_id)
            if future is not None and future.done():
                self._turns.pop(session_id, None)
                self._cancel_recovery_timeout(session_id)
                continue
            if self._is_explicit_pi_session(session_id):
                session = self.session_repository.get_session(session_id) or {}
                status = str(session.get("status") or "")
                if status not in {
                    "completed",
                    "failed",
                    "needs_manual_review",
                    "interrupted",
                }:
                    metadata = session.get("metadata")
                    metadata = metadata if isinstance(metadata, Mapping) else {}
                    recovery = metadata.get("pi_recovery")
                    recovery = recovery if isinstance(recovery, Mapping) else {}
                    has_unknown_mutation = any(
                        item.get("turn_id") == handle.turn_id
                        and item.get("status") in {"running", "unknown"}
                        and str(item.get("canonical_tool_name") or "")
                        in PI_MUTATING_TOOL_NAMES
                        for item in self.repository.list_invocations(session_id)
                    )
                    if has_unknown_mutation:
                        self._record_unknown_mutation_outcomes(
                            session_id, handle.turn_id
                        )
                        self._recovery.mark_manual_review(
                            session_id,
                            "unknown_mutation_outcome",
                            operation_id=handle.operation_id,
                        )
                        if future is not None and not future.done():
                            future.set_result(
                                {
                                    "turn_id": handle.turn_id,
                                    "status": "failed",
                                    "detail": "unknown_mutation_outcome",
                                }
                            )
                    elif recovery.get("state") == "restore_committed":
                        # The restore operation was durably claimed and may
                        # already have crossed the Worker boundary.  A second
                        # Worker cannot safely receive it, so a disconnect
                        # before progress is a bounded fail-closed outcome.
                        self._recovery.mark_timeout(
                            session_id,
                            operation_id=handle.operation_id,
                        )
                        if future is not None and not future.done():
                            future.set_result(
                                {
                                    "turn_id": handle.turn_id,
                                    "status": "failed",
                                    "detail": "recovery_timeout",
                                }
                            )
                    else:
                        # Keep the explicit Pi turn recoverable.  The next
                        # compatible Worker will claim the deterministic
                        # restore operation before receiving queued steering or
                        # follow-up commands.
                        self._recovery.mark_wait_for_worker(session_id)
                self._cancel_recovery_timeout(session_id)
                self._turns.pop(session_id, None)
                continue
            pending = any(
                item.get("turn_id") == handle.turn_id
                and item.get("status") == "pending_approval"
                for item in self.repository.list_invocations(session_id)
            )
            if pending:
                # The durable approval and original assistant tool-call image
                # are the recovery authority.  A restarted worker will receive
                # runtime.restore before the exact stored result.
                continue
            try:
                self.repository.append_runtime_event(
                    session_id=session_id,
                    frame_id=_new_id("pi-disconnect"),
                    operation_id=handle.operation_id,
                    event_type="turn.failed",
                    payload={
                        "turn_id": handle.turn_id,
                        "detail": "Pi worker disconnected",
                        "runtime": "pi",
                    },
                    session_status="interrupted",
                    public_event={
                        "event_type": "turn.failed",
                        "message": "Pi turn interrupted",
                        "payload": {
                            "turn_id": handle.turn_id,
                            "status": "interrupted",
                            "reason": "worker_lost",
                        },
                    },
                )
                self._publish_committed(session_id)
                for invocation in self.repository.list_invocations(session_id):
                    if invocation.get("turn_id") != handle.turn_id:
                        continue
                    if invocation.get("status") in {"success", "error", "cancelled"}:
                        continue
                    is_unknown_mutation = (
                        invocation.get("status") == "running"
                        and str(invocation.get("canonical_tool_name") or "")
                        in PI_MUTATING_TOOL_NAMES
                    )
                    error_code = (
                        "unknown_mutation_outcome"
                        if is_unknown_mutation
                        else "worker_lost"
                    )
                    error_message = (
                        "tool outcome requires manual review"
                        if is_unknown_mutation
                        else "Pi worker disconnected"
                    )
                    if is_unknown_mutation:
                        self.repository.classify_and_record_recovery(
                            session_id=session_id,
                            frame_id=_new_id("pi-disconnect-recovery"),
                            operation_id=str(invocation["operation_id"]),
                            invocation_id=str(invocation["invocation_id"]),
                            invocation_kind="mutating",
                            invocation_outcome="unknown",
                            public_event={
                                "event_type": "runtime.recovery_classified",
                                "message": "Pi mutation outcome requires manual review",
                                "payload": {
                                    "invocation_id": str(invocation["invocation_id"]),
                                    "classification": "needs_manual_review",
                                    "auto_retry": False,
                                },
                            },
                        )
                    lost = CanonicalToolResult(
                        invocation_id=str(invocation["invocation_id"]),
                        tool_call_id=str(invocation["tool_call_id"]),
                        operation_id=str(invocation["operation_id"]),
                        session_id=session_id,
                        status="error",
                        error_code=error_code,
                        error_message=error_message,
                        completed_at=datetime.now(UTC),
                    )
                    self.repository.append_tool_result(
                        session_id=session_id,
                        frame_id=_new_id("pi-disconnect-tool"),
                        operation_id=str(invocation["operation_id"]),
                        result=lost.model_dump(mode="json"),
                        public_event={
                            "event_type": "tool.failed",
                            "message": "Pi tool failed",
                            "payload": {
                                "invocation_id": str(invocation["invocation_id"]),
                                "status": "error",
                                "error_code": error_code,
                            },
                        },
                    )
                    self._publish_committed(session_id)
            except Exception:
                # A committed terminal frame, if one raced the disconnect,
                # remains authoritative.  Never retry a provider stream here.
                pass
            if future is not None and not future.done():
                future.set_result(
                    {
                        "turn_id": handle.turn_id,
                        "status": "interrupted",
                        "detail": "worker_lost",
                    }
                )
            self._turns.pop(session_id, None)

    def _ensure_handle(
        self,
        *,
        session_id: str,
        operation_id: str,
        turn_id: str | None,
        runtime_instance_id: str,
    ) -> PiTurnHandle:
        handle = self._turns.get(session_id)
        if handle is not None:
            if (
                handle.runtime_instance_id != runtime_instance_id
                or handle.operation_id != operation_id
                or (turn_id is not None and handle.turn_id != turn_id)
            ):
                raise RuntimeIdentityConflict("Pi runtime correlation conflict")
            return handle

        # A restarted API process has no in-memory correlation maps.  Recover
        # only a committed start command from the Task 2 journal; an unknown
        # frame never creates a new session authority.
        session = self._session(session_id)
        session_host = _session_host()
        command_turn: Mapping[str, Any] | None = None
        for event in reversed(self.repository.list_journal(session_id)):
            if str(event.get("operation_id") or "") == operation_id and event.get(
                "event_type"
            ) in {"turn.completed", "turn.failed"}:
                raise RuntimeIdentityConflict("Pi turn is already terminal")
            if event.get("event_type") != "runtime.command.accepted":
                continue
            if str(event.get("operation_id") or "") != operation_id:
                continue
            event_payload = event.get("payload")
            command_payload = (
                event_payload.get("payload")
                if isinstance(event_payload, Mapping)
                else None
            )
            candidate = (
                command_payload.get("turn")
                if isinstance(command_payload, Mapping)
                else None
            )
            if isinstance(candidate, Mapping):
                command_turn = candidate
                break
        if command_turn is None:
            raise RuntimeIdentityConflict("Pi turn command is not durably known")
        self._memory_for_turn(session, str(command_turn.get("turn_id") or ""))
        persisted_host = _host_from_tools(command_turn.get("tools"))
        if session_host == "coding-agent" and persisted_host != session_host:
            raise RuntimeIdentityConflict("Pi session host correlation conflict")
        if session_host == "coding-agent":
            current_marker = _adapter_marker(
                session,
                session_host,
                trusted_platform_root=self._trusted_platform_root,
            )
            current_digest = _resource_manifest_digest_from_facts(
                current_marker.get(_PI_RUNTIME_ADAPTER_FACTS_KEY)
            )
            durable_digest = _resource_manifest_digest_from_facts(
                _adapter_facts_from_tools(command_turn.get("tools"))
            )
            if current_digest != durable_digest:
                raise RuntimeIdentityConflict(
                    "Pi resource manifest correlation conflict"
                )
        recovered_turn_id = str(command_turn.get("turn_id") or "").strip()
        recovered_session_id = str(command_turn.get("session_id") or "").strip()
        if (
            not recovered_turn_id
            or recovered_session_id != session_id
            or (turn_id is not None and recovered_turn_id != turn_id)
        ):
            raise RuntimeIdentityConflict("Pi turn command correlation conflict")
        bridge = self._bridge(session)
        handle = PiTurnHandle(
            session_id=session_id,
            operation_id=operation_id,
            turn_id=recovered_turn_id,
            runtime_instance_id=runtime_instance_id,
            tools=tuple(bridge.schemas),
            session_host=session_host,
        )
        self._turns[session_id] = handle
        self._completion_futures.setdefault(
            recovered_turn_id,
            asyncio.get_running_loop().create_future(),
        )
        return handle

    def _stored_tool_result(self, invocation_id: str) -> CanonicalToolResult | None:
        invocation = self.repository.get_invocation(invocation_id)
        if invocation is None or str(invocation.get("status") or "") not in {
            "success",
            "error",
            "cancelled",
        }:
            return None
        payload = invocation.get("payload")
        result = payload.get("result") if isinstance(payload, Mapping) else None
        if not isinstance(result, Mapping):
            # A rejected approval atomically marks the invocation cancelled
            # before the canonical rejection result is appended.  Treat that
            # narrow state as resumable so a retry can durably materialize the
            # same rejection without ever dispatching the mutation.
            if str(invocation.get("status") or "") == "cancelled":
                return None
            raise PiRuntimeError("durable Pi tool result is incomplete")
        try:
            return CanonicalToolResult.model_validate(result)
        except Exception as exc:  # noqa: BLE001 - fail closed on corrupt facts
            raise PiRuntimeError("durable Pi tool result is invalid") from exc

    def _enqueue_tool_result(
        self,
        *,
        runtime_instance_id: str,
        frame: RuntimeFrame,
        result: CanonicalToolResult,
        sequence: int,
    ) -> None:
        out_frame_id = _new_id("pi-tool-result")
        if result.status == "success":
            outbound: RuntimeFrame = ToolResultFrame(
                frame_id=out_frame_id,
                correlation_id=result.invocation_id,
                session_id=frame.session_id,
                operation_id=result.operation_id,
                sequence=sequence,
                sent_at=datetime.now(UTC),
                payload={"result": result},
            )
        else:
            outbound = ToolErrorFrame(
                frame_id=out_frame_id,
                correlation_id=result.invocation_id,
                session_id=frame.session_id,
                operation_id=result.operation_id,
                sequence=sequence,
                sent_at=datetime.now(UTC),
                payload={"result": result},
            )
        self.registry.enqueue_outbound(runtime_instance_id, outbound)

    async def _handle_lifecycle(
        self, frame: RuntimeFrame, *, runtime_instance_id: str
    ) -> None:
        if frame.type not in _LIFECYCLE_TYPES:
            return
        payload = frame.payload
        if isinstance(
            payload, AssistantTextDeltaPayload | AssistantMessageCompletedPayload
        ):
            self._ensure_handle(
                session_id=frame.session_id,
                operation_id=frame.operation_id,
                turn_id=payload.turn_id,
                runtime_instance_id=runtime_instance_id,
            )
            if isinstance(payload, AssistantTextDeltaPayload):
                public_type = "conversation.assistant.delta.v1"
                public_payload = {
                    "message_id": payload.message_id,
                    "turn_id": payload.turn_id,
                    "chunk_index": payload.chunk_index,
                    "text": payload.text,
                    "completed": False,
                }
                message = "Assistant response"
            else:
                public_type = "conversation.assistant.completed.v1"
                public_payload = {
                    "message_id": payload.message_id,
                    "turn_id": payload.turn_id,
                    "chunk_count": payload.chunk_count,
                }
                message = "Assistant response completed"
            self.repository.append_runtime_event(
                session_id=frame.session_id,
                frame_id=frame.frame_id,
                operation_id=frame.operation_id,
                event_type=frame.type.value,
                payload=payload.model_dump(mode="json"),
                public_event={
                    "event_type": public_type,
                    "message": message,
                    "payload": public_payload,
                },
            )
            self._publish_committed(frame.session_id)
            return
        if not isinstance(payload, LifecyclePayload):
            raise PiRuntimeError("invalid Pi lifecycle payload")
        current_session = self.session_repository.get_session(frame.session_id)
        if (
            frame.type
            in {
                FrameType.TURN_STARTED,
                FrameType.TURN_COMPLETED,
                FrameType.TURN_FAILED,
                FrameType.MESSAGE_STARTED,
                FrameType.MESSAGE_COMPLETED,
                FrameType.TOOL_STARTED,
                FrameType.TOOL_COMPLETED,
            }
            and current_session is not None
            and str(current_session.get("status") or "") == "interrupted"
        ):
            # Cancellation is terminal in Python.  A turn.started frame that
            # was already in flight is still validated/reconstructed for
            # correlation, but must not resurrect the projection.
            self._ensure_handle(
                session_id=frame.session_id,
                operation_id=frame.operation_id,
                turn_id=payload.turn_id,
                runtime_instance_id=runtime_instance_id,
            )
            return
        self._ensure_handle(
            session_id=frame.session_id,
            operation_id=frame.operation_id,
            turn_id=payload.turn_id,
            runtime_instance_id=runtime_instance_id,
        )
        if frame.type is FrameType.TURN_STARTED and payload.turn_id:
            progress_allowed = self._recovery.mark_progress(
                frame.session_id,
                turn_id=payload.turn_id,
                operation_id=frame.operation_id,
            )
            if not progress_allowed and self._is_explicit_pi_session(frame.session_id):
                self._recovery.mark_manual_review(
                    frame.session_id,
                    "restore_delivery_failed",
                    operation_id=frame.operation_id,
                )
                raise RuntimeIdentityConflict(
                    "Pi restore must be committed before turn progress"
                )
            self._cancel_recovery_timeout(frame.session_id)
        safe_detail = _safe_public(payload.detail)
        event_payload = {
            "turn_id": payload.turn_id,
            "message_id": payload.message_id,
            "tool_call_id": payload.tool_call_id,
            "detail": safe_detail,
            "runtime": "pi",
        }
        event_payload = {
            key: value for key, value in event_payload.items() if value is not None
        }
        session_status: str | None = None
        if frame.type is FrameType.TURN_STARTED:
            session_status = "running"
        elif frame.type is FrameType.TURN_COMPLETED:
            session_status = "completed"
        elif frame.type is FrameType.TURN_FAILED:
            session_status = (
                "interrupted"
                if str(payload.detail or "").lower() == "cancelled"
                else "failed"
            )
        if frame.type is FrameType.TURN_COMPLETED:
            if not payload.turn_id or not payload.final_message_id:
                raise PiRuntimeError(
                    "completed Pi turn is missing its final assistant message"
                )
            public_event = {
                "event_type": "conversation.turn.completed.v1",
                "message": "Turn completed",
                "payload": {
                    "turn_id": payload.turn_id,
                    "final_message_id": payload.final_message_id,
                },
            }
        else:
            public_event = {
                "event_type": frame.type.value,
                "message": "Pi runtime event",
                "payload": event_payload,
            }
        write = self.repository.append_runtime_event(
            session_id=frame.session_id,
            frame_id=frame.frame_id,
            operation_id=frame.operation_id,
            event_type=frame.type.value,
            payload=event_payload,
            session_status=session_status,
            public_event=public_event,
        )
        self._publish_committed(frame.session_id)
        if frame.type in {FrameType.TURN_COMPLETED, FrameType.TURN_FAILED}:
            future = self._completion_futures.get(payload.turn_id or "")
            if future is not None and not future.done():
                future.set_result(
                    {
                        "turn_id": payload.turn_id,
                        "status": "completed"
                        if frame.type is FrameType.TURN_COMPLETED
                        else "failed",
                        "detail": safe_detail,
                        "journal_sequence": write.journal["sequence"],
                    }
                )

    async def _handle_queue_lifecycle(
        self, frame: RuntimeFrame, *, runtime_instance_id: str
    ) -> None:
        if frame.type not in {FrameType.QUEUE_ACCEPTED, FrameType.QUEUE_CONSUMED}:
            return
        payload = frame.payload
        if not isinstance(payload, LifecyclePayload):
            raise PiRuntimeError("invalid Pi queue lifecycle payload")
        queue_entry_id = str(payload.queue_entry_id or "").strip()
        command_id = str(payload.command_id or "").strip()
        idempotency_key = str(payload.idempotency_key or "").strip()
        kind = str(payload.kind or "").strip()
        expected_state = (
            "accepted" if frame.type is FrameType.QUEUE_ACCEPTED else "consumed"
        )
        if (
            not queue_entry_id
            or not command_id
            or not idempotency_key
            or kind not in {"steering", "followup"}
        ):
            raise PiRuntimeError("Pi queue lifecycle identity is incomplete")
        if payload.state is not None and payload.state != expected_state:
            raise RuntimeIdentityConflict("Pi queue lifecycle state conflict")
        if frame.correlation_id != queue_entry_id:
            raise RuntimeIdentityConflict("Pi queue lifecycle correlation conflict")
        row = self.repository.get_queue(frame.session_id, queue_entry_id)
        if row is None:
            raise RuntimeIdentityConflict("Pi queue entry is not durably known")
        if str(row.get("operation_id") or "") != frame.operation_id:
            raise RuntimeIdentityConflict("Pi queue operation correlation conflict")
        handle = self._active_turn_handle(frame.session_id)
        if handle.runtime_instance_id != runtime_instance_id:
            raise RuntimeIdentityConflict("Pi queue runtime identity conflict")
        row_payload = row.get("payload")
        persisted_turn_id = (
            str(row_payload.get("turn_id") or "")
            if isinstance(row_payload, Mapping)
            else ""
        )
        if persisted_turn_id != handle.turn_id:
            raise RuntimeIdentityConflict("Pi queue turn correlation conflict")
        if payload.turn_id != handle.turn_id:
            raise RuntimeIdentityConflict("Pi queue turn correlation conflict")
        if (
            row.get("command_id") != command_id
            or row.get("idempotency_key") != idempotency_key
            or row.get("kind") != kind
        ):
            raise RuntimeIdentityConflict("Pi queue identity conflict")
        self.repository.record_queue_transition(
            session_id=frame.session_id,
            frame_id=frame.frame_id,
            operation_id=frame.operation_id,
            queue_entry_id=queue_entry_id,
            command_id=command_id,
            idempotency_key=idempotency_key,
            kind=kind,
            state=expected_state,
            turn_id=handle.turn_id,
        )
        self._publish_committed(frame.session_id)

    async def _handle_tool_invoke(
        self, frame: RuntimeFrame, *, runtime_instance_id: str
    ) -> None:
        if not isinstance(frame, ToolInvokeFrame):
            raise PiRuntimeError("invalid Pi tool invocation frame")
        current_session = self.session_repository.get_session(frame.session_id)
        if current_session is None or str(current_session.get("status") or "") in {
            "completed",
            "failed",
            "needs_manual_review",
            "interrupted",
        }:
            raise RuntimeIdentityConflict("Pi turn is terminal")
        invocation = frame.payload.invocation
        self._ensure_handle(
            session_id=frame.session_id,
            operation_id=invocation.operation_id,
            turn_id=invocation.turn_id,
            runtime_instance_id=runtime_instance_id,
        )
        bridge = self._bridges.get(frame.session_id)
        if bridge is None:
            raise PiRuntimeError("Pi tool bridge is unavailable")
        invocation_payload = invocation.model_dump(mode="json")
        self.repository.append_runtime_event(
            session_id=frame.session_id,
            frame_id=frame.frame_id,
            operation_id=invocation.operation_id,
            event_type="invocation.requested",
            payload={"invocation": invocation_payload},
            invocation=invocation_payload,
            public_event={
                "event_type": "tool.started",
                "message": "Pi tool started",
                "payload": {
                    "turn_id": invocation.turn_id,
                    "tool_call_id": invocation.tool_call_id,
                    "canonical_tool_name": invocation.canonical_tool_name,
                },
            },
        )
        self._publish_committed(frame.session_id)
        stored_result = self._stored_tool_result(invocation.invocation_id)
        if stored_result is not None:
            # A reconnect or API restart may redeliver a tool call after its
            # terminal fact was already committed.  Replay that fact only;
            # never execute the canonical handler twice.
            invocation_row = (
                self.repository.get_invocation(invocation.invocation_id) or {}
            )
            self._enqueue_tool_result(
                runtime_instance_id=runtime_instance_id,
                frame=frame,
                result=stored_result,
                sequence=int(invocation_row.get("sequence") or 0),
            )
            return
        try:
            result = await bridge.invoke(invocation)
        except PiToolApprovalRequired:
            self._approval_resume.suspend(invocation)
            self._publish_committed(frame.session_id)
            return
        result_write = self.repository.append_tool_result(
            session_id=frame.session_id,
            frame_id=_new_id("pi-tool-result-fact"),
            operation_id=invocation.operation_id,
            result=result.model_dump(mode="json"),
            public_event={
                "event_type": "tool.completed"
                if result.status == "success"
                else "tool.failed",
                "message": "Pi tool completed"
                if result.status == "success"
                else "Pi tool failed",
                "payload": {
                    "turn_id": invocation.turn_id,
                    "tool_call_id": invocation.tool_call_id,
                    "canonical_tool_name": invocation.canonical_tool_name,
                    "status": result.status,
                    "error_code": result.error_code,
                },
            },
        )
        self._publish_committed(frame.session_id)
        # append_tool_result completed before this queue operation.  The
        # worker can therefore never observe a result that SQLite did not.
        self._enqueue_tool_result(
            runtime_instance_id=runtime_instance_id,
            frame=frame,
            result=result,
            sequence=int(result_write.journal["sequence"]),
        )

    def prepare_approval(self, part_id: str, *, approved: bool) -> PiApprovalResolution:
        """Atomically persist the decision before any resumed dispatch."""

        return self._approval_resume.resolve(part_id, approved=approved)

    async def resume_approval(
        self,
        part_id: str,
        resolved: PiApprovalResolution,
    ) -> dict[str, Any]:
        """Resume a previously committed Pi approval without model regeneration."""

        invocation = resolved.invocation
        approved = resolved.resolution.decision == "approve"
        session = self._session(invocation.session_id)
        session_host = _session_host()
        self._memory_for_turn(session, invocation.turn_id)
        restore_state = _restore_state_for_host(
            session,
            resolved.restore_state,
            session_host,
            trusted_platform_root=self._trusted_platform_root,
        )
        worker = self._worker(session)
        handle = self._turns.get(invocation.session_id)
        if handle is not None and handle.session_host != session_host:
            raise RuntimeIdentityConflict("Pi session host correlation conflict")
        needs_restore = handle is None or handle.turn_id != invocation.turn_id
        if needs_restore:
            self.repository.rebind_runtime(
                session_id=invocation.session_id,
                binding_id=f"binding-{invocation.session_id}",
                runtime_version=worker.identity.runtime_version,
                instance_id=worker.identity.instance_id,
                process_binding_id=worker.identity.process_binding_id,
                capabilities=worker.capabilities.model_dump(mode="json"),
            )
            handle = PiTurnHandle(
                session_id=invocation.session_id,
                operation_id=invocation.operation_id,
                turn_id=invocation.turn_id,
                runtime_instance_id=worker.identity.instance_id,
                tools=tuple(self._bridge(session).schemas),
                session_host=session_host,
            )
            self._turns[invocation.session_id] = handle
        needs_restore = (
            needs_restore or handle.runtime_instance_id != worker.identity.instance_id
        )
        if needs_restore:
            handle = PiTurnHandle(
                session_id=handle.session_id,
                operation_id=handle.operation_id,
                turn_id=handle.turn_id,
                runtime_instance_id=worker.identity.instance_id,
                tools=handle.tools,
                session_host=session_host,
            )
            self._turns[invocation.session_id] = handle
            restore_digest = hashlib.sha256(
                f"{invocation.session_id}:{invocation.invocation_id}".encode()
            ).hexdigest()[:32]
            restore_operation_id = f"pi-restore-op-{restore_digest}"
            restore_frame_id = f"pi-restore-frame-{restore_digest}"
            restore_payload = {
                "restore_sequence": invocation.sequence,
                "pending_invocation_id": invocation.invocation_id,
                "restore_state": restore_state,
            }
            restore_write = self.repository.accept_command(
                session_id=invocation.session_id,
                frame_id=restore_frame_id,
                operation_id=restore_operation_id,
                idempotency_key=f"pi-restore:{invocation.invocation_id}",
                operation_type=FrameType.RUNTIME_RESTORE.value,
                payload=restore_payload,
            )
            restore = RestoreFrame(
                frame_id=restore_frame_id,
                correlation_id=invocation.invocation_id,
                session_id=invocation.session_id,
                operation_id=restore_operation_id,
                sequence=int(restore_write.journal["sequence"]),
                sent_at=datetime.now(UTC),
                payload=restore_payload,
            )
            if not restore_write.duplicate:
                if _session_host() == "coding-agent":
                    self._send_model_grant(
                        self._session(invocation.session_id),
                        worker.identity.instance_id,
                    )
                self.registry.send_command(
                    worker.identity.instance_id,
                    self._restore_frame_memory(
                        restore,
                        session,
                        invocation.turn_id,
                    ),
                )

        resolution_frame = ResolveApprovalFrame(
            frame_id=resolved.command_frame_id,
            correlation_id=invocation.invocation_id,
            session_id=invocation.session_id,
            operation_id=resolved.resolution.operation_id,
            sequence=resolved.command_sequence,
            sent_at=datetime.now(UTC),
            payload={"resolution": resolved.resolution},
        )
        self.registry.send_command(worker.identity.instance_id, resolution_frame)

        stored = self._stored_tool_result(invocation.invocation_id)
        if stored is not None:
            result = stored
        elif resolved.duplicate:
            # The approval had already transitioned to running but no terminal
            # fact exists.  Dispatch may have crossed the process boundary;
            # automatic replay could duplicate a mutation.
            result = CanonicalToolResult(
                invocation_id=invocation.invocation_id,
                tool_call_id=invocation.tool_call_id,
                operation_id=invocation.operation_id,
                session_id=invocation.session_id,
                status="error",
                error_code="unknown_mutation_outcome",
                error_message="tool outcome requires manual review",
                completed_at=datetime.now(UTC),
            )
        elif approved:
            bridge = self._bridge(session)
            result = await bridge.invoke(invocation, approved=True)
        else:
            result = CanonicalToolResult(
                invocation_id=invocation.invocation_id,
                tool_call_id=invocation.tool_call_id,
                operation_id=invocation.operation_id,
                session_id=invocation.session_id,
                status="cancelled",
                error_code="approval_rejected",
                error_message="tool execution was rejected",
                completed_at=datetime.now(UTC),
            )

        if stored is None:
            result_write = self.repository.append_tool_result(
                session_id=invocation.session_id,
                frame_id=f"pi-tool-result-{invocation.invocation_id}",
                operation_id=invocation.operation_id,
                result=result.model_dump(mode="json"),
                public_event={
                    "event_type": "tool.completed"
                    if result.status == "success"
                    else "tool.failed",
                    "message": "Pi tool completed"
                    if result.status == "success"
                    else "Pi tool failed",
                    "payload": {
                        "turn_id": invocation.turn_id,
                        "tool_call_id": invocation.tool_call_id,
                        "canonical_tool_name": invocation.canonical_tool_name,
                        "status": result.status,
                        "error_code": result.error_code,
                    },
                },
            )
            sequence = int(result_write.journal["sequence"])
            self._publish_committed(invocation.session_id)
        else:
            row = self.repository.get_invocation(invocation.invocation_id) or {}
            sequence = int(row.get("sequence") or 0)
        pseudo_frame = ToolInvokeFrame(
            frame_id=_new_id("pi-restored-tool"),
            correlation_id=invocation.invocation_id,
            session_id=invocation.session_id,
            operation_id=invocation.operation_id,
            sequence=invocation.sequence,
            sent_at=datetime.now(UTC),
            payload={"invocation": invocation},
        )
        self._enqueue_tool_result(
            runtime_instance_id=worker.identity.instance_id,
            frame=pseudo_frame,
            result=result,
            sequence=sequence,
        )
        return {
            "session_id": invocation.session_id,
            "part_id": part_id,
            "status": result.status,
        }

    async def resolve_approval(self, part_id: str, *, approved: bool) -> dict[str, Any]:
        resolved = await asyncio.to_thread(
            self.prepare_approval, part_id, approved=approved
        )
        return await self.resume_approval(part_id, resolved)

    def _is_explicit_pi_session(self, session_id: str) -> bool:
        try:
            session = self.session_repository.get_session(session_id)
        except Exception:
            return False
        if not isinstance(session, Mapping):
            return False
        metadata = session.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        return (
            str(metadata.get("runtime_provider") or metadata.get("runtime") or "")
            .strip()
            .lower()
            == "pi"
            and str(session.get("agent_id") or "build") == "build"
            and str(metadata.get("task_mode") or "build").strip().lower() == "build"
        )

    def _record_unknown_mutation_outcomes(self, session_id: str, turn_id: str) -> None:
        """Materialize unknown mutating outcomes as errors without replay."""

        for invocation in self.repository.list_invocations(session_id):
            if invocation.get("turn_id") != turn_id:
                continue
            if invocation.get("status") in {"success", "error", "cancelled"}:
                continue
            if str(
                invocation.get("canonical_tool_name") or ""
            ) not in PI_MUTATING_TOOL_NAMES or invocation.get("status") not in {
                "running",
                "unknown",
            }:
                continue
            self.repository.classify_and_record_recovery(
                session_id=session_id,
                frame_id=_new_id("pi-disconnect-recovery"),
                operation_id=str(invocation["operation_id"]),
                invocation_id=str(invocation["invocation_id"]),
                invocation_kind="mutating",
                invocation_outcome="unknown",
                public_event={
                    "event_type": "runtime.recovery_classified",
                    "message": "Pi mutation outcome requires manual review",
                    "payload": {
                        "invocation_id": str(invocation["invocation_id"]),
                        "classification": "needs_manual_review",
                        "auto_retry": False,
                    },
                },
            )
            lost = CanonicalToolResult(
                invocation_id=str(invocation["invocation_id"]),
                tool_call_id=str(invocation["tool_call_id"]),
                operation_id=str(invocation["operation_id"]),
                session_id=session_id,
                status="error",
                error_code="unknown_mutation_outcome",
                error_message="tool outcome requires manual review",
                completed_at=datetime.now(UTC),
            )
            self.repository.append_tool_result(
                session_id=session_id,
                frame_id=_new_id("pi-disconnect-tool"),
                operation_id=str(invocation["operation_id"]),
                result=lost.model_dump(mode="json"),
                public_event={
                    "event_type": "tool.failed",
                    "message": "Pi tool failed",
                    "payload": {
                        "invocation_id": str(invocation["invocation_id"]),
                        "status": "error",
                        "error_code": "unknown_mutation_outcome",
                    },
                },
            )
            self._publish_committed(session_id)

    def _record_transport_failure(
        self, *, session_id: str, operation_id: str, turn_id: str, reason: str
    ) -> None:
        try:
            self.repository.append_runtime_event(
                session_id=session_id,
                frame_id=_new_id("pi-transport-failed"),
                operation_id=operation_id,
                event_type="turn.failed",
                payload={"turn_id": turn_id, "detail": reason, "runtime": "pi"},
                session_status="failed",
                public_event={
                    "event_type": "turn.failed",
                    "message": "Pi turn failed",
                    "payload": {
                        "turn_id": turn_id,
                        "status": "failed",
                        "reason": "worker_unavailable",
                    },
                },
            )
            self._publish_committed(session_id)
        except Exception:
            # The original command remains the durable fact; do not mask the
            # safe provider error with a secondary recovery write failure.
            pass


def set_default_pi_runtime_provider(provider: PiRuntimeProvider) -> None:
    """Register the app-owned provider used by the session service facade."""

    global _DEFAULT_PROVIDER
    _DEFAULT_PROVIDER = provider


def get_default_pi_runtime_provider(
    repository: AgentRuntimeRepository | None = None,
) -> PiRuntimeProvider | None:
    provider = _DEFAULT_PROVIDER
    if provider is None:
        return None
    if repository is not None and provider.repository.db_path != repository.db_path:
        return None
    return provider


__all__ = [
    "PiRuntimeError",
    "PiRuntimeProvider",
    "PiRuntimeSelectionError",
    "PiRuntimeUnavailable",
    "PiTurnHandle",
    "get_default_pi_runtime_provider",
    "set_default_pi_runtime_provider",
]
