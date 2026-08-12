"""Strict, public-only Workbench projection for ``agent.client.v2``.

This is deliberately a small read model.  It freezes only facts that the
public Workbench can safely consume; unavailable Pi facts are explicit rather
than guessed from private runtime state.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from .contracts import FORBIDDEN_SECRET_FIELD_NAMES

WORKBENCH_PROJECTION_SCHEMA_VERSION: Final = "agent.pi.workbench.projection.v2"
MAX_WORKBENCH_TIMELINE_ITEMS: Final = 32

_STATUSES: Final = frozenset(
    {
        "idle",
        "running",
        "waiting_permission",
        "waiting_approval",
        "verifying",
        "repairing",
        "needs_manual_review",
        "interrupted",
        "completed",
        "failed",
    }
)
_AVAILABILITY: Final = frozenset({"available", "unavailable"})
_DECISIONS: Final = ("approve", "reject")
_ID_CHARS: Final = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")


class WorkbenchProjectionError(ValueError):
    """A public projection is incomplete, private, or outside this version."""


def _exact(value: Mapping[str, Any], required: set[str]) -> None:
    if set(value) != required:
        raise WorkbenchProjectionError("Workbench projection fields are not exact")


def _id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 200 or any(char not in _ID_CHARS for char in value):
        raise WorkbenchProjectionError("Workbench projection identifier is invalid")
    return value


def _text(value: Any, *, max_bytes: int = 10_000) -> str:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > max_bytes:
        raise WorkbenchProjectionError("Workbench projection text is invalid")
    return value


def _public_value(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in FORBIDDEN_SECRET_FIELD_NAMES or "reasoning" in normalized:
                raise WorkbenchProjectionError("private fields are forbidden in a Workbench projection")
            _public_value(nested)
    elif isinstance(value, list | tuple):
        for nested in value:
            _public_value(nested)
    elif isinstance(value, str) and (value.startswith("/") or ":\\" in value):
        raise WorkbenchProjectionError("absolute private paths are forbidden in a Workbench projection")


def _availability(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise WorkbenchProjectionError("availability partition must be an object")
    _exact(value, {"availability"})
    availability = value.get("availability")
    if availability not in _AVAILABILITY:
        raise WorkbenchProjectionError("availability value is invalid")
    return {"availability": str(availability)}


def _sequence(value: Any, *, allow_negative_one: bool = False) -> int:
    minimum = -1 if allow_negative_one else 0
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise WorkbenchProjectionError("Workbench projection sequence is invalid")
    return value


def _digest(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise WorkbenchProjectionError("Workbench projection digest is invalid")
    return value


def _timeline(value: Any, *, projection_sequence: int) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise WorkbenchProjectionError("timeline partition must be an object")
    _exact(value, {"availability", "cursor", "before_sequence", "truncated", "items"})
    if value.get("availability") != "available" or _sequence(value.get("cursor"), allow_negative_one=True) != projection_sequence:
        raise WorkbenchProjectionError("timeline partition is invalid")
    before_sequence = value.get("before_sequence")
    if before_sequence is not None:
        before_sequence = _sequence(before_sequence)
    if not isinstance(value.get("truncated"), bool) or not isinstance(value.get("items"), list):
        raise WorkbenchProjectionError("timeline window is invalid")
    items = value["items"]
    if len(items) > MAX_WORKBENCH_TIMELINE_ITEMS:
        raise WorkbenchProjectionError("timeline window exceeds its bound")
    if bool(value["truncated"]) != (before_sequence is not None):
        raise WorkbenchProjectionError("timeline truncation marker is invalid")
    checked: list[dict[str, Any]] = []
    previous = -1
    for raw in items:
        if not isinstance(raw, Mapping):
            raise WorkbenchProjectionError("timeline item must be an object")
        _exact(raw, {"sequence", "event_type", "message", "payload_digest", "projection_sequence"})
        sequence = _sequence(raw.get("sequence"))
        if sequence <= previous or sequence > projection_sequence:
            raise WorkbenchProjectionError("timeline item sequence is invalid")
        item_projection_sequence = _sequence(raw.get("projection_sequence"))
        if item_projection_sequence != sequence:
            raise WorkbenchProjectionError("timeline item projection identity is invalid")
        checked.append(
            {
                "sequence": sequence,
                "event_type": _text(raw.get("event_type"), max_bytes=200),
                "message": _text(raw.get("message")),
                "payload_digest": _digest(raw.get("payload_digest")),
                "projection_sequence": item_projection_sequence,
            }
        )
        previous = sequence
    if before_sequence is not None and (not checked or before_sequence >= checked[0]["sequence"]):
        raise WorkbenchProjectionError("timeline before_sequence is invalid")
    return {
        "availability": "available",
        "cursor": projection_sequence,
        "before_sequence": before_sequence,
        "truncated": bool(value["truncated"]),
        "items": checked,
    }


def _pending_approval(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise WorkbenchProjectionError("pending approval must be an object")
    _exact(value, {"part_id", "allowed_decisions", "tool"})
    decisions = value.get("allowed_decisions")
    if decisions != list(_DECISIONS):
        raise WorkbenchProjectionError("pending approval decisions are invalid")
    tool = value.get("tool")
    if not isinstance(tool, Mapping):
        raise WorkbenchProjectionError("pending approval tool must be an object")
    _exact(tool, {"name", "summary"})
    return {
        "part_id": _id(value.get("part_id")),
        "allowed_decisions": list(_DECISIONS),
        "tool": {"name": _text(tool.get("name"), max_bytes=200), "summary": _text(tool.get("summary"))},
    }


def validate_workbench_projection(value: Any) -> dict[str, Any]:
    """Return one exact v2 projection or raise without echoing unsafe input."""

    if not isinstance(value, Mapping):
        raise WorkbenchProjectionError("Workbench projection must be an object")
    _exact(
        value,
        {
            "schema_version", "status", "terminal", "recovery", "timeline",
            "pending_approval", "queues", "session_tree", "compaction", "goal",
            "context", "provenance",
        },
    )
    if value.get("schema_version") != WORKBENCH_PROJECTION_SCHEMA_VERSION:
        raise WorkbenchProjectionError("Workbench projection version is unsupported")
    if value.get("status") not in _STATUSES:
        raise WorkbenchProjectionError("Workbench projection status is invalid")
    terminal = value.get("terminal")
    if terminal is not None:
        if not isinstance(terminal, Mapping):
            raise WorkbenchProjectionError("terminal partition must be null or an object")
        _exact(terminal, {"status", "reason_code"})
        if terminal.get("status") not in {"completed", "failed", "interrupted", "needs_manual_review"}:
            raise WorkbenchProjectionError("terminal status is invalid")
        _text(terminal.get("reason_code"), max_bytes=100)
    recovery = _availability(value.get("recovery"))
    projection_sequence = _sequence(value.get("timeline", {}).get("cursor") if isinstance(value.get("timeline"), Mapping) else None, allow_negative_one=True)
    timeline = _timeline(value.get("timeline"), projection_sequence=projection_sequence)
    queues = value.get("queues")
    if not isinstance(queues, Mapping):
        raise WorkbenchProjectionError("queue partition must be an object")
    _exact(queues, {"steering", "follow_up"})
    if queues.get("steering") != [] or queues.get("follow_up") != []:
        raise WorkbenchProjectionError("queue facts are unavailable and must be empty")
    checked = {
        "schema_version": WORKBENCH_PROJECTION_SCHEMA_VERSION,
        "status": str(value["status"]),
        "terminal": None if terminal is None else {"status": str(terminal["status"]), "reason_code": _text(terminal["reason_code"], max_bytes=100)},
        "recovery": recovery,
        "timeline": timeline,
        "pending_approval": _pending_approval(value.get("pending_approval")),
        "queues": {"steering": [], "follow_up": []},
        "session_tree": _availability(value.get("session_tree")),
        "compaction": _availability(value.get("compaction")),
        "goal": _availability(value.get("goal")),
        "context": _availability(value.get("context")),
        "provenance": _availability(value.get("provenance")),
    }
    _public_value(checked)
    return checked


def normalize_workbench_projection(
    source: Mapping[str, Any],
    *,
    sequence: int = -1,
    timeline: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create the exact v2 public projection from the tiny trusted write input."""

    if not isinstance(source, Mapping) or set(source) - {"status", "pending_approval", "terminal"}:
        raise WorkbenchProjectionError("Workbench projection source fields are not supported")
    status = source.get("status", "idle")
    terminal = source.get("terminal")
    if terminal is None and status in {"completed", "failed", "interrupted", "needs_manual_review"}:
        terminal = {"status": status, "reason_code": "terminal"}
    return validate_workbench_projection(
        {
            "schema_version": WORKBENCH_PROJECTION_SCHEMA_VERSION,
            "status": status,
            "terminal": terminal,
            "recovery": {"availability": "unavailable"},
            "timeline": timeline or {
                "availability": "available",
                "cursor": sequence,
                "before_sequence": None,
                "truncated": False,
                "items": [],
            },
            "pending_approval": source.get("pending_approval"),
            "queues": {"steering": [], "follow_up": []},
            "session_tree": {"availability": "unavailable"},
            "compaction": {"availability": "unavailable"},
            "goal": {"availability": "unavailable"},
            "context": {"availability": "unavailable"},
            "provenance": {"availability": "unavailable"},
        }
    )


__all__ = [
    "WORKBENCH_PROJECTION_SCHEMA_VERSION",
    "MAX_WORKBENCH_TIMELINE_ITEMS",
    "WorkbenchProjectionError",
    "normalize_workbench_projection",
    "validate_workbench_projection",
]
