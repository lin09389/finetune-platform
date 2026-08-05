"""Pi Build's bounded bridge to the canonical, Python-owned Tool Gateway.

The Electron worker receives only JSON Schemas and canonical tool names.  It
never receives a project path, a handler, or a policy decision.  Every actual
read/search/Git-read operation therefore comes back through this module and
the existing in-process gateway.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from agent_session.permission import policy_facts_for_session
from tool_platform.adapters.deepagents import DeepAgentsEnforcementCapability
from tool_platform.builtins import platform_builtin_registry_singleton
from tool_platform.builtins.execute import make_execute_handlers
from tool_platform.builtins.filesystem import (
    make_filesystem_handlers,
    make_result_reference_handlers,
    make_write_handlers,
)
from tool_platform.builtins.git import make_git_handlers
from tool_platform.gateway import ToolGateway
from tool_platform.models import ToolInvocation, thaw_json_object
from tool_platform.policy import ToolPolicyFacts
from tool_platform.taxonomy import SideEffect, ToolKind

from .command_boundary import CommandBoundaryUnavailable, ManagedCommandBoundary
from .contracts import (
    MAX_INLINE_TEXT_BYTES,
    CanonicalToolInvocation,
    CanonicalToolResult,
    ResultArtifactKind,
    ResultRef,
)
from .mutation_ledger import MutationLedger
from .repository import AgentRuntimeRepository, sanitize_public_payload
from .result_store import ManagedResultError, ManagedResultStore, ManagedResultTooLarge

PI_READ_ONLY_TOOL_NAMES: Final[tuple[str, ...]] = (
    "workspace.ls",
    "workspace.read_file",
    "workspace.glob",
    "workspace.grep",
    "workspace.read_result",
    "git.status",
    "git.diff",
    "git.log",
)

PI_MUTATING_TOOL_NAMES: Final[tuple[str, ...]] = (
    "workspace.write_file",
    "workspace.edit_file",
    "workspace.execute",
    "workspace.run_tests",
)
PI_COMMAND_TOOL_NAMES: Final[tuple[str, ...]] = (
    "workspace.execute",
    "workspace.run_tests",
)
PI_TOOL_NAMES: Final[tuple[str, ...]] = (*PI_READ_ONLY_TOOL_NAMES, *PI_MUTATING_TOOL_NAMES)
_PI_READ_ONLY_TOOL_SET: Final[frozenset[str]] = frozenset(PI_READ_ONLY_TOOL_NAMES)
_PI_TOOL_SET: Final[frozenset[str]] = frozenset(PI_TOOL_NAMES)
_PI_MUTATING_KINDS: Final[frozenset[ToolKind]] = frozenset(
    {
        ToolKind.WRITE,
        ToolKind.EDIT,
        ToolKind.EXECUTE,
    }
)
_MAX_SAFE_ERROR_BYTES: Final[int] = 2_000
_ACTIVE_INVOCATION: ContextVar[CanonicalToolInvocation | None] = ContextVar(
    "pi_active_tool_invocation",
    default=None,
)


@dataclass(frozen=True, slots=True)
class PiToolProjection:
    """The exact tool image sent to one Pi Agent instance."""

    tool_names: tuple[str, ...]
    schemas: tuple[dict[str, Any], ...]
    blocked: bool = False
    reason: str | None = None


class PiToolApprovalRequired(RuntimeError):
    def __init__(self, canonical_name: str) -> None:
        super().__init__("tool execution requires approval")
        self.canonical_name = canonical_name


def _metadata(session_or_metadata: Mapping[str, Any]) -> Mapping[str, Any]:
    raw_metadata = session_or_metadata.get("metadata")
    if isinstance(raw_metadata, Mapping):
        return raw_metadata
    return session_or_metadata


def _projection_metadata(metadata: Mapping[str, Any]) -> Mapping[str, Any] | None:
    # A phase boundary may tighten a broader session projection; choosing it
    # first ensures a blocked/empty phase can never be widened by stale caller
    # metadata.
    for key in ("phase_tool_projection", "pi_tool_projection", "tool_projection"):
        raw = metadata.get(key)
        if isinstance(raw, Mapping):
            return raw
    return None


def _requested_names(raw: object) -> tuple[str, ...] | None:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes | bytearray):
        return None
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _schema_for(definition: Any) -> dict[str, Any]:
    schema = definition.input_model.model_json_schema()
    return {
        "name": definition.meta.canonical_name,
        "description": definition.meta.description,
        "parameters": schema,
    }


def compile_pi_tool_projection(session_or_metadata: Mapping[str, Any]) -> PiToolProjection:
    """Compile a fail-closed, read-only tool image.

    An explicit blocked projection or an explicit empty allow-list is never
    replaced by the default read-only image.  Unknown selectors are ignored,
    which makes a malformed/foreign projection shrink rather than expand.
    """

    metadata = _metadata(session_or_metadata)
    task_mode = str(metadata.get("task_mode") or "build").strip().lower()
    if task_mode in {"train", "hybrid"}:
        return PiToolProjection((), (), blocked=True, reason="pi_build_only")

    raw_projection = _projection_metadata(metadata)
    if raw_projection is not None:
        application = str(raw_projection.get("application") or "").strip().lower()
        if application == "blocked":
            return PiToolProjection((), (), blocked=True, reason="projection_blocked")
        if application == "none":
            return PiToolProjection((), (), blocked=True, reason="projection_empty")
        if application not in {"", "controlled", "shadow", "next_runtime_contract"}:
            return PiToolProjection((), (), blocked=True, reason="projection_invalid")
        if "allowed_tools" in raw_projection:
            selectors = _requested_names(raw_projection.get("allowed_tools")) or ()
        elif "allowed_names" in raw_projection:
            selectors = _requested_names(raw_projection.get("allowed_names")) or ()
        else:
            selectors = ()
    elif "pi_allowed_tools" in metadata:
        # This key is intentionally explicit; generic caller metadata is not
        # treated as authority for a Pi projection.
        selectors = _requested_names(metadata.get("pi_allowed_tools")) or ()
    else:
        selectors = PI_READ_ONLY_TOOL_NAMES

    registry = platform_builtin_registry_singleton()
    selected: set[str] = set()
    for selector in selectors:
        definition = registry.resolve(selector)
        if definition is None:
            continue
        canonical = definition.meta.canonical_name
        if canonical not in _PI_TOOL_SET:
            continue
        if definition.meta.kind in _PI_MUTATING_KINDS and canonical not in PI_MUTATING_TOOL_NAMES:
            continue
        selected.add(canonical)
    names = tuple(name for name in PI_TOOL_NAMES if name in selected)
    definitions = {name: registry.resolve(name) for name in names}
    schemas = tuple(_schema_for(definitions[name]) for name in names if definitions[name] is not None)
    return PiToolProjection(names, schemas)


def _bounded_output(value: Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    if value is None:
        return None, None
    safe = sanitize_public_payload(dict(value))
    if not isinstance(safe, dict):
        safe = {"value": safe}
    encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(encoded.encode("utf-8")) <= MAX_INLINE_TEXT_BYTES:
        return safe, encoded
    return None, encoded


def _safe_error(value: object, *, fallback: str) -> str:
    raw = sanitize_public_payload(str(value))
    text = raw if isinstance(raw, str) else fallback
    encoded = text.encode("utf-8")[:_MAX_SAFE_ERROR_BYTES]
    return encoded.decode("utf-8", errors="ignore") or fallback


class PiToolBridge:
    """One session-scoped canonical gateway adapter for Pi tool calls."""

    def __init__(
        self,
        *,
        session_id: str,
        projection: PiToolProjection,
        gateway: ToolGateway,
        facts: ToolPolicyFacts,
        workspace_id: str,
        result_store: ManagedResultStore,
        mutation_ledger: MutationLedger | None = None,
    ) -> None:
        self.session_id = session_id
        self.projection = projection
        self.gateway = gateway
        self.facts = facts
        self.workspace_id = workspace_id
        self.result_store = result_store
        self.mutation_ledger = mutation_ledger

    @classmethod
    def for_session(
        cls,
        session: Mapping[str, Any],
        *,
        project_root: str | Path | None = None,
        result_store: ManagedResultStore | None = None,
        runtime_repository: AgentRuntimeRepository | None = None,
    ) -> PiToolBridge:
        metadata = _metadata(session)
        session_id = str(session.get("id") or session.get("session_id") or "").strip()
        if not session_id:
            raise ValueError("Pi tool bridge requires a session id")
        workspace = metadata.get("workspace") if isinstance(metadata.get("workspace"), Mapping) else {}
        workspace_id = str(workspace.get("id") or metadata.get("workspace_id") or f"session:{session_id}").strip()
        if project_root is None:
            if isinstance(workspace, Mapping):
                project_root = workspace.get("path")
            project_root = project_root or metadata.get("project_path") or session.get("project_path")

        if result_store is None:
            from agent_session.tool_result_limits import (
                get_managed_result_max_artifact_bytes,
                get_managed_result_max_read_bytes,
                get_managed_result_root,
                get_managed_result_ttl,
            )

            result_store = ManagedResultStore(
                get_managed_result_root(),
                max_artifact_bytes=get_managed_result_max_artifact_bytes(),
                max_read_bytes=get_managed_result_max_read_bytes(),
                default_ttl=get_managed_result_ttl(),
            )

        handlers: dict[str, Any] = {}
        mutation_ledger: MutationLedger | None = None
        runtime_repository = runtime_repository or AgentRuntimeRepository()
        if project_root:
            try:
                root = Path(str(project_root)).resolve()
                if root.is_dir():
                    handlers.update(make_filesystem_handlers(root))
                    handlers.update(
                        make_result_reference_handlers(
                            result_store,
                            session_id=session_id,
                            workspace_id=workspace_id,
                        )
                    )
                    with suppress(OSError, ValueError):
                        handlers.update(make_git_handlers(root))
                    mutation_ledger = MutationLedger(
                        runtime_repository,
                        workspace_root=root,
                        workspace_id=workspace_id,
                    )
                    raw_writes = make_write_handlers(root)

                    def ledgered(handler: Any, kind: str):
                        async def wrapped(request: Any, *, _handler=handler, _kind=kind):
                            path = str(getattr(request, "file_path", ""))
                            active = _ACTIVE_INVOCATION.get()
                            if active is None:
                                raise RuntimeError("mutation invocation context is missing")
                            record = mutation_ledger.begin_intent(
                                session_id=active.session_id,
                                operation_id=active.operation_id,
                                invocation_id=active.invocation_id,
                                path=path,
                                mutation_kind=_kind,  # type: ignore[arg-type]
                            )
                            mutation_ledger.assert_precondition(record.mutation_id, session_id=active.session_id)
                            try:
                                return await _handler(request)
                            finally:
                                mutation_ledger.complete(record.mutation_id, session_id=active.session_id)

                        return wrapped

                    handlers.update(
                        {
                            "workspace.write_file": ledgered(raw_writes["workspace.write_file"], "write"),
                            "workspace.edit_file": ledgered(raw_writes["workspace.edit_file"], "edit"),
                        }
                    )
                    try:
                        command_boundary = ManagedCommandBoundary(
                            runtime_repository,
                            workspace_root=root,
                        )

                        async def run_command(command: str, timeout: int | None):
                            active = _ACTIVE_INVOCATION.get()
                            if active is None:
                                raise RuntimeError("command invocation context is missing")
                            return await command_boundary.run(
                                command,
                                timeout,
                                invocation=active,
                            )

                        handlers.update(
                            make_execute_handlers(root, command_runner=run_command)
                        )
                    except (CommandBoundaryUnavailable, OSError, ValueError):
                        # Command schemas must not be exposed if this host
                        # cannot enforce the bounded process contract.
                        pass
                    # A workspace can be readable before it is a Git checkout;
                    # keep filesystem reads available while Git stays absent.
            except (OSError, ValueError):
                # The schema may still be projected, but execution will fail
                # closed through the gateway's handler-missing path.
                handlers = {}

        projection = compile_pi_tool_projection(session)
        unavailable_commands = {
            name for name in PI_COMMAND_TOOL_NAMES if name not in handlers
        }
        if unavailable_commands:
            names = tuple(
                name for name in projection.tool_names if name not in unavailable_commands
            )
            schemas = tuple(
                schema
                for schema in projection.schemas
                if str(schema.get("name") or "") in names
            )
            projection = PiToolProjection(
                names,
                schemas,
                blocked=projection.blocked,
                reason=projection.reason,
            )
        facts = policy_facts_for_session(
            dict(metadata),
            enforcement_status="controlled",
            allowed_names=frozenset(projection.tool_names),
            runtime_kind="agent_session",
            # The canonical built-in catalog predates Pi and labels its
            # required capability ``deepagents``.  This fact satisfies the
            # catalog contract; it does not select or import the DeepAgents
            # runtime loop.
            enabled_capabilities=frozenset({"deepagents", "pi_runtime"}),
        )
        # Pi mutations always suspend before dispatch.  Session trust may be
        # used by the legacy runtime but cannot bypass this durable boundary.
        facts = facts.model_copy(
            update={
                "agent_id": str(session.get("agent_id") or "build"),
                "trusted_names": facts.trusted_names - frozenset(PI_MUTATING_TOOL_NAMES),
                "require_approval_for": facts.require_approval_for
                | frozenset(
                    {
                        SideEffect.WORKSPACE_WRITE,
                        SideEffect.PROCESS,
                        SideEffect.DESTRUCTIVE,
                    }
                ),
            }
        )
        # Gateway events remain local diagnostic facts.  Public session events
        # are emitted only by PiRuntimeProvider after a committed outbox write.
        gateway = ToolGateway(
            platform_builtin_registry_singleton(),
            lambda _event: None,
            handlers=handlers,
        )
        return cls(
            session_id=session_id,
            projection=projection,
            gateway=gateway,
            facts=facts,
            workspace_id=workspace_id,
            result_store=result_store,
            mutation_ledger=mutation_ledger,
        )

    @property
    def schemas(self) -> tuple[dict[str, Any], ...]:
        return self.projection.schemas

    async def invoke(self, invocation: CanonicalToolInvocation, *, approved: bool = False) -> CanonicalToolResult:
        completed_at = datetime.now(UTC)
        if invocation.session_id != self.session_id:
            return self._error_result(invocation, "session_mismatch", "tool session mismatch", completed_at)
        if invocation.canonical_tool_name not in self.projection.tool_names:
            return self._error_result(
                invocation,
                "tool_not_projected",
                "tool is not enabled for this Pi turn",
                completed_at,
            )
        try:
            tool_invocation = ToolInvocation(
                invocation_id=invocation.invocation_id,
                tool_name=invocation.canonical_tool_name,
                arguments=thaw_json_object(invocation.arguments),
                session_id=invocation.session_id,
                idempotency_key=invocation.idempotency_key,
                requested_at=invocation.requested_at,
            )
            facts = self.facts
            if approved:
                facts = facts.model_copy(
                    update={"trusted_names": facts.trusted_names | frozenset({invocation.canonical_tool_name})}
                )
            token = _ACTIVE_INVOCATION.set(invocation)
            try:
                outcome = await self.gateway.invoke(
                    tool_invocation,
                    facts,
                    enforcement_capability=DeepAgentsEnforcementCapability.HIDDEN_AND_ENFORCED,
                )
            finally:
                _ACTIVE_INVOCATION.reset(token)
        except Exception as exc:  # noqa: BLE001 - bridge is a safe protocol boundary
            return self._error_result(
                invocation,
                "tool_bridge_error",
                _safe_error(exc, fallback="tool execution failed"),
                completed_at,
            )

        if outcome.status == "needs_approval":
            raise PiToolApprovalRequired(outcome.canonical_name)
        if outcome.status == "success" and outcome.result is not None:
            output, encoded = _bounded_output(outcome.result.output)
            result_ref: ResultRef | None = None
            inline_text = encoded
            if output is None and encoded is not None:
                try:
                    result_ref = self.result_store.put_text(
                        session_id=self.session_id,
                        workspace_id=self.workspace_id,
                        text=encoded,
                        artifact_kind=ResultArtifactKind.TOOL_OUTPUT,
                        content_type="application/json",
                    )
                except ManagedResultTooLarge:
                    return self._error_result(
                        invocation,
                        "result_too_large",
                        "tool result exceeds the managed artifact limit",
                        completed_at,
                    )
                except (ManagedResultError, OSError, ValueError):
                    return self._error_result(
                        invocation,
                        "result_store_error",
                        "tool result could not be stored safely",
                        completed_at,
                    )
                inline_text = f"Large tool result stored as {result_ref.ref_id}; use workspace.read_result."
            return CanonicalToolResult(
                invocation_id=invocation.invocation_id,
                tool_call_id=invocation.tool_call_id,
                operation_id=invocation.operation_id,
                session_id=invocation.session_id,
                status="success",
                inline_text=inline_text,
                output=output,
                result_ref=result_ref,
                completed_at=completed_at,
            )
        error = outcome.error
        error_code = getattr(error, "code", None) or "tool_denied"
        error_message = _safe_error(
            getattr(error, "message", None) or error_code,
            fallback="tool execution failed",
        )
        status = "cancelled" if outcome.status == "cancelled" else "error"
        return self._error_result(invocation, str(error_code), error_message, completed_at, status=status)

    @staticmethod
    def _error_result(
        invocation: CanonicalToolInvocation,
        error_code: str,
        error_message: str,
        completed_at: datetime,
        *,
        status: str = "error",
    ) -> CanonicalToolResult:
        return CanonicalToolResult(
            invocation_id=invocation.invocation_id,
            tool_call_id=invocation.tool_call_id,
            operation_id=invocation.operation_id,
            session_id=invocation.session_id,
            status=status,  # type: ignore[arg-type]
            error_code=error_code[:200] or "tool_error",
            error_message=error_message,
            completed_at=completed_at,
        )


__all__ = [
    "PI_COMMAND_TOOL_NAMES",
    "PI_MUTATING_TOOL_NAMES",
    "PI_READ_ONLY_TOOL_NAMES",
    "PI_TOOL_NAMES",
    "PiToolBridge",
    "PiToolApprovalRequired",
    "PiToolProjection",
    "compile_pi_tool_projection",
]
