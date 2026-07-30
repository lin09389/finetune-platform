"""Deterministic, SQLite-backed scheduling for typed Build WorkUnits.

This module decides *which* bounded unit may run next.  It never performs a
model/tool loop: read-only child work is delegated to ``AsyncSubagentService``
and parent-owned work is returned as an explicit action for the scoped
DeepAgents adapter introduced by Task 12F.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .async_subagents import AsyncSubagentService
from .phase_controller import (
    PhaseEvidenceRef,
    PhaseState,
    apply_review_outcome,
)
from .repository import AgentSessionRepository, WorkUnitStateConflict
from .work_unit import (
    WORK_UNIT_RESULT_SCHEMA_VERSION,
    WORK_UNIT_TERMINAL_STATUSES,
    WorkUnit,
    WorkUnitResult,
    parse_work_unit,
    parse_work_unit_result,
)

_PHASE_ORDER = {
    "inspect": 0,
    "plan": 1,
    "implement": 2,
    "verify": 3,
    "review": 4,
    "deliver": 5,
}
_SATISFIED_DEPENDENCY_STATUSES = frozenset({"completed", "degraded"})
_PASS_VERDICTS = frozenset({"pass", "completed"})

NotifyEvent = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True, slots=True)
class OrchestrationAction:
    kind: Literal[
        "dispatch_child",
        "dispatch_parent",
        "cancel",
    ]
    work_unit: WorkUnit
    attempt: int
    reason_code: str
    child_session_id: str | None = None

    @property
    def work_unit_id(self) -> str:
        return self.work_unit.work_unit_id


@dataclass(frozen=True, slots=True)
class RetryDecision:
    target_status: Literal["retrying", "degraded"]
    reason_code: str
    result: WorkUnitResult | None = None


@dataclass(frozen=True, slots=True)
class WorkUnitEventApplication:
    target_status: str | None
    ignored_reason: Literal["terminal", "stale_attempt", "unknown_event"] | None
    boundary_complete: bool = False


@dataclass(frozen=True, slots=True)
class OrchestrationReconcileResult:
    dispatched_children: int
    pending_parent_actions: tuple[OrchestrationAction, ...]
    blocked_units: tuple[str, ...]


def _record_map(
    records: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    if isinstance(records, Mapping):
        return dict(records)
    return {str(record.get("id") or ""): record for record in records}


def _result_from_record(record: Mapping[str, Any]) -> WorkUnitResult | None:
    raw = record.get("result_json")
    if not isinstance(raw, Mapping) or not raw:
        return None
    try:
        return parse_work_unit_result(dict(raw))
    except (TypeError, ValueError):
        return None


def _dependencies_satisfied(
    work_unit: WorkUnit,
    records: Mapping[str, Mapping[str, Any]],
) -> bool:
    return all(
        str(records.get(dependency.work_unit_id, {}).get("status") or "")
        in _SATISFIED_DEPENDENCY_STATUSES
        for dependency in work_unit.dependencies
    )


def _review_gate_passed(
    work_units: Sequence[WorkUnit],
    records: Mapping[str, Mapping[str, Any]],
) -> bool:
    verify_units = tuple(unit for unit in work_units if unit.phase == "verify")
    if not verify_units:
        return False
    for unit in verify_units:
        record = records.get(unit.work_unit_id, {})
        if str(record.get("status") or "") != "completed":
            return False
        result = _result_from_record(record)
        if result is None or result.verdict not in _PASS_VERDICTS:
            return False
    return True


def ready_work_units(
    work_units: Sequence[WorkUnit],
    records: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
) -> tuple[WorkUnit, ...]:
    """Return dependency-ready units without mutating or probing external state."""

    by_id = _record_map(records)
    ready: list[WorkUnit] = []
    for unit in work_units:
        record = by_id.get(unit.work_unit_id)
        if record is None:
            continue
        status = str(record.get("status") or "")
        if status not in {"planned", "blocked", "ready", "retrying"}:
            continue
        if not _dependencies_satisfied(unit, by_id):
            continue
        if unit.phase == "review" and not _review_gate_passed(work_units, by_id):
            continue
        ready.append(unit)
    return tuple(
        sorted(
            ready,
            key=lambda item: (
                _PHASE_ORDER[item.phase],
                item.work_unit_id,
            ),
        )
    )


def next_orchestration_actions(
    work_units: Sequence[WorkUnit],
    records: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
) -> tuple[OrchestrationAction, ...]:
    """Choose one serial parent action or at most two read-only child actions."""

    by_id = _record_map(records)
    running_parent = any(
        unit.owner == "parent_build"
        and str(by_id.get(unit.work_unit_id, {}).get("status") or "") == "running"
        for unit in work_units
    )
    running_children = sum(
        1
        for unit in work_units
        if unit.owner != "parent_build"
        and str(by_id.get(unit.work_unit_id, {}).get("status") or "") == "running"
    )
    candidates = ready_work_units(work_units, by_id)
    if not candidates:
        return ()

    parent_candidates = tuple(
        unit for unit in candidates if unit.owner == "parent_build"
    )
    child_candidates = tuple(
        unit for unit in candidates if unit.owner != "parent_build"
    )
    earliest_parent_phase = (
        _PHASE_ORDER[parent_candidates[0].phase] if parent_candidates else None
    )
    earliest_child_phase = (
        _PHASE_ORDER[child_candidates[0].phase] if child_candidates else None
    )
    if parent_candidates and (
        earliest_child_phase is None
        or (
            earliest_parent_phase is not None
            and earliest_parent_phase <= earliest_child_phase
        )
    ):
        if running_parent:
            return ()
        unit = parent_candidates[0]
        record = by_id[unit.work_unit_id]
        return (
            OrchestrationAction(
                kind="dispatch_parent",
                work_unit=unit,
                attempt=int(record.get("work_unit_attempt") or 0) + 1,
                reason_code="parent_unit_ready",
            ),
        )

    available_slots = max(0, 2 - running_children)
    return tuple(
        OrchestrationAction(
            kind="dispatch_child",
            work_unit=unit,
            attempt=int(by_id[unit.work_unit_id].get("work_unit_attempt") or 0) + 1,
            reason_code="readonly_child_ready",
        )
        for unit in child_candidates[:available_slots]
    )


def retry_or_degrade(
    work_unit: WorkUnit,
    record: Mapping[str, Any],
    *,
    reason_code: str,
    summary: str,
) -> RetryDecision:
    """Apply the one retry budget shared by every WorkUnit failure class."""

    attempt = int(record.get("work_unit_attempt") or 0)
    if attempt < 1:
        raise ValueError("a WorkUnit failure requires an active attempt")
    if attempt < work_unit.budget.max_attempts:
        return RetryDecision(
            target_status="retrying",
            reason_code=reason_code,
        )
    return RetryDecision(
        target_status="degraded",
        reason_code=reason_code,
        result=WorkUnitResult(
            schema_version=WORK_UNIT_RESULT_SCHEMA_VERSION,
            work_unit_id=work_unit.work_unit_id,
            attempt=attempt,
            verdict="degraded",
            summary=summary,
            diagnostic={
                "reason_code": reason_code,
                "phase": work_unit.phase,
            },
        ),
    )


def apply_work_unit_event(
    work_unit: WorkUnit,
    record: Mapping[str, Any],
    event: Mapping[str, Any],
) -> WorkUnitEventApplication:
    """Project an event without allowing stale or terminal-state regression."""

    _ = work_unit
    status = str(record.get("status") or "")
    if status in WORK_UNIT_TERMINAL_STATUSES:
        return WorkUnitEventApplication(None, "terminal")
    attempt = int(record.get("work_unit_attempt") or 0)
    event_attempt = int(event.get("attempt") or 0)
    if event_attempt != attempt:
        return WorkUnitEventApplication(None, "stale_attempt")
    target_by_event = {
        "work_unit_ready": "ready",
        "work_unit_started": "running",
        "work_unit_completed": "completed",
        "work_unit_retrying": "retrying",
        "work_unit_degraded": "degraded",
        "work_unit_cancelled": "cancelled",
    }
    event_type = str(event.get("event_type") or "")
    if event_type == "work_unit_failed":
        target = (
            "retrying"
            if attempt < work_unit.budget.max_attempts
            else "degraded"
        )
    else:
        target = target_by_event.get(event_type)
    return WorkUnitEventApplication(
        target,
        None if target is not None else "unknown_event",
        boundary_complete=event_type
        in {"work_unit_completed", "work_unit_degraded"},
    )


def apply_review_verdict(
    state: PhaseState,
    result: WorkUnitResult,
    *,
    retry_budget: int,
) -> PhaseState:
    evidence = PhaseEvidenceRef(
        ref_type="system",
        ref_id=f"{result.work_unit_id}:{result.attempt}",
        summary=result.summary,
    )
    return apply_review_outcome(
        state,
        verdict=result.verdict,
        evidence=evidence,
        retry_budget=retry_budget,
    )


def cancel_work_unit_graph(
    work_units: Sequence[WorkUnit],
    records: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    *,
    reason: str,
) -> tuple[OrchestrationAction, ...]:
    by_id = _record_map(records)
    return tuple(
        OrchestrationAction(
            kind="cancel",
            work_unit=unit,
            attempt=int(by_id[unit.work_unit_id].get("work_unit_attempt") or 0),
            reason_code=reason,
            child_session_id=(
                str(by_id[unit.work_unit_id].get("child_session_id"))
                if by_id[unit.work_unit_id].get("child_session_id")
                else None
            ),
        )
        for unit in work_units
        if unit.work_unit_id in by_id
        and str(by_id[unit.work_unit_id].get("status") or "")
        not in WORK_UNIT_TERMINAL_STATUSES
    )


def _event_id(*parts: object) -> str:
    digest = hashlib.sha256("\x00".join(str(part) for part in parts).encode()).hexdigest()
    return f"wue_{digest}"


def _work_unit_from_record(record: Mapping[str, Any]) -> WorkUnit:
    envelope = record.get("input_json")
    if not isinstance(envelope, Mapping):
        raise WorkUnitStateConflict("typed WorkUnit envelope is missing")
    raw = envelope.get("work_unit")
    if not isinstance(raw, Mapping):
        raise WorkUnitStateConflict("typed WorkUnit payload is missing")
    return parse_work_unit(dict(raw))


class WorkUnitOrchestrator:
    """One reconciliation step over durable WorkUnit facts."""

    def __init__(
        self,
        repository: AgentSessionRepository,
        async_subagents: AsyncSubagentService,
        notify_event: NotifyEvent,
    ) -> None:
        self.repository = repository
        self.async_subagents = async_subagents
        self.notify_event = notify_event

    async def reconcile(self, parent_session_id: str) -> OrchestrationReconcileResult:
        records = self.repository.list_work_unit_records(parent_session_id)
        work_units = tuple(_work_unit_from_record(record) for record in records)
        by_id = _record_map(records)
        blocked: list[str] = []

        for unit in work_units:
            record = by_id[unit.work_unit_id]
            if str(record.get("status") or "") != "planned":
                continue
            if _dependencies_satisfied(unit, by_id) and (
                unit.phase != "review"
                or _review_gate_passed(work_units, by_id)
            ):
                continue
            updated = self.repository.transition_work_unit(
                unit.work_unit_id,
                expected_attempt=int(record.get("work_unit_attempt") or 0),
                target_status="blocked",
                event_id=_event_id(unit.work_unit_id, 0, "blocked"),
                event_type="work_unit_blocked",
                payload={"reason_code": "dependencies_pending"},
            )
            by_id[unit.work_unit_id] = updated
            blocked.append(unit.work_unit_id)

        actions = next_orchestration_actions(work_units, by_id)
        dispatched_children = 0
        pending_parents: list[OrchestrationAction] = []
        for action in actions:
            record = by_id[action.work_unit_id]
            if str(record.get("status") or "") in {"planned", "blocked"}:
                record = self.repository.transition_work_unit(
                    action.work_unit_id,
                    expected_attempt=int(record.get("work_unit_attempt") or 0),
                    target_status="ready",
                    event_id=_event_id(
                        action.work_unit_id,
                        record.get("work_unit_attempt") or 0,
                        "ready",
                    ),
                    event_type="work_unit_ready",
                    payload={"phase": action.work_unit.phase},
                )
                by_id[action.work_unit_id] = record
            if action.kind == "dispatch_child":
                await self.async_subagents.start_work_unit(
                    action.work_unit,
                    attempt=action.attempt,
                )
                dispatched_children += 1
                self.notify_event(
                    parent_session_id,
                    {
                        "event_type": "work_unit_dispatched",
                        "payload": {
                            "work_unit_id": action.work_unit_id,
                            "attempt": action.attempt,
                            "phase": action.work_unit.phase,
                        },
                    },
                )
            else:
                current_attempt = int(record.get("work_unit_attempt") or 0)
                self.repository.add_work_unit_event_once(
                    event_id=_event_id(
                        action.work_unit_id,
                        current_attempt,
                        "parent_dispatch_requested",
                    ),
                    work_unit_id=action.work_unit_id,
                    attempt=current_attempt,
                    event_type="work_unit_parent_dispatch_requested",
                    payload={
                        "next_attempt": action.attempt,
                        "phase": action.work_unit.phase,
                    },
                )
                pending_parents.append(action)
        return OrchestrationReconcileResult(
            dispatched_children=dispatched_children,
            pending_parent_actions=tuple(pending_parents),
            blocked_units=tuple(blocked),
        )

    async def cancel_graph(
        self,
        parent_session_id: str,
        *,
        reason: str,
    ) -> tuple[str, ...]:
        records = self.repository.list_work_unit_records(parent_session_id)
        units = tuple(_work_unit_from_record(record) for record in records)
        actions = cancel_work_unit_graph(units, records, reason=reason)
        cancelled: list[str] = []
        for action in actions:
            await self.async_subagents.cancel_work_unit(
                parent_session_id,
                action.work_unit_id,
                reason=reason,
            )
            cancelled.append(action.work_unit_id)
        return tuple(cancelled)


__all__ = [
    "OrchestrationAction",
    "OrchestrationReconcileResult",
    "RetryDecision",
    "WorkUnitEventApplication",
    "WorkUnitOrchestrator",
    "apply_review_verdict",
    "apply_work_unit_event",
    "cancel_work_unit_graph",
    "next_orchestration_actions",
    "ready_work_units",
    "retry_or_degrade",
]
