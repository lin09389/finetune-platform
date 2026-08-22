"""Phase C — executable DeepAgents consumer boundaries.

Red-light gates for the Pi Build isolation (C2).  The tests fall into three
families:

* RED until the Phase C isolation lands: the Pi Build import closure, the
  service-level DeepAgents construction, the neutral tool enforcement
  contract, and the consumer-matrix completeness check.
* GREEN by design (they pin existing behavior): Pi fail-closed dispatch,
  Project Chat retention, and the async-subagent Pi-parent guard.

The import-closure probe runs in a fresh subprocess so the pytest process
cannot contaminate ``sys.modules``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_ROOT = REPO_ROOT / "server"

# The Pi Build production import closure: every module the Pi dispatch path
# legitimately loads, from the HTTP-facing service down to the private
# worker transport and the Canonical Tool Gateway.
PI_ENTRY_MODULES = (
    "agent_session.service",
    "agent_session.async_subagents",
    "agent_session.failure_guard",
    "agent_session.runtime_contract",
    "agent_session.runtime_policy",
    "agent_session.tool_projection",
    "agent_session.phase_tool_router",
    "agent_session.training_tools",
    "agent_session.services.background_task_manager",
    "agent_session.services.session_lifecycle",
    "agent_session.services.approval_service",
    "agent_session.services.model_call_coordinator",
    "agent_session.services.recovery_service",
    "agent_runtime.pi_provider",
    "agent_runtime.websocket",
    "agent_runtime.tool_bridge",
    "tool_platform.gateway",
    "tool_platform.builtins.gateway_tools",
    "tool_platform.builtins.execute",
)

# Nothing in this set may be loaded — not merely "not called" — when the Pi
# Build entry modules are imported.
FORBIDDEN_PI_CLOSURE_MODULES = (
    "deepagents",
    "langgraph",
    "agent_session.deepagents_runtime",
    "agent_session.deepagents_checkpoint",
    "agent_session.deepagents_events",
    "context.deepagents",
    "tool_platform.adapters.deepagents",
)

BOUNDARY_IMPORT_MODULES = frozenset(
    {
        "agent_session.deepagents_runtime",
        "agent_session.deepagents_checkpoint",
        "agent_session.deepagents_events",
        "agent_session.deepagents_compat",
        "agent_session.platform_shell",
        "agent_session.runtime",
        "agent_session.runtime_factory",
        "agent_session.trajectory",
        "context.deepagents",
        "skills.deepagents",
        "tool_platform.adapters.deepagents",
    }
)

# In-repo DeepAgents-domain modules: importing one is enough to pull legacy
# machinery, so importers must carry a matrix owner.
FAMILY_INTERNAL_MODULES = BOUNDARY_IMPORT_MODULES

# Every production module with a runtime DeepAgents/LangGraph import must
# map to a named product owner here.  A new unclassified consumer fails the
# matrix-completeness gate.  Imports guarded by ``if TYPE_CHECKING`` are
# annotation-only and do not count (they never load at runtime).
MATRIX_OWNERS = {
    "server/agent_session/async_subagents.py": (
        "Legacy async-subagent children; Pi parents are rejected by "
        "_reject_pi_legacy_control on every entrypoint"
    ),
    "server/agent_session/deepagents_checkpoint.py": (
        "LangGraph checkpoint store for the legacy DeepAgents runtime"
    ),
    "server/agent_session/deepagents_compat.py": (
        "Torch/pytree compatibility patch for the legacy runtime's transformers "
        "models (imports nothing from the DeepAgents/LangGraph family)"
    ),
    "server/agent_session/deepagents_events.py": (
        "Legacy DeepAgents event mapper (Project Chat / legacy sessions)"
    ),
    "server/agent_session/deepagents_runtime.py": (
        "Legacy DeepAgents runtime (Project Chat, Cloud Chat, legacy sessions)"
    ),
    "server/agent_session/model_adapter.py": (
        "Shared model wiring; deepagents ProviderProfile registration is lazy"
    ),
    "server/agent_session/permission.py": (
        "Shared permission metadata; DeepAgents middleware types are lazy"
    ),
    "server/agent_session/platform_shell.py": (
        "Legacy local shell backend for the DeepAgents runtime"
    ),
    "server/agent_session/project_chat.py": (
        "Project Chat runner (Cloud Chat read-only surface)"
    ),
    "server/agent_session/runtime.py": (
        "Legacy backend/files preparation (Project Chat / legacy runtime)"
    ),
    "server/agent_session/runtime_factory.py": (
        "Legacy DeepAgents runtime factory (Project Chat / legacy dispatch)"
    ),
    "server/agent_session/runtime_policy.py": (
        "Shared runtime policy; DeepAgents VFS mount facts via agent_session.runtime"
    ),
    "server/agent_session/service.py": (
        "Legacy DeepAgents runner holder; constructed lazily on legacy paths only"
    ),
    "server/agent_session/services/background_task_manager.py": (
        "Legacy prompt fallback context pack (lazy import; Pi branch is fail-closed)"
    ),
    "server/agent_session/tool_projection.py": (
        "DeepAgents builtin tool bindings for shared projections (lazy import)"
    ),
    "server/agent_session/tool_result_limits.py": (
        "Legacy DeepAgents tool eviction defaults (lazy middleware import)"
    ),
    "server/agent_session/trajectory.py": (
        "Legacy DeepAgents trajectory guard middleware (LangChain/LangGraph types; "
        "the shared failure classifier moved to failure_guard)"
    ),
    "server/api/agents.py": (
        "Agent metadata API; skill registry description via agent_session.runtime"
    ),
    "server/api/cloud_chat.py": "Cloud Chat streaming (context pack consumer)",
    "server/context/__init__.py": "Context pack package re-exports (Cloud Chat / legacy)",
    "server/context/deepagents.py": "DeepAgents context pack builder (Cloud Chat / legacy prompts)",
    "server/skills/__init__.py": "Skills package re-exports",
    "server/skills/deepagents.py": "Declarative skills for the DeepAgents runtime",
    "server/skills/test_skills_system.py": "Skills self-check script (builtin skills dir)",
    "server/tool_platform/adapters/__init__.py": "Tool adapter package re-exports (DeepAgents contract surface)",
    "server/tool_platform/adapters/deepagents.py": (
        "DeepAgents tool contract adapter (neutral enums live in tool_platform.enforcement)"
    ),
    "server/tool_platform/builtins/execute.py": (
        "Gateway execute builtin; lazy platform_shell path rewrite for the legacy runtime"
    ),
}

_CLOSURE_PROBE = """
import json, os, sys
sys.path.insert(0, os.environ["PHASE_C_SERVER_ROOT"])
for name in json.loads(os.environ["PHASE_C_ENTRY_MODULES"]):
    __import__(name)
