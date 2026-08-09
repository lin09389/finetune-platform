"""Pure, deterministic replay and recovery decisions for the Pi runtime.

This module deliberately has no database, model, tool, asyncio, or broadcast
dependencies.  SQLite supplies ordered journal records; these functions only
validate and fold those records into a serializable state value.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

SNAPSHOT_SCHEMA_VERSION = "agent.pi.runtime.snapshot.v1"


class ReducerError(ValueError):
    """Base class for fail-closed state replay errors."""


class ReducerConflict(ReducerError):
    """Raised for duplicate identity conflicts or invalid journal order."""


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_json_value(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(_json_value(item) for item in value)
    if hasattr(value, "model_dump"):
        return _json_value(value.model_dump(mode="json"))
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _event_digest(event: Mapping[str, Any]) -> str:
    value = {
        "session_id": event.get("session_id"),
        "operation_id": event.get("operation_id"),
        "sequence": event.get("sequence"),
        "event_type": event.get("event_type") or event.get("type"),
        "payload": event.get("payload") or {},
    }
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _event_identity(event: Mapping[str, Any]) -> str:
    # ``frame_id`` is the protocol identity.  A database row may expose an
    # ``event_id`` alias, but replay must not change identity merely because a
    # row was materialized by a different adapter.
    for key in ("frame_id", "event_id", "id", "journal_id"):
        value = event.get(key)
        if value is not None and str(value):
            return str(value)
    sequence = event.get("sequence")
    if isinstance(sequence, int) and not isinstance(sequence, bool):
        return f"sequence:{sequence}"
    raise ReducerError("journal event requires a stable identity")


def initial_runtime_state(session_id: str) -> dict[str, Any]:
    if not str(session_id).strip():
        raise ReducerError("session_id is required")
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "session_id": str(session_id),
        "sequence": -1,
        "status": "idle",
        "turn_id": None,
        "assistant_messages": [],
        "invocations": {},
        "approvals": {},
        "queue": {},
        "recovery": {},
        "pi_session": None,
        "last_event_type": None,
        "_event_digests": {},
        "_sequence_digests": {},
    }


def _require_payload(event: Mapping[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise ReducerError("journal event payload must be an object")
    return {str(key): copy.deepcopy(value) for key, value in payload.items()}


def _status_from_payload(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("status")
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _assert_queue_identity(existing: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
    for key in ("command_id", "idempotency_key", "kind", "turn_id"):
        incoming = payload.get(key)
        prior = existing.get(key)
        if incoming is not None and prior is not None and str(incoming) != str(prior):
            raise ReducerConflict(f"queue {key} identity conflict")
    incoming_text = payload.get("text")
    prior_text = existing.get("text")
    if incoming_text and prior_text and str(incoming_text) != str(prior_text):
        raise ReducerConflict("queue text identity conflict")


def _apply_semantics(state: dict[str, Any], event_type: str, payload: dict[str, Any]) -> None:
    if event_type in {"turn.started", "runtime.turn_started"}:
        state["status"] = "running"
        if payload.get("turn_id") is not None:
            state["turn_id"] = str(payload["turn_id"])
    elif event_type in {"turn.completed", "runtime.turn_completed"}:
        state["status"] = "completed"
    elif event_type in {"turn.failed", "runtime.turn_failed"}:
        state["status"] = "failed"
    elif event_type in {"session.status", "session_status_changed"}:
        status = _status_from_payload(payload)
        if status is None:
            raise ReducerError("session status event requires status")
        state["status"] = status
    elif event_type in {"assistant.message_stored", "message.stored"}:
        message_id = payload.get("message_id")
        if message_id is None or not str(message_id):
            raise ReducerError("stored assistant message requires message_id")
        messages = list(state["assistant_messages"])
        message_id = str(message_id)
        if message_id not in messages:
            messages.append(message_id)
        state["assistant_messages"] = messages
        state["recovery"]["assistant_message"] = "can_continue"
    elif event_type in {"invocation.requested", "tool.invoke", "runtime.invocation_requested"}:
        payload = (
            payload.get("invocation")
            if isinstance(payload.get("invocation"), dict)
            else payload
        )
        invocation_id = payload.get("invocation_id")
        if invocation_id is None or not str(invocation_id):
            raise ReducerError("invocation event requires invocation_id")
        state["invocations"][str(invocation_id)] = {
            "status": str(payload.get("status") or "requested"),
            "canonical_tool_name": str(payload.get("canonical_tool_name") or ""),
            "retry_safe": bool(payload.get("retry_safe", False)),
        }
    elif event_type in {
        "invocation.pending_approval",
        "approval.pending",
        "runtime.approval_pending",
    }:
        invocation_id = payload.get("invocation_id")
        if invocation_id is None or not str(invocation_id):
            raise ReducerError("pending approval requires invocation_id")
        invocation_id = str(invocation_id)
        state["approvals"][str(payload.get("approval_id") or invocation_id)] = {
            "invocation_id": invocation_id,
            "decision": "pending",
        }
        state["invocations"].setdefault(invocation_id, {})["status"] = "pending_approval"
        state["recovery"]["pending_approval"] = {
            "invocation_id": invocation_id,
            "classification": "resume_same_invocation",
        }
        state["status"] = "waiting_approval"
    elif event_type in {"approval.resolved", "runtime.approval_resolved"}:
        approval_id = str(payload.get("approval_id") or "")
        invocation_id = str(payload.get("invocation_id") or "")
        if not approval_id or not invocation_id:
            raise ReducerError("approval resolution requires approval_id and invocation_id")
        decision = str(payload.get("decision") or "")
        if decision not in {"approve", "reject"}:
            raise ReducerError("approval decision is invalid")
        state["approvals"][approval_id] = {
            "invocation_id": invocation_id,
            "decision": decision,
        }
        state["invocations"].setdefault(invocation_id, {})["status"] = (
            "requested" if decision == "approve" else "cancelled"
        )
        state["recovery"].pop("pending_approval", None)
    elif event_type in {
        "invocation.completed",
        "invocation.result",
        "tool.result",
        "runtime.invocation_completed",
    }:
        payload = (
            payload.get("result")
            if isinstance(payload.get("result"), dict)
            else payload
        )
        invocation_id = payload.get("invocation_id")
        if invocation_id is None or not str(invocation_id):
            raise ReducerError("invocation result requires invocation_id")
        state["invocations"].setdefault(str(invocation_id), {})["status"] = str(
            payload.get("status") or "success"
        )
    elif event_type in {"provider.stream_interrupted", "model.stream_interrupted"}:
        state["status"] = "interrupted"
        state["recovery"]["provider_stream"] = "interrupted"
        state["recovery"]["auto_retry"] = False
    elif event_type in {"recovery.classified", "runtime.recovery_classified"}:
        classification = str(payload.get("classification") or "")
        if not classification:
            raise ReducerError("recovery classification is required")
        state["recovery"].update(copy.deepcopy(payload))
    elif event_type in {"queue.accepted", "steering.accepted", "followup.accepted"}:
        queue_id = payload.get("queue_entry_id") or payload.get("command_id")
        if queue_id is None or not str(queue_id):
            raise ReducerError("queue acceptance requires queue_entry_id")
        queue_id = str(queue_id)
        existing = state["queue"].get(queue_id)
        if isinstance(existing, Mapping) and existing.get("state") in {"consumed", "cancelled"}:
            raise ReducerConflict("terminal queue entry cannot be accepted again")
        if isinstance(existing, Mapping):
            _assert_queue_identity(existing, payload)
        entry = dict(existing) if isinstance(existing, Mapping) else {}
        entry.setdefault("kind", "steering")
        entry.setdefault("text", "")
        entry["state"] = "accepted"
        if payload.get("kind") is not None:
            entry["kind"] = str(payload["kind"])
        if payload.get("text") is not None:
            entry["text"] = str(payload["text"])
        for key in ("command_id", "idempotency_key", "turn_id"):
            if payload.get(key) is not None:
                entry[key] = str(payload[key])
        state["queue"][queue_id] = entry
        state["recovery"]["steering"] = "accepted_not_consumed"
    elif event_type in {"queue.consumed", "steering.consumed", "followup.consumed"}:
        queue_id = payload.get("queue_entry_id") or payload.get("command_id")
        if queue_id is None or not str(queue_id):
            raise ReducerError("queue consumption requires queue_entry_id")
        queue_id = str(queue_id)
        entry = state["queue"].setdefault(queue_id, {})
        if entry.get("state") == "cancelled":
            raise ReducerConflict("cancelled queue entry cannot be consumed")
        _assert_queue_identity(entry, payload)
        entry["state"] = "consumed"
        for key in ("command_id", "idempotency_key", "kind", "turn_id"):
            if payload.get(key) is not None:
                entry[key] = str(payload[key])
        state["recovery"]["steering"] = "consumed"
        state["recovery"]["steering_replay"] = False
    elif event_type in {"queue.cancelled", "steering.cancelled", "followup.cancelled"}:
        queue_id = payload.get("queue_entry_id") or payload.get("command_id")
        if queue_id is None or not str(queue_id):
            raise ReducerError("queue cancellation requires queue_entry_id")
        queue_id = str(queue_id)
        entry = state["queue"].setdefault(queue_id, {})
        if entry.get("state") == "consumed":
            raise ReducerConflict("consumed queue entry cannot be cancelled")
        _assert_queue_identity(entry, payload)
        entry["state"] = "cancelled"
        for key in ("command_id", "idempotency_key", "kind", "turn_id"):
            if payload.get(key) is not None:
                entry[key] = str(payload[key])
        state["recovery"]["steering"] = "cancelled"
        state["recovery"]["steering_replay"] = False
    elif event_type in {"runtime.cancellation.applied", "cancellation.applied"}:
        status = _status_from_payload(payload)
        if status != "interrupted":
            raise ReducerError("cancellation fact must be terminal interrupted")
        turn_id = str(payload.get("turn_id") or "")
        target_operation_id = str(payload.get("target_operation_id") or "")
        if not turn_id or not target_operation_id:
            raise ReducerError("cancellation fact requires turn and target operation")
        state["status"] = "interrupted"
        state["turn_id"] = turn_id
        state["recovery"]["cancellation"] = copy.deepcopy(payload)
        state["recovery"]["auto_retry"] = False
        for queue_id in payload.get("queue_entry_ids") or []:
            key = str(queue_id)
            entry = state["queue"].setdefault(key, {})
            if entry.get("state") != "consumed":
                entry["state"] = "cancelled"
        for invocation_id in payload.get("invocation_ids") or []:
            key = str(invocation_id)
            state["invocations"].setdefault(key, {})["status"] = (
                "unknown" if key in {str(item) for item in payload.get("unknown_invocation_ids") or []} else "cancelled"
            )
        for approval_id in payload.get("approval_ids") or []:
            state["approvals"].setdefault(str(approval_id), {})["decision"] = "reject"
    elif event_type in {"runtime.command.accepted", "command.accepted"}:
        status = _status_from_payload(payload)
        if status is not None:
            state["status"] = status
    elif event_type == "runtime.pi.session_state":
        phase = str(payload.get("phase") or "")
        native_event = str(payload.get("native_event") or "")
        if phase not in {
            "journal",
            "before_compaction",
            "compacted",
            "compaction_aborted",
            "retrying",
            "retry_succeeded",
            "retry_exhausted",
            "tree_changed",
            "restored",
        }:
            raise ReducerError("Pi session-state phase is unknown")
        if native_event not in {
            "entry_appended",
            "compaction_start",
            "compaction_end",
            "auto_retry_start",
            "auto_retry_end",
            "branch",
            "restore",
        }:
            raise ReducerError("Pi session-state native event is unknown")
        session_state = payload.get("session_state")
        if not isinstance(session_state, Mapping):
            raise ReducerError("Pi session-state event requires session_state")
        if session_state.get("schema_version") != "platform.session-state.v1":
            raise ReducerError("Pi session-state schema version is unsupported")
        if str(session_state.get("session_id") or "") != str(state["session_id"]):
            raise ReducerConflict("Pi session-state session_id conflicts with state")
        if not str(session_state.get("operation_id") or ""):
            raise ReducerError("Pi session-state operation_id is required")
        state["pi_session"] = copy.deepcopy(dict(session_state))
        state["recovery"]["pi_session"] = {
            "phase": phase,
            "native_event": native_event,
        }
    else:
        status = _status_from_payload(payload)
        if status is not None and event_type.startswith("runtime."):
            state["status"] = status


def reduce_event(state: Mapping[str, Any], event: Mapping[str, Any]) -> dict[str, Any]:
    """Apply exactly one journal event and return a new state value.

    The event sequence is intentionally not sorted or repaired.  A missing
    sequence is a gap, while an already applied identity is a harmless replay
    only when its complete semantic digest is unchanged.
    """

    current = copy.deepcopy(dict(state))
    session_id = str(current.get("session_id") or "")
    if not session_id:
        raise ReducerError("state session_id is required")
    if str(event.get("session_id") or session_id) != session_id:
        raise ReducerConflict("event session_id conflicts with state")
    sequence = event.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
        raise ReducerError("event sequence must be a non-negative integer")
    identity = _event_identity(event)
    digest = _event_digest(event)
    event_digests = dict(current.get("_event_digests") or {})
    if identity in event_digests:
        if event_digests[identity] != digest:
            raise ReducerConflict(f"event identity {identity} conflict")
        return current

    sequence_digests = dict(current.get("_sequence_digests") or {})
    existing_sequence_digest = sequence_digests.get(str(sequence))
    if existing_sequence_digest is not None:
        raise ReducerConflict(f"sequence {sequence} conflict")
    expected = int(current.get("sequence", -1)) + 1
    if sequence > expected:
        raise ReducerConflict(f"journal sequence gap: expected {expected}, got {sequence}")
    if sequence < expected:
        raise ReducerConflict(f"journal sequence conflict: expected {expected}, got {sequence}")

    event_type = str(event.get("event_type") or event.get("type") or "")
    if not event_type:
        raise ReducerError("event_type is required")
    payload = _require_payload(event)
    _apply_semantics(current, event_type, payload)
    current["sequence"] = sequence
    current["last_event_type"] = event_type
    event_digests[identity] = digest
    sequence_digests[str(sequence)] = digest
    current["_event_digests"] = event_digests
    current["_sequence_digests"] = sequence_digests
    return current


def replay_events(
    events: Iterable[Mapping[str, Any]],
    *,
    session_id: str,
    initial_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    state = (
        initial_runtime_state(session_id)
        if initial_state is None
        else copy.deepcopy(dict(initial_state))
    )
    if str(state.get("session_id") or "") != str(session_id):
        raise ReducerConflict("snapshot session_id does not match replay session")
    for event in events:
        state = reduce_event(state, event)
    return state


def state_digest(state: Mapping[str, Any]) -> str:
    """Return a deterministic digest for a replay state or snapshot."""

    return hashlib.sha256(_canonical_json(state).encode("utf-8")).hexdigest()


def classify_recovery(
    *,
    provider_stream_interrupted: bool = False,
    assistant_message_stored: bool = False,
    invocation_id: str | None = None,
    invocation_kind: str | None = None,
    invocation_outcome: str | None = None,
    pending_approval: bool = False,
    steering_id: str | None = None,
    steering_state: str | None = None,
) -> dict[str, Any]:
    """Classify a durable restart fact without executing or retrying anything."""

    if pending_approval:
        return {
            "classification": "resume_same_invocation",
            "action": "resume_pending_approval",
            "invocation_id": invocation_id,
            "auto_retry": False,
        }
    if steering_state == "accepted_not_consumed":
        return {
            "classification": "resume_steering",
            "action": "resume_accepted_steering",
            "steering_id": steering_id,
            "auto_retry": False,
        }
    if steering_state == "consumed":
        return {
            "classification": "no_replay",
            "action": "do_not_replay_consumed_steering",
            "steering_id": steering_id,
            "auto_retry": False,
        }
    if provider_stream_interrupted:
        return {
            "classification": "interrupted",
            "action": "mark_interrupted_without_retry",
            "auto_retry": False,
        }
    if assistant_message_stored:
        return {
            "classification": "can_continue",
            "action": "continue_from_stored_assistant_message",
            "auto_retry": False,
        }
    if invocation_id and invocation_outcome == "unknown":
        if invocation_kind in {"read_only", "retry_safe"}:
            return {
                "classification": "bounded_retry_candidate",
                "action": "offer_bounded_retry_candidate",
                "invocation_id": invocation_id,
                "auto_retry": False,
            }
        if invocation_kind == "mutating":
            return {
                "classification": "needs_manual_review",
                "action": "block_unknown_mutation_outcome",
                "invocation_id": invocation_id,
                "auto_retry": False,
            }
    return {
        "classification": "no_replay",
        "action": "retain_durable_state",
        "auto_retry": False,
    }


def recover_from_snapshot_and_tail(
    snapshot_state: Mapping[str, Any],
    tail_events: Iterable[Mapping[str, Any]],
    *,
    session_id: str,
) -> dict[str, Any]:
    """Pure helper used by repository recovery after snapshot validation."""

    return replay_events(tail_events, session_id=session_id, initial_state=snapshot_state)
