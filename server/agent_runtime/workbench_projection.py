"""Strict, public-only Workbench projection for ``agent.client.v2``.

This is deliberately a small read model.  It freezes only facts that the
public Workbench can safely consume; unavailable Pi facts are explicit rather
than guessed from private runtime state.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any, Final

from .contracts import FORBIDDEN_SECRET_FIELD_NAMES

WORKBENCH_PROJECTION_SCHEMA_VERSION: Final = "agent.pi.workbench.projection.v2"
MAX_WORKBENCH_TIMELINE_ITEMS: Final = 32
MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES: Final = 16_384
MAX_WORKBENCH_TIMELINE_BYTES: Final = 524_288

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
_ABSOLUTE_HOST_PATH: Final = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"']+|\\\\[^\\\s\"']+\\[^\s\"']+|/(?:Users|home|var|tmp|etc|workspace)/[^\s\"']+)"
)
_MAX_SAFE_INTEGER: Final = 9_007_199_254_740_991
CODING_WORKBENCH_EVENT_TYPES: Final = frozenset(
    {
        "conversation.user.recorded.v1",
        "conversation.assistant.delta.v1",
        "conversation.assistant.completed.v1",
        "conversation.turn.completed.v1",
        "workflow.plan.updated.v1",
        "command.started.v1",
        "command.completed.v1",
        "test.completed.v1",
        "workspace.diff.changed.v1",
        "workspace.git.changed.v1",
    }
)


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


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise WorkbenchProjectionError("Workbench projection contains an unsupported public value") from exc


def _json_bytes(value: Any) -> int:
    return len(_canonical_json(value).encode("utf-8"))


def _public_value(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if not isinstance(key, str):
                raise WorkbenchProjectionError("public Workbench object keys must be strings")
            normalized = str(key).lower().replace("-", "_")
            if normalized in FORBIDDEN_SECRET_FIELD_NAMES or "reasoning" in normalized:
                raise WorkbenchProjectionError("private fields are forbidden in a Workbench projection")
            _public_value(nested)
    elif isinstance(value, list | tuple):
        for nested in value:
            _public_value(nested)
    elif isinstance(value, str):
        if _ABSOLUTE_HOST_PATH.search(value):
            raise WorkbenchProjectionError("absolute private paths are forbidden in a Workbench projection")
    elif value is None or isinstance(value, bool):
        return
    elif isinstance(value, int):
        if not -_MAX_SAFE_INTEGER <= value <= _MAX_SAFE_INTEGER:
            raise WorkbenchProjectionError("public Workbench integer exceeds the wire-safe range")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise WorkbenchProjectionError("public Workbench number must be finite")
    else:
        raise WorkbenchProjectionError("Workbench projection contains an unsupported public value")


def validate_public_event_payload(value: Any) -> dict[str, Any]:
    """Return one strict JSON public payload within the per-event wire budget."""

    if not isinstance(value, Mapping):
        raise WorkbenchProjectionError("public event payload must be an object")
    _public_value(value)
    encoded = _canonical_json(value)
    if len(encoded.encode("utf-8")) > MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES:
        raise WorkbenchProjectionError("public event payload exceeds its byte limit")
    decoded = json.loads(encoded)
    if not isinstance(decoded, dict):  # pragma: no cover - guarded by Mapping above
        raise WorkbenchProjectionError("public event payload must remain an object")
    return decoded


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise WorkbenchProjectionError("Workbench event boolean is invalid")
    return value


def _integer(value: Any, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= _MAX_SAFE_INTEGER:
        raise WorkbenchProjectionError("Workbench event integer is invalid")
    return value


def validate_coding_workbench_event(event_type: str, value: Any) -> dict[str, Any]:
    """Validate one exact, versioned public Coding Workbench event payload."""

    if event_type not in CODING_WORKBENCH_EVENT_TYPES:
        raise WorkbenchProjectionError("unknown Coding Workbench event type")
    payload = validate_public_event_payload(value)

    if event_type == "conversation.user.recorded.v1":
        _exact(payload, {"message_id", "turn_id", "text"})
        _id(payload["message_id"])
        _id(payload["turn_id"])
        _text(payload["text"])
    elif event_type == "conversation.assistant.delta.v1":
        _exact(payload, {"message_id", "turn_id", "chunk_index", "text", "completed"})
        _id(payload["message_id"])
        _id(payload["turn_id"])
        _integer(payload["chunk_index"])
        _text(payload["text"])
        if _bool(payload["completed"]):
            raise WorkbenchProjectionError("assistant delta cannot be completed")
    elif event_type == "conversation.assistant.completed.v1":
        _exact(payload, {"message_id", "turn_id", "chunk_count"})
        _id(payload["message_id"])
        _id(payload["turn_id"])
        _integer(payload["chunk_count"])
    elif event_type == "conversation.turn.completed.v1":
        _exact(payload, {"turn_id", "final_message_id"})
        _id(payload["turn_id"])
        _id(payload["final_message_id"])
    elif event_type == "workflow.plan.updated.v1":
        _exact(payload, {"plan_id", "steps"})
        _id(payload["plan_id"])
        steps = payload["steps"]
        if not isinstance(steps, list) or len(steps) > 12:
            raise WorkbenchProjectionError("Workbench plan steps are invalid")
        active = 0
        for step in steps:
            if not isinstance(step, Mapping):
                raise WorkbenchProjectionError("Workbench plan step must be an object")
            _exact(step, {"step_id", "text", "status"})
            _id(step["step_id"])
            _text(step["text"])
            if step["status"] not in {"pending", "in_progress", "completed"}:
                raise WorkbenchProjectionError("Workbench plan step status is invalid")
            active += int(step["status"] == "in_progress")
        if active > 1:
            raise WorkbenchProjectionError("Workbench plan may have at most one active step")
    elif event_type in {"command.started.v1", "command.completed.v1"}:
        required = {"command_id", "command", "cwd_label"}
        if event_type == "command.completed.v1":
            required |= {"exit_code", "duration_ms"}
        _exact(payload, required)
        _id(payload["command_id"])
        _text(payload["command"])
        _text(payload["cwd_label"], max_bytes=500)
        if event_type == "command.completed.v1":
            _integer(payload["exit_code"])
            _integer(payload["duration_ms"])
    elif event_type == "test.completed.v1":
        _exact(payload, {"test_id", "label", "status", "duration_ms", "summary"})
        _id(payload["test_id"])
        _text(payload["label"])
        _integer(payload["duration_ms"])
        _text(payload["summary"])
        if payload["status"] not in {"passed", "failed", "skipped"}:
            raise WorkbenchProjectionError("Workbench test status is invalid")
    elif event_type == "workspace.diff.changed.v1":
        _exact(payload, {"revision", "files", "truncated"})
        _id(payload["revision"])
        _bool(payload["truncated"])
        files = payload["files"]
        if not isinstance(files, list) or len(files) > 500:
            raise WorkbenchProjectionError("Workbench diff files are invalid")
        for item in files:
            if not isinstance(item, Mapping):
                raise WorkbenchProjectionError("Workbench diff file must be an object")
            _exact(item, {"path", "status", "additions", "deletions"})
            _text(item["path"], max_bytes=1000)
            _integer(item["additions"])
            _integer(item["deletions"])
            if item["status"] not in {"added", "modified", "deleted", "renamed", "untracked"}:
                raise WorkbenchProjectionError("Workbench diff status is invalid")
    else:
        _exact(payload, {"branch", "ahead", "behind", "dirty"})
        _text(payload["branch"], max_bytes=500)
        _integer(payload["ahead"])
        _integer(payload["behind"])
        _bool(payload["dirty"])
    return payload


def public_event_payload_digest(*, event_type: str, message: str, payload: Mapping[str, Any]) -> str:
    """Digest the exact public event object shared by outbox and timeline."""

    checked_payload = validate_public_event_payload(payload)
    return hashlib.sha256(
        _canonical_json(
            {"event_type": event_type, "message": message, "payload": checked_payload}
        ).encode("utf-8")
    ).hexdigest()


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


def _timeline_item(raw: Any, *, projection_sequence: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise WorkbenchProjectionError("timeline item must be an object")
    _exact(raw, {"sequence", "event_type", "message", "payload", "payload_digest", "projection_sequence"})
    sequence = _sequence(raw.get("sequence"))
    if sequence > projection_sequence:
        raise WorkbenchProjectionError("timeline item sequence is invalid")
    item_projection_sequence = _sequence(raw.get("projection_sequence"))
    if item_projection_sequence != sequence:
        raise WorkbenchProjectionError("timeline item projection identity is invalid")
    event_type = _text(raw.get("event_type"), max_bytes=200)
    message = _text(raw.get("message"))
    payload = validate_public_event_payload(raw.get("payload"))
    if event_type in CODING_WORKBENCH_EVENT_TYPES:
        payload = validate_coding_workbench_event(event_type, payload)
    digest = _digest(raw.get("payload_digest"))
    if digest != public_event_payload_digest(
        event_type=event_type,
        message=message,
        payload=payload,
    ):
        raise WorkbenchProjectionError("timeline payload digest does not match its public event")
    return {
        "sequence": sequence,
        "event_type": event_type,
        "message": message,
        "payload": payload,
        "payload_digest": digest,
        "projection_sequence": item_projection_sequence,
    }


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
        item = _timeline_item(raw, projection_sequence=projection_sequence)
        sequence = int(item["sequence"])
        if sequence <= previous:
            raise WorkbenchProjectionError("timeline item sequence is invalid")
        checked.append(item)
        previous = sequence
    if before_sequence is not None and (not checked or before_sequence >= checked[0]["sequence"]):
        raise WorkbenchProjectionError("timeline before_sequence is invalid")
    result = {
        "availability": "available",
        "cursor": projection_sequence,
        "before_sequence": before_sequence,
        "truncated": bool(value["truncated"]),
        "items": checked,
    }
    if _json_bytes(result) > MAX_WORKBENCH_TIMELINE_BYTES:
        raise WorkbenchProjectionError("timeline window exceeds its byte limit")
    return result


def build_workbench_timeline(
    items: list[Mapping[str, Any]],
    *,
    projection_sequence: int,
) -> dict[str, Any]:
    """Deterministically keep the newest strict events within both bounds."""

    checked: list[dict[str, Any]] = []
    previous = -1
    for raw in items:
        item = _timeline_item(raw, projection_sequence=projection_sequence)
        sequence = int(item["sequence"])
        if sequence <= previous:
            raise WorkbenchProjectionError("timeline item sequence is invalid")
        checked.append(item)
        previous = sequence
    before_sequence: int | None = None
    while checked:
        candidate = {
            "availability": "available",
            "cursor": projection_sequence,
            "before_sequence": before_sequence,
            "truncated": before_sequence is not None,
            "items": checked,
        }
        if len(checked) <= MAX_WORKBENCH_TIMELINE_ITEMS and _json_bytes(candidate) <= MAX_WORKBENCH_TIMELINE_BYTES:
            return _timeline(candidate, projection_sequence=projection_sequence)
        before_sequence = int(checked.pop(0)["sequence"])
    return _timeline(
        {
            "availability": "available",
            "cursor": projection_sequence,
            "before_sequence": None,
            "truncated": False,
            "items": [],
        },
        projection_sequence=projection_sequence,
    )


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
    "MAX_WORKBENCH_TIMELINE_BYTES",
    "MAX_WORKBENCH_TIMELINE_ITEMS",
    "MAX_WORKBENCH_TIMELINE_PAYLOAD_BYTES",
    "WorkbenchProjectionError",
    "build_workbench_timeline",
    "CODING_WORKBENCH_EVENT_TYPES",
    "normalize_workbench_projection",
    "public_event_payload_digest",
    "validate_public_event_payload",
    "validate_coding_workbench_event",
    "validate_workbench_projection",
]
