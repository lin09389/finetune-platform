"""Task 4 characterization tests for Pi's fail-closed tool projection."""

from __future__ import annotations

from agent_runtime.tool_bridge import (
    PI_READ_ONLY_TOOL_NAMES,
    PI_SESSION_TOOL_NAMES,
    compile_pi_tool_projection,
)


def _session_metadata(**values: object) -> dict[str, object]:
    metadata: dict[str, object] = {
        "runtime_provider": "pi",
        "task_mode": "build",
    }
    metadata.update(values)
    return metadata


def test_blocked_projection_exposes_zero_tools() -> None:
    projection = compile_pi_tool_projection(
        _session_metadata(
            tool_projection={
                "application": "blocked",
                "allowed_tools": ["workspace.read_file"],
            }
        )
    )

    assert projection.blocked is True
    assert projection.tool_names == ()
    assert projection.schemas == ()


def test_explicit_empty_projection_exposes_zero_tools_without_defaulting() -> None:
    projection = compile_pi_tool_projection(
        _session_metadata(
            tool_projection={
                "application": "controlled",
                "allowed_tools": [],
            }
        )
    )

    assert projection.blocked is False
    assert projection.tool_names == ()
    assert projection.schemas == ()


def test_pi_projection_is_read_only_and_never_includes_default_mutation_tools() -> None:
    projection = compile_pi_tool_projection(_session_metadata())

    expected = (*PI_READ_ONLY_TOOL_NAMES, *PI_SESSION_TOOL_NAMES)
    assert set(projection.tool_names) == set(expected)
    assert "workspace.write_file" not in projection.tool_names
    assert "workspace.edit_file" not in projection.tool_names
    assert "execute" not in projection.tool_names
    assert all(schema["name"] in expected for schema in projection.schemas)


def test_pi_train_or_hybrid_projection_is_empty() -> None:
    for task_mode in ("train", "hybrid"):
        projection = compile_pi_tool_projection(
            {
                "runtime_provider": "pi",
                "task_mode": task_mode,
            }
        )
        assert projection.tool_names == ()
        assert projection.blocked is True
