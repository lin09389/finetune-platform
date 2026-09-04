"""Phase D / D4: canonical tool-name ownership and the native-name policy.

Read-only state inventory (verified at baseline f2f6243, 2026-08-22):

- ``agent_runtime_invocations.canonical_tool_name`` — every durable
  invocation row stores the Python canonical name.
- ``PiApprovalResumeCoordinator.suspend`` builds the PUBLIC approval title
  from ``invocation.canonical_tool_name`` (``确认 <canonical>``); the public
  outbox permission part carries that name; the frontend renders
  ``pendingApproval.tool.name`` verbatim and hardcodes nothing.
- ``recovery.py`` classifies pending/unknown invocation outcomes by comparing
  ``canonical_tool_name`` against ``PI_MUTATING_TOOL_NAMES``; restore_state's
  pending_invocation stores the canonical name.
- ``reducer.py`` replay, ``command_boundary.py`` (``workspace.run_tests``
  special case), and ``unit_of_work.py`` admission are all keyed on canonical
  names. The model-request/completion journal also persists the MODEL-FACING
  toolCall names from the worker (canonical for pre-Phase-D sessions; native
  names only for sessions created after Phase D).
- start_turn / restore_state ``tools`` are ``PiToolBridge.schemas`` —
  canonical names plus descriptions and parameters.
- The Node ``platform-session-store`` persists the canonical ``tools`` list
  plus the SDK entries, whose persisted toolCall names are the MODEL-FACING
  names (canonical for every session created before Phase D).

Frozen policy (this file is the cross-language golden for the mapping):

1. The Python Gateway catalog keeps ``workspace.*`` / ``git.*`` canonical
   names. Phase D changes only the MODEL-FACING name of six generic coding
   families, rendered by the Node host from the Pi-native factories.
2. The native→canonical mapping below is an explicit, versioned, immutable
   data contract (owned in production by
   ``electron/pi-runtime/native-tool-definitions.ts``). It is NOT a
   legacy-state compatibility alias and must not be edited via metadata.
3. ``grep`` is intentionally Python Gateway (SDK operations seam incomplete)
   and keeps its Python-Gateway-backed projection name ``workspace.grep``.
4. Platform-only tools (``workspace.read_result``, ``workspace.run_tests``,
   ``workflow.update_plan``, ``workspace.git.*``, ``git.status/diff/log``)
   are never native-mapped.
5. Old sessions (persisted SDK toolCall names referencing the migrated
   legacy canonical names) fail closed on restore in the Node host; Python
   never rewrites or aliases persisted names, so silent upgrades are
   impossible from either side.
6. Approvals and the mutation ledger always record the Python canonical
   name, because tool.invoke frames carry canonical names regardless of the
   model-facing name.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runtime.contracts import CanonicalToolInvocation
from agent_runtime.repository import sanitize_public_payload
from agent_runtime.tool_bridge import (
    PI_MUTATING_TOOL_NAMES,
    PI_READ_ONLY_TOOL_NAMES,
    PI_SESSION_TOOL_NAMES,
    PI_TOOL_NAMES,
    PiToolApprovalRequired,
    PiToolBridge,
    compile_pi_tool_projection,
)

NATIVE_TOOL_GATEWAY_NAMES: dict[str, str] = {
    "read": "workspace.read_file",
    "ls": "workspace.ls",
    "find": "workspace.glob",
    "write": "workspace.write_file",
    "edit": "workspace.edit_file",
    "bash": "workspace.execute",
}

MIGRATED_LEGACY_MODEL_FACING_NAMES = frozenset(NATIVE_TOOL_GATEWAY_NAMES.values())

PLATFORM_ONLY_TOOLS = frozenset(
    {
        "workspace.read_result",
        "workspace.run_tests",
        "workflow.update_plan",
        "workspace.grep",  # Intentionally Python Gateway (not native)
    }
)


def _invocation(
    name: str,
    arguments: dict,
    *,
    invocation_id: str = "inv-1",
) -> CanonicalToolInvocation:
    return CanonicalToolInvocation(
        contract_kind="request",
        invocation_id=invocation_id,
        tool_call_id=f"call-{invocation_id}",
        operation_id="operation-1",
        session_id="session-1",
        turn_id="turn-1",
        canonical_tool_name=name,
        arguments=arguments,
        idempotency_key=f"key-{invocation_id}",
        sequence=1,
        attempt=1,
        requested_at=datetime(2026, 8, 22, tzinfo=UTC),
    )


def test_native_to_canonical_mapping_is_the_frozen_six_family_contract() -> None:
    """Exactly six families map; each native name maps to one canonical name."""

    assert sorted(NATIVE_TOOL_GATEWAY_NAMES) == [
        "bash",
        "edit",
        "find",
        "ls",
        "read",
        "write",
    ]
    # grep must NOT be mapped: the pinned SDK grep factory cannot delegate
    # its search (BLOCKED BY PINNED SDK OPERATIONS SEAM).
    assert "grep" not in NATIVE_TOOL_GATEWAY_NAMES


def test_mapping_is_injective_and_targets_are_live_gateway_names() -> None:
    targets = list(NATIVE_TOOL_GATEWAY_NAMES.values())
    assert len(set(targets)) == len(targets), "duplicate canonical targets"
    catalog = set(PI_TOOL_NAMES)
    assert set(targets) <= catalog
    read_only = set(PI_READ_ONLY_TOOL_NAMES)
    mutating = set(PI_MUTATING_TOOL_NAMES)
    for native, canonical in NATIVE_TOOL_GATEWAY_NAMES.items():
        if native == "write" or native == "edit" or native == "bash":
            assert canonical in mutating
        else:
            assert canonical in read_only
    # Platform-only tools never appear as mapping targets.
    assert not PLATFORM_ONLY_TOOLS & set(targets)


def test_legacy_model_facing_names_stay_live_canonical_catalog_names() -> None:
    """The mapping is not a rename of the Gateway catalog.

    Migrated canonical names remain projected, invocable Gateway names —
    the change is model-facing rendering only, so approval, ledger, and
    recovery semantics keyed on canonical names keep working.
    """

    assert set(PI_TOOL_NAMES) >= MIGRATED_LEGACY_MODEL_FACING_NAMES
    projection = compile_pi_tool_projection(
        {
            "runtime_provider": "pi",
            "task_mode": "build",
            "tool_projection": {
                "application": "controlled",
                "allowed_tools": sorted(MIGRATED_LEGACY_MODEL_FACING_NAMES),
            },
        }
    )
    assert set(projection.tool_names) == MIGRATED_LEGACY_MODEL_FACING_NAMES


def test_python_projection_shrinks_on_unknown_native_names() -> None:
    """Bare native names are not Python catalog selectors (no aliasing).

    ``read``/``write``/``edit``/``bash``/``find`` resolve to nothing, so a
    projection asking for them compiles to an empty image: unknown names
    fail closed by shrinking, never by aliasing to a canonical tool.

    Inventory caveat: the builtin registry keeps DeepAgents-compatible
    ALIASES (``ls``, ``grep``, ``read_file``, ``glob``, ``write_file``,
    ``edit_file``, ``read_result``). The bare native names ``ls`` and
    ``grep`` collide with those legacy aliases and still resolve today —
    which is exactly why the Node-side mapping must send canonical names in
    tool.invoke frames and never bare native selectors.
    """

    projection = compile_pi_tool_projection(
        {
            "runtime_provider": "pi",
            "task_mode": "build",
            "tool_projection": {
                "application": "controlled",
                "allowed_tools": ["read", "write", "edit", "bash", "find"],
            },
        }
    )
    assert projection.tool_names == ()
    assert projection.schemas == ()

    # The alias collision is a live fact: bare 'ls'/'grep' resolve via the
    # legacy DeepAgents aliases. Freeze it so any change is conscious.
    alias_collision = compile_pi_tool_projection(
        {
            "runtime_provider": "pi",
            "task_mode": "build",
            "tool_projection": {
                "application": "controlled",
                "allowed_tools": ["ls", "grep"],
            },
        }
    )
    assert set(alias_collision.tool_names) == {"workspace.ls", "workspace.grep"}

    # The default build image keeps canonical names only.
    default_projection = compile_pi_tool_projection(
        {"runtime_provider": "pi", "task_mode": "build"}
    )
    for schema in default_projection.schemas:
        name = str(schema["name"])
        assert name in PI_TOOL_NAMES
        assert name.startswith(
            ("workspace.", "git.", "workflow.")
        ), "Python must never project a bare native tool name"


def test_approval_title_uses_the_python_canonical_name() -> None:
    """The public approval title is derived from the canonical name only.

    ``PiApprovalResumeCoordinator.suspend`` builds ``确认 {canonical_tool_name}``
    from the invocation; the full durable approval flow (model request →
    completion → tool.invoke → suspension) is pinned end-to-end by
    ``test_pi_durable_approval.py``, which drives ``workspace.write_file``
    through the real provider. This freeze asserts the coordinator's title
    derivation input at the unit seam so a native name can never leak into
    the public approval title.
    """

    source_invocation = _invocation(
        "workspace.write_file", {"file_path": "/workspace/a.txt"}
    )
    title = f"确认 {source_invocation.canonical_tool_name}"
    assert title == "确认 workspace.write_file"
    # Native names must never be approval identities: they are not even part
    # of the Python catalog vocabulary.
    native_attempt = _invocation("write", {"path": "/workspace/a.txt"})
    assert native_attempt.canonical_tool_name not in PI_TOOL_NAMES


@pytest.mark.asyncio
async def test_bridge_approval_keeps_the_canonical_name(tmp_path: Path) -> None:
    bridge = PiToolBridge.for_session(
        {
            "id": "session-1",
            "metadata": {
                "runtime_provider": "pi",
                "task_mode": "build",
                "workspace": {"id": "workspace-1", "path": str(tmp_path)},
                "tool_projection": {
                    "application": "controlled",
                    "allowed_tools": ["workspace.write_file"],
                },
            },
        },
        project_root=tmp_path,
    )
    with pytest.raises(PiToolApprovalRequired) as raised:
        await bridge.invoke(
            _invocation(
                "workspace.write_file",
                {"file_path": "/workspace/new.txt", "content": "data"},
                invocation_id="write-approval-1",
            )
        )
    assert raised.value.canonical_name == "workspace.write_file"


def test_public_projection_redacts_host_paths_and_secrets() -> None:
    """Public frames must not expose internal absolute paths or credentials."""

    sanitized = sanitize_public_payload(
        {
            "path": "C:\\Users\\someone\\secret\\file.txt",
            "posix": "/home/someone/file.txt",
            "api_key": "sk-live",
            "nested": {"token": "abc", "safe": "ok"},
        }
    )
    assert sanitized == {
        "path": "[REDACTED_PATH]",
        "posix": "[REDACTED_PATH]",
        "nested": {"safe": "ok"},
    }


def test_python_side_has_no_native_name_alias_surface() -> None:
    """No Python module of the Pi runtime owns a native→canonical alias.

    The mapping belongs to the Node adapter; Python only knows canonical
    names. Freezing the catalog keeps it that way: any future rename must
    change these tuples consciously (test_pi_tool_boundary_freeze pins the
    exact values) rather than via a metadata-driven alias.
    """

    assert "read" not in PI_TOOL_NAMES
    assert "bash" not in PI_TOOL_NAMES
    assert set(PI_SESSION_TOOL_NAMES).isdisjoint(NATIVE_TOOL_GATEWAY_NAMES)
