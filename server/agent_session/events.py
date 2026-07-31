from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from agent_session.work_unit import WorkUnitArtifactRef, WorkUnitEvidenceRef

logger = logging.getLogger(__name__)

_TERMINAL_EVENT_TYPES = {"session_completed", "session_failed", "session_interrupted"}
TASK_CONTEXT_INITIALIZED_EVENT = "task_context_initialized"
WORK_UNIT_EVENT_SCHEMA_VERSION = "agent.work_unit.event.v1"

_WORK_UNIT_EVENT_TYPES_PREFIX = "work_unit_"
_HIDDEN_REASONING_KEY = re.compile(
    r"(?:chain[_-]?of[_-]?thought|reasoning|scratchpad|thoughts?)", re.IGNORECASE
)
_SECRET_KEY = re.compile(
    r"(?:authorization|api[_-]?key|token|secret|password|credential)",
    re.IGNORECASE,
)
_ABSOLUTE_HOST_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"']+|/(?:Users|home|var|tmp|etc)/[^\s\"']+)"
)
_AUTHORIZATION_VALUE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,]+"
)
_API_KEY_VALUE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")


def _is_work_unit_event_type(event_type: str) -> bool:
    return event_type == "work_units_compiled" or event_type.startswith(
        _WORK_UNIT_EVENT_TYPES_PREFIX
    )


def _safe_work_unit_event_value(value: object) -> Any:
    if isinstance(value, Mapping):
        safe: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            if _HIDDEN_REASONING_KEY.search(key):
                continue
            if _SECRET_KEY.search(key):
                safe[key] = "[REDACTED]"
            else:
                safe[key] = _safe_work_unit_event_value(raw_value)
        return safe
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_safe_work_unit_event_value(item) for item in value]
    if isinstance(value, str):
        value = _AUTHORIZATION_VALUE.sub(r"\1[REDACTED]", value)
        value = _API_KEY_VALUE.sub("[REDACTED]", value)
        return _ABSOLUTE_HOST_PATH.sub("[REDACTED_PATH]", value)
    if value is None or isinstance(value, bool | int | float):
        return value
    return "[UNSUPPORTED]"


def _safe_refs(value: object, ref_type: type[Any]) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        return []
    refs: list[dict[str, Any]] = []
    for item in value:
        try:
            parsed = ref_type.model_validate(item)
        except Exception:
            continue
        refs.append(parsed.model_dump(mode="json"))
    return refs