print(json.dumps(sorted(sys.modules)))
"""


def _probe_env(entry_modules: tuple[str, ...]) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "ENABLE_AUTH": "false",
            "ENVIRONMENT": "development",
            "JWT_SECRET_KEY": "test-secret-key-at-least-32-bytes",
            "ALLOWED_ORIGINS": "*",
            "ALLOW_LOCAL_AGENT_AUTH": "true",
            "INFERENCE_INTERNAL_API_KEY": "test-internal-inference-key-at-least-32-bytes",
            "ENABLE_EXPERIMENTAL_CAPABILITIES": "true",
            "SANDBOX_EXECUTION_MODE": "local",
            "TRAINING_EXECUTION_MODE": "worker",
            "INFERENCE_EXECUTION_MODE": "service",
            "PHASE_C_SERVER_ROOT": str(SERVER_ROOT),
            "PHASE_C_ENTRY_MODULES": json.dumps(list(entry_modules)),
        }
    )
    return env


def _loaded_modules(entry_modules: tuple[str, ...]) -> set[str]:
    probe = subprocess.run(
        [sys.executable, "-c", _CLOSURE_PROBE],
        env=_probe_env(entry_modules),
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert (
        probe.returncode == 0
    ), f"Pi entry import probe failed:\nstdout={probe.stdout[-2000:]}\nstderr={probe.stderr[-2000:]}"
    return set(json.loads(probe.stdout.strip().splitlines()[-1]))


def _forbidden_loaded(loaded: set[str]) -> list[str]:
    return sorted(
        module
        for module in loaded
        for forbidden in FORBIDDEN_PI_CLOSURE_MODULES
        if module == forbidden or module.startswith(forbidden + ".")
    )


# ---------------------------------------------------------------------------
# C2-1: Pi Build import closure (RED until the Phase C isolation).
# ---------------------------------------------------------------------------


def test_pi_build_import_closure_loads_no_deepagents_or_langgraph() -> None:
    loaded = _loaded_modules(PI_ENTRY_MODULES)

    violations = _forbidden_loaded(loaded)
    assert not violations, (
        "The Pi Build production import closure must not load any DeepAgents or "
        f"LangGraph module; found: {violations}"
    )


# ---------------------------------------------------------------------------
# C2-2: Pi Build construction boundary (RED until the runner is lazy).
# ---------------------------------------------------------------------------


def test_service_init_does_not_construct_deepagents_runner(tmp_path: Path) -> None:
    import agent_session.deepagents_runtime as deepagents_runtime_module
    import agent_session.service as service_module
    from agent_session.repository import AgentSessionRepository

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "the Pi-capable service must not construct DeepAgentsSessionRunner"
        )

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(deepagents_runtime_module, "DeepAgentsSessionRunner", _boom)
    monkeypatch.setattr(service_module, "DeepAgentsSessionRunner", _boom, raising=False)
    try:
        repository = AgentSessionRepository(str(tmp_path / "phase-c-service.db"))
        service = service_module.AgentSessionService(repository=repository)
        # The shared orchestrator receives a lazy handle, not a constructed
        # runner, so the Pi-capable service init stays DeepAgents-free.
        assert service.work_unit_orchestrator is not None
    finally:
        monkeypatch.undo()


def test_legacy_runner_is_still_reachable_for_legacy_paths(tmp_path: Path) -> None:
    import agent_session.service as service_module
    from agent_session.repository import AgentSessionRepository

    repository = AgentSessionRepository(str(tmp_path / "phase-c-legacy.db"))
    service = service_module.AgentSessionService(repository=repository)

    runner = service.deepagents_runner
    assert runner is not None
    assert hasattr(runner, "run_prompt")


# ---------------------------------------------------------------------------
# C2-3: Pi Build fail-closed boundary (pins existing behavior).
# ---------------------------------------------------------------------------


def test_explicit_pi_prompt_without_worker_fails_closed(tmp_path: Path) -> None:
    import agent_session.deepagents_runtime as deepagents_runtime_module
    import agent_session.service as service_module
    from agent_session.models import AgentPromptRequest
    from agent_session.repository import AgentSessionRepository
    from agent_session.services.background_task_manager import AgentConfigurationError

    repository = AgentSessionRepository(str(tmp_path / "phase-c-pi.db"))
    repository.create_session(
        {
            "id": "session-pi-1",
            "agent_id": "build",
            "status": "idle",
            "title": "Pi fail-closed",
            "provider": "openai",
            "model": "persisted-model",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        }
    )
    service = service_module.AgentSessionService(repository=repository)
    service.pi_runtime_provider = None

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "explicit Pi failure must not fall back to the DeepAgents runner"
        )

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(deepagents_runtime_module, "DeepAgentsSessionRunner", _boom)
    monkeypatch.setattr(service_module, "DeepAgentsSessionRunner", _boom, raising=False)
    try:
        with pytest.raises(
            AgentConfigurationError, match="Pi runtime worker is not ready"
        ):
            service.background_manager._pi_runtime_provider()

        asyncio.run(
            service.background_manager.prompt(
                "session-pi-1",
                AgentPromptRequest(content="must fail closed"),
            )
        )
        session = repository.get_session("session-pi-1")
        metadata = session.get("metadata") or {}
        assert session["status"] == "needs_manual_review"
        assert "Pi runtime worker is not ready" in str(metadata.get("latest_error"))
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# C2-4: Non-Build retention (pins existing behavior).
# ---------------------------------------------------------------------------


def test_project_chat_runner_remains_the_named_deepagents_owner() -> None:
    import agent_session.project_chat as project_chat_module

    assert hasattr(project_chat_module, "DeepAgentsProjectChatRunner")
    assert hasattr(project_chat_module, "prepare_deepagents_files")


def test_async_subagents_reject_pi_parent_sessions(tmp_path: Path) -> None:
    from agent_session.async_subagents import AsyncSubagentService
    from agent_session.repository import AgentSessionRepository

    repository = AgentSessionRepository(str(tmp_path / "phase-c-subagents.db"))
    repository.create_session(
        {
            "id": "session-pi-parent",
            "agent_id": "build",
            "status": "running",
            "title": "Pi parent",
            "provider": "openai",
            "model": "persisted-model",
            "metadata": {"runtime_provider": "pi", "task_mode": "build"},
        }
    )

    def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    service = AsyncSubagentService(
        repository,
        _noop,
        model_call=None,
        interrupt_session=_noop,
    )

    with pytest.raises(
        ValueError, match="Pi sessions do not support legacy subagent control"
    ):
        asyncio.run(
            service.start_task(
                "session-pi-parent", "build", "must not spawn a DeepAgents child"
            )
        )


# ---------------------------------------------------------------------------
# C2-5: Tool boundary (RED until the neutral enforcement contract exists).
# ---------------------------------------------------------------------------


def test_pi_tool_gateway_uses_the_neutral_enforcement_contract() -> None:
    import importlib.util

    assert importlib.util.find_spec("tool_platform.enforcement") is not None, (
        "tool_platform.enforcement must exist as the runtime-neutral home of "
        "DeepAgentsEnforcementCapability (shared by the Pi bridge, the Canonical "
        "Tool Gateway, and the DeepAgents adapter)"
    )

    import tool_platform.adapters.deepagents as adapter
    import tool_platform.enforcement as enforcement

    # The adapter re-exports the same enum object: one data source, no copy.
    assert (
        adapter.DeepAgentsEnforcementCapability
        is enforcement.DeepAgentsEnforcementCapability
    )


def test_neutral_enforcement_module_imports_no_deepagents() -> None:
    loaded = _loaded_modules(("tool_platform.enforcement",))

    assert not _forbidden_loaded(loaded)


# ---------------------------------------------------------------------------
# C2-6: Matrix completeness (RED until every production import has an owner).
# ---------------------------------------------------------------------------


def _type_checking_guarded(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and (
        (isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING")
        or (
            isinstance(node.test, ast.Attribute)
            and node.test.attr == "TYPE_CHECKING"
            and isinstance(node.test.value, ast.Name)
            and node.test.value.id == "typing"
        )
    )


def _runtime_import_targets(
    tree: ast.Module, module_path: str, *, is_package: bool
) -> set[str]:
    # For a package __init__ the relative-import base is the package itself.
    package_parts = (
        module_path.split(".")[:-1] if not is_package else module_path.split(".")
    )
    targets: set[str] = set()

    def _visit(node: ast.AST, guarded: bool) -> None:
        for child in ast.iter_child_nodes(node):
            child_guarded = guarded or _type_checking_guarded(child)
            if isinstance(child, ast.Import) and not child_guarded:
                for alias in child.names:
                    targets.add(alias.name)
            elif isinstance(child, ast.ImportFrom) and not child_guarded:
                if child.level:
                    keep = max(0, len(package_parts) - child.level + 1)
                    resolved = ".".join(
                        [
                            *package_parts[:keep],
                            *(child.module.split(".") if child.module else []),
                        ]
                    )
                else:
                    resolved = child.module or ""
                if resolved:
                    targets.add(resolved)
            _visit(child, child_guarded)

    _visit(tree, False)
    return targets


def _production_deepagents_importers() -> set[str]:
    importers: set[str] = set()
    for path in sorted(SERVER_ROOT.rglob("*.py")):
        relative = path.relative_to(REPO_ROOT).as_posix()
        if relative.startswith(("server/tests/", "server/scripts/")):
            continue
        module_path = (
            path.relative_to(SERVER_ROOT).with_suffix("").as_posix().replace("/", ".")
        )
        is_package = module_path.endswith(".__init__")
        if is_package:
            module_path = module_path[: -len(".__init__")]
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        targets = _runtime_import_targets(tree, module_path, is_package=is_package)
        imports_family = any(
            target == forbidden
            or target.startswith(forbidden + ".")
            or target in BOUNDARY_IMPORT_MODULES
            or target in FAMILY_INTERNAL_MODULES
            for target in targets
            for forbidden in ("deepagents", "langgraph")
        )
        if imports_family:
            importers.add(relative)
            continue
        # A module whose own name places it in the DeepAgents domain (event
        # mapper, context builder, adapter, skills surface) is a consumer
        # even when it currently imports nothing from the family.
        if module_path.rsplit(".", 1)[-1].startswith("deepagents"):
            importers.add(relative)
    return importers


def test_every_production_deepagents_import_has_a_named_owner() -> None:
    importers = _production_deepagents_importers()

    unclassified = sorted(importers - set(MATRIX_OWNERS))
    stale = sorted(set(MATRIX_OWNERS) - importers)

    assert not unclassified, (
        "Production modules with DeepAgents/LangGraph imports must have a named "
        f"owner in MATRIX_OWNERS (docs/architecture/deepagents-consumer-matrix.md): "
        f"unclassified={unclassified}"
    )
    assert not stale, (
        "MATRIX_OWNERS entries without a live import are stale and must be pruned: "
        f"{stale}"
    )
