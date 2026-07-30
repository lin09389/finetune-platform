from __future__ import annotations

from dataclasses import dataclass

from tool_platform.builtins import platform_builtin_registry_singleton
from tool_platform.taxonomy import SideEffect

from .agent_registry import AgentRegistry
from .execution_context import AgentDefinition
from .work_unit import WorkUnit

ASYNC_SUBAGENT_TOOL_NAMES = frozenset(
    {
        "start_async_task",
        "check_async_task",
        "list_async_tasks",
        "update_async_task",
        "cancel_async_task",
    }
)


def model_delegation_allowed(metadata: dict[str, object] | None) -> bool:
    """Whether a model-visible runtime may create delegated subagents.

    Typed Explore/Review sessions are created by the platform with
    ``async_subagent`` metadata.  They are read-only leaves of the durable
    WorkUnit graph and therefore may never receive model delegation tools or
    nested DeepAgents subagent aliases.
    """

    return not bool((metadata or {}).get("async_subagent"))


@dataclass(frozen=True)
class AsyncSubagentTarget:
    id: str
    name: str
    description: str


@dataclass(frozen=True)
class AsyncSubagentManifest:
    parent_id: str
    targets: tuple[AsyncSubagentTarget, ...]

    @property
    def enabled(self) -> bool:
        return bool(self.targets)

    @property
    def target_ids(self) -> tuple[str, ...]:
        return tuple(target.id for target in self.targets)

    def available_label(self) -> str:
        return ", ".join(self.target_ids)

    def resolve(self, requested: str) -> str:
        normalized = requested.strip()
        if not normalized:
            raise ValueError(f"Unknown async subagent type '{requested}'. Available types: {self.available_label()}")
        by_id = {target.id: target.id for target in self.targets}
        by_lower_id = {target.id.lower(): target.id for target in self.targets}
        if normalized in by_id:
            return by_id[normalized]
        lowered = normalized.lower()
        if lowered in by_lower_id:
            return by_lower_id[lowered]
        raise ValueError(f"Unknown async subagent type '{requested}'. Available types: {self.available_label()}")


def async_subagent_manifest_for_agent(
    agent_registry: AgentRegistry,
    agent_or_id: AgentDefinition | str | None,
) -> AsyncSubagentManifest:
    agent = agent_or_id if isinstance(agent_or_id, AgentDefinition) else agent_registry.get(str(agent_or_id or ""))
    if not agent or not agent.can_delegate or not agent.async_subagent_targets:
        parent_id = agent.id if agent else str(agent_or_id or "")
        return AsyncSubagentManifest(parent_id=parent_id, targets=())

    targets: list[AsyncSubagentTarget] = []
    for target_id in agent.async_subagent_targets:
        target = agent_registry.get(target_id)
        if target is None:
            raise ValueError(f"Unknown async subagent target '{target_id}' for agent '{agent.id}'")
        if not target.can_be_handoff_target:
            raise ValueError(f"Async subagent target '{target_id}' for agent '{agent.id}' cannot be used as a subagent")
        targets.append(
            AsyncSubagentTarget(
                id=target.id,
                name=target.name,
                description=target.description or target.name,
            )
        )
    return AsyncSubagentManifest(parent_id=agent.id, targets=tuple(targets))


def resolve_async_subagent_target(
    agent_registry: AgentRegistry,
    parent_agent_id: str,
    subagent_type: str,
) -> AgentDefinition:
    parent = agent_registry.get(parent_agent_id)
    if not parent or not parent.can_delegate:
        raise ValueError(f"Agent '{parent_agent_id}' cannot start async subagents")
    manifest = async_subagent_manifest_for_agent(agent_registry, parent)
    target_id = manifest.resolve(subagent_type)
    target = agent_registry.get(target_id)
    if target is None or not target.can_be_handoff_target:
        raise ValueError(f"Async target '{subagent_type}' is not a subagent")
    return target


def resolve_work_unit_subagent_target(
    agent_registry: AgentRegistry,
    work_unit: WorkUnit,
) -> AgentDefinition:
    """Resolve the fixed Explore/Review owner for an orchestrator WorkUnit."""

    target_id = {
        "explore_child": "explore",
        "review_child": "review",
    }.get(work_unit.owner)
    if target_id is None:
        raise ValueError("only read-only child WorkUnits may use AsyncSubagentService")
    expected_phases = {
        "explore": frozenset({"inspect", "plan"}),
        "review": frozenset({"review"}),
    }
    if work_unit.phase not in expected_phases[target_id]:
        raise ValueError("WorkUnit phase does not match its fixed child owner")
    return resolve_async_subagent_target(
        agent_registry,
        "build",
        target_id,
    )


def work_unit_child_tool_intersection(
    target: AgentDefinition,
    work_unit: WorkUnit,
) -> tuple[str, ...]:
    """Intersect a WorkUnit projection with the target manifest, fail closed."""

    registry = platform_builtin_registry_singleton()
    manifest_names = frozenset(target.tools)
    allowed: list[str] = []
    for requested_name in work_unit.tool_projection.allowed_tools:
        definition = registry.resolve(requested_name)
        if definition is None:
            raise ValueError(
                f"typed child tool {requested_name!r} is not registered"
            )
        if definition.meta.side_effects != frozenset({SideEffect.NONE}):
            raise ValueError(
                f"typed child tool {requested_name!r} is not proven read-only"
            )
        selectors = frozenset(
            {
                definition.meta.canonical_name,
                *definition.aliases,
            }
        )
        if selectors.isdisjoint(manifest_names):
            continue
        canonical_name = definition.meta.canonical_name
        if canonical_name not in allowed:
            allowed.append(canonical_name)
    return tuple(allowed)


__all__ = [
    "ASYNC_SUBAGENT_TOOL_NAMES",
    "AsyncSubagentManifest",
    "AsyncSubagentTarget",
    "async_subagent_manifest_for_agent",
    "model_delegation_allowed",
    "resolve_async_subagent_target",
    "resolve_work_unit_subagent_target",
    "work_unit_child_tool_intersection",
]
