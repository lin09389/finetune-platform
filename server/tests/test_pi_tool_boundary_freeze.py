"""Phase D baseline freeze for the Pi Build tool boundary.

These tests intentionally snapshot the pre-native-tool contract that Phase D
starts from: the canonical tool-name taxonomy, the platform-only
classification, and the fail-closed approval policy for mutations. They are
the D0 boundary baseline — a Phase D change may only alter these snapshots
through an explicit, reviewed commit, never silently.
"""

from __future__ import annotations

from agent_runtime.tool_bridge import (
    PI_COMMAND_TOOL_NAMES,
    PI_GIT_TOOL_NAMES,
    PI_MUTATING_TOOL_NAMES,
    PI_READ_ONLY_TOOL_NAMES,
    PI_SESSION_TOOL_NAMES,
    PI_TOOL_NAMES,
    compile_pi_tool_projection,
)
from tool_platform.builtins import platform_builtin_registry_singleton


def test_pi_tool_name_taxonomy_snapshot() -> None:
    """Freeze the exact canonical names the Gateway catalog exposes to Pi."""

    assert PI_READ_ONLY_TOOL_NAMES == (
        "workspace.ls",
        "workspace.read_file",
        "workspace.glob",
        "workspace.grep",
        "workspace.read_result",
        "git.status",
        "git.diff",
        "git.log",
    )
    assert PI_SESSION_TOOL_NAMES == ("workflow.update_plan",)
    assert PI_MUTATING_TOOL_NAMES == (
        "workspace.write_file",
        "workspace.edit_file",
        "workspace.execute",
        "workspace.run_tests",
        "workspace.git.stage",
        "workspace.git.unstage",
        "workspace.git.branch_create",
        "workspace.git.branch_switch",
        "workspace.git.branch_delete",
        "workspace.git.commit",
        "workspace.git.discard",
        "workspace.git.recovery_restore",
    )
    assert PI_COMMAND_TOOL_NAMES == ("workspace.execute", "workspace.run_tests")
    assert (
        tuple(
            name for name in PI_MUTATING_TOOL_NAMES if name.startswith("workspace.git.")
        )
        == PI_GIT_TOOL_NAMES
    )
    assert (
        *PI_READ_ONLY_TOOL_NAMES,
        *PI_SESSION_TOOL_NAMES,
        *PI_MUTATING_TOOL_NAMES,
    ) == PI_TOOL_NAMES


def test_taxonomy_sets_are_disjoint_and_ordered() -> None:
    read_only = set(PI_READ_ONLY_TOOL_NAMES)
    mutating = set(PI_MUTATING_TOOL_NAMES)
    session = set(PI_SESSION_TOOL_NAMES)
    assert not read_only & mutating
    assert not read_only & session
    assert not mutating & session
    assert len(set(PI_TOOL_NAMES)) == len(PI_TOOL_NAMES)
    assert set(PI_COMMAND_TOOL_NAMES) <= mutating


def test_platform_only_tools_stay_outside_generic_coding_families() -> None:
    """Platform-only tools remain projection-driven, never native factories.

    ``workspace.read_result``, ``workspace.run_tests``, ``workflow.update_plan``
    and the typed ``workspace.git.*`` family are platform concepts with no
    Pi-native generic coding equivalent. Phase D must keep them classified
    exactly as they are today.
    """

    platform_only = {
        "workspace.read_result",
        "workspace.run_tests",
        "workflow.update_plan",
        *PI_GIT_TOOL_NAMES,
    }
    assert platform_only <= set(PI_TOOL_NAMES)
    # Every platform-only tool is either a session tool, a git tool, or the
    # managed result-reference reader; none of them may silently migrate into
    # the generic read-only set.
    generic_read_only = set(PI_READ_ONLY_TOOL_NAMES) - {"workspace.read_result"}
    assert not platform_only & generic_read_only


def test_every_generic_pi_name_resolves_in_gateway_registry() -> None:
    """Every projected generic name has a real Gateway builtin definition.

    This pins the execution half of the chain: the names the Electron worker
    receives must resolve to a registered Gateway handler definition, so a
    tool.invoke frame can never name a phantom tool.
    """

    registry = platform_builtin_registry_singleton()
    generic_names = [
        name
        for name in PI_TOOL_NAMES
        if name not in PI_SESSION_TOOL_NAMES
        and name not in PI_GIT_TOOL_NAMES
        and name != "workspace.run_tests"
    ]
    assert generic_names
    for name in generic_names:
        definition = registry.resolve(name)
        assert definition is not None, f"{name} must resolve in the Gateway registry"
        assert definition.meta.canonical_name == name


def test_default_build_projection_is_read_only_plus_session_tools() -> None:
    """Freeze the default (no explicit selectors) projection image."""

    projection = compile_pi_tool_projection(
        {"runtime_provider": "pi", "task_mode": "build"}
    )
    assert projection.tool_names == (
        "workspace.ls",
        "workspace.read_file",
        "workspace.glob",
        "workspace.grep",
        "workspace.read_result",
        "git.status",
        "git.diff",
        "git.log",
        "workflow.update_plan",
    )
    assert projection.blocked is False
    assert len(projection.schemas) == len(projection.tool_names)
    for name, schema in zip(projection.tool_names, projection.schemas, strict=True):
        assert schema["name"] == name
        assert schema["description"]
        assert isinstance(schema["parameters"], dict)