def canonicalize_work_unit_event(
    event: Mapping[str, Any],
    *,
    parent_session_id: str,
) -> dict[str, Any]:
    """Return the versioned, display-safe envelope for a WorkUnit event."""
    event_type = str(event.get("event_type") or "")
    if not _is_work_unit_event_type(event_type):
        return dict(event)

    raw_payload = event.get("payload")
    payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
    phase = str(
        payload.get("phase")
        or ("plan" if event_type == "work_units_compiled" else "unknown")
    )
    work_unit_id = str(
        payload.get("work_unit_id")
        or ("work_units" if event_type == "work_units_compiled" else "unknown")
    )
    attempt = payload.get("attempt", 0)
    attempt = (
        attempt
        if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 0
        else 0
    )
    plan_fingerprint = str(payload.get("plan_fingerprint") or "")
    event_id = "wue_" + hashlib.sha256(
        json.dumps(
            {
                "event_type": event_type,
                "parent_session_id": parent_session_id,
                "work_unit_id": work_unit_id,
                "attempt": attempt,
                "phase": phase,
                "plan_fingerprint": plan_fingerprint,
            },
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    contract_keys = {
        "schema_version",
        "event_id",
        "parent_session_id",
        "work_unit_id",
        "attempt",
        "phase",
        "plan_fingerprint",
        "summary",
        "evidence_refs",
        "artifact_refs",
    }
    safe_data = _safe_work_unit_event_value(
        {key: value for key, value in payload.items() if key not in contract_keys}
    )
    safe_payload = {
        "schema_version": WORK_UNIT_EVENT_SCHEMA_VERSION,
        "event_id": event_id,
        "parent_session_id": parent_session_id,
        "work_unit_id": work_unit_id,
        "attempt": attempt,
        "phase": phase,
        "plan_fingerprint": plan_fingerprint,
        "summary": str(
            _safe_work_unit_event_value(
                payload.get("summary") or event.get("message") or ""
            )
        ),
        "evidence_refs": _safe_refs(payload.get("evidence_refs"), WorkUnitEvidenceRef),
        "artifact_refs": _safe_refs(payload.get("artifact_refs"), WorkUnitArtifactRef),
        "data": safe_data,
    }
    return {
        **dict(event),
        "id": event_id,
        "message": str(
            _safe_work_unit_event_value(event.get("message") or "")
        ),
        "payload": safe_payload,
    }


@dataclass(frozen=True)
class _EventSubscriber:
    queue: asyncio.Queue[dict[str, Any]]
    loop: asyncio.AbstractEventLoop


class AgentSessionEventBus:
    """In-process event fanout for agent session SSE subscribers."""

    _queues: dict[str, list[_EventSubscriber]] = {}
    _global_subscribers: list[_EventSubscriber] = []
    _lock = threading.Lock()

    def subscribe(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=512)
        with self._lock:
            self._queues.setdefault(session_id, []).append(_EventSubscriber(queue=queue, loop=loop))
        return queue

    def subscribe_global(self) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe to events across **all** sessions (for multi-session awareness)."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1024)
        with self._lock:
            self._global_subscribers.append(_EventSubscriber(queue=queue, loop=loop))
        return queue

    def unsubscribe_global(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._global_subscribers = [
                sub for sub in self._global_subscribers if sub.queue is not queue
            ]

    def unsubscribe(self, session_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            subscribers = self._queues.get(session_id)
            if not subscribers:
                return
            self._queues[session_id] = [subscriber for subscriber in subscribers if subscriber.queue is not queue]
            if not self._queues[session_id]:
                self._queues.pop(session_id, None)

    def notify(self, session_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._queues.get(session_id, []))
            global_subscribers = list(self._global_subscribers)
        for subscriber in subscribers:
            if subscriber.loop.is_closed():
                self._remove_subscriber(session_id, subscriber)
                continue
            try:
                subscriber.loop.call_soon_threadsafe(self._put_event, session_id, subscriber, event)
            except RuntimeError:
                self._remove_subscriber(session_id, subscriber)
        for subscriber in global_subscribers:
            if subscriber.loop.is_closed():
                self._remove_global_subscriber(subscriber)
                continue
            try:
                subscriber.loop.call_soon_threadsafe(self._put_event_global, session_id, subscriber, event)
            except RuntimeError:
                self._remove_global_subscriber(subscriber)

    def _put_event(self, session_id: str, subscriber: _EventSubscriber, event: dict[str, Any]) -> None:
        try:
            subscriber.queue.put_nowait(event)
        except asyncio.QueueFull:
            event_type = str(event.get("event_type") or "")
            if event_type in _TERMINAL_EVENT_TYPES:
                with suppress(asyncio.QueueEmpty):
                    subscriber.queue.get_nowait()
                with suppress(asyncio.QueueFull):
                    subscriber.queue.put_nowait(event)
            logger.warning("agent_session event queue full for session %s, event_type=%s", session_id, event_type)
        except Exception:
            self._remove_subscriber(session_id, subscriber)

    def _remove_subscriber(self, session_id: str, subscriber: _EventSubscriber) -> None:
        with self._lock:
            subscribers = self._queues.get(session_id)
            if not subscribers:
                return
            with suppress(ValueError):
                subscribers.remove(subscriber)
            if not subscribers:
                self._queues.pop(session_id, None)

    def _put_event_global(self, session_id: str, subscriber: _EventSubscriber, event: dict[str, Any]) -> None:
        """Deliver event to a global subscriber, tagged with session_id."""
        try:
            subscriber.queue.put_nowait({"session_id": session_id, **event})
        except asyncio.QueueFull:
            event_type = str(event.get("event_type") or "")
            if event_type in _TERMINAL_EVENT_TYPES:
                with suppress(asyncio.QueueEmpty):
                    subscriber.queue.get_nowait()
                with suppress(asyncio.QueueFull):
                    subscriber.queue.put_nowait({"session_id": session_id, **event})
            logger.warning("agent_session global event queue full, event_type=%s", event_type)
        except Exception:
            self._remove_global_subscriber(subscriber)

    def _remove_global_subscriber(self, subscriber: _EventSubscriber) -> None:
        with self._lock, suppress(ValueError):
            self._global_subscribers.remove(subscriber)
