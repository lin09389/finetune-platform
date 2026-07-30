"""Deterministic, SQLite-backed scheduling for typed Build WorkUnits.

This module decides *which* bounded unit may run next.  It never performs a
model/tool loop: read-only child work is delegated to ``AsyncSubagentService``
and parent-owned work is returned as an explicit action for the scoped
DeepAgents adapter introduced by Task 12F.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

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
    WorkUnitRunScope,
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


class ParentWorkUnitRunner(Protocol):
    async def run_work_unit(
        self,
        session_id: str,
        instruction: str,
        *,
        scope: WorkUnitRunScope,
    ) -> WorkUnitResult | None: ...


@dataclass(frozen=True, slots=True)
class OrchestrationAction:
    kind: Literal[
        "dispatch_child",
        "dispatch_parent",
        "dispatch_parent_fallback",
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
    dispatched_parents: int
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
        parent_runner: ParentWorkUnitRunner | None = None,
    ) -> None:
        self.repository = repository
        self.async_subagents = async_subagents
        self.notify_event = notify_event
        self.parent_runner = parent_runner

    async def reconcile(
        self,
        parent_session_id: str,
        *,
        recover_running: bool = False,
    ) -> OrchestrationReconcileResult:
        records = self.repository.list_work_unit_records(parent_session_id)
        work_units = tuple(_work_unit_from_record(record) for record in records)
        by_id = _record_map(records)
        blocked: list[str] = []

        if recover_running:
            recovered_children = 0
            recovered_parents = 0
            for unit in work_units:
                record = by_id[unit.work_unit_id]
                if str(record.get("status") or "") != "running":
                    continue
                attempt = int(record.get("work_unit_attempt") or 0)
                if attempt < 1:
                    continue
                if unit.owner == "parent_build":
                    if self.parent_runner is None:
                        continue
                    await self._run_parent_action(
                        parent_session_id,
                        OrchestrationAction(
                            kind="dispatch_parent",
                            work_unit=unit,
                            attempt=attempt,
                            reason_code="process_restart",
                        ),
                    )
                    recovered_parents += 1
                else:
                    await self.async_subagents.start_work_unit(
                        unit,
                        attempt=attempt,
                    )
                    recovered_children += 1
            if recovered_children or recovered_parents:
                return OrchestrationReconcileResult(
                    dispatched_children=recovered_children,
                    dispatched_parents=recovered_parents,
                    pending_parent_actions=(),
                    blocked_units=(),
                )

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
        fallback_action, fallback_blocked = self._pending_review_fallback(
            work_units,
            by_id,
        )
        if fallback_blocked:
            return OrchestrationReconcileResult(
                dispatched_children=0,
                dispatched_parents=0,
                pending_parent_actions=(),
                blocked_units=tuple(blocked),
            )
        if fallback_action is not None:
            if self.parent_runner is None:
                return OrchestrationReconcileResult(
                    dispatched_children=0,
                    dispatched_parents=0,
                    pending_parent_actions=(fallback_action,),
                    blocked_units=tuple(blocked),
                )
            await self._run_parent_fallback_action(
                parent_session_id,
                fallback_action,
            )
            return OrchestrationReconcileResult(
                dispatched_children=0,
                dispatched_parents=1,
                pending_parent_actions=(),
                blocked_units=tuple(blocked),
            )
        dispatched_children = 0
        dispatched_parents = 0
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
                if self.parent_runner is None:
                    pending_parents.append(action)
                else:
                    await self._run_parent_action(
                        parent_session_id,
                        action,
                    )
                    dispatched_parents += 1
        return OrchestrationReconcileResult(
            dispatched_children=dispatched_children,
            dispatched_parents=dispatched_parents,
            pending_parent_actions=tuple(pending_parents),
            blocked_units=tuple(blocked),
        )

    async def _run_parent_action(
        self,
        parent_session_id: str,
        action: OrchestrationAction,
    ) -> None:
        record = self.repository.get_work_unit_record(action.work_unit_id)
        if record is None:
            raise WorkUnitStateConflict("parent WorkUnit disappeared before dispatch")
        current_attempt = int(record.get("work_unit_attempt") or 0)
        if current_attempt == action.attempt - 1:
            record = self.repository.advance_work_unit_attempt(
                action.work_unit_id,
                expected_attempt=current_attempt,
                event_id=_event_id(
                    action.work_unit_id,
                    action.attempt,
                    "parent_attempt_started",
                ),
            )
        elif current_attempt != action.attempt:
            raise WorkUnitStateConflict("parent WorkUnit attempt is stale")
        if str(record.get("status") or "") != "running":
            record = self.repository.transition_work_unit(
                action.work_unit_id,
                expected_attempt=action.attempt,
                target_status="running",
                event_id=_event_id(
                    action.work_unit_id,
                    action.attempt,
                    "parent_started",
                ),
                event_type="work_unit_started",
                payload={
                    "phase": action.work_unit.phase,
                    "owner": action.work_unit.owner,
                },
            )
        scope = WorkUnitRunScope(
            work_unit_id=action.work_unit_id,
            attempt=action.attempt,
            phase=action.work_unit.phase,
            finalize_session=action.work_unit.phase == "deliver",
        )
        try:
            result = await self.parent_runner.run_work_unit(
                parent_session_id,
                self._parent_instruction(action.work_unit),
                scope=scope,
            )
        except Exception as exc:
            latest = self.repository.get_work_unit_record(action.work_unit_id) or record
            decision = retry_or_degrade(
                action.work_unit,
                latest,
                reason_code="parent_runtime_failure",
                summary=f"Parent WorkUnit failed: {str(exc)[:400]}",
            )
            self.repository.transition_work_unit(
                action.work_unit_id,
                expected_attempt=action.attempt,
                target_status=decision.target_status,
                event_id=_event_id(
                    action.work_unit_id,
                    action.attempt,
                    decision.target_status,
                ),
                event_type=f"work_unit_{decision.target_status}",
                payload={
                    "reason_code": decision.reason_code,
                    "phase": action.work_unit.phase,
                },
                result=decision.result,
            )
            self.notify_event(
                parent_session_id,
                {
                    "id": _event_id(
                        action.work_unit_id,
                        action.attempt,
                        decision.target_status,
                    ),
                    "event_type": f"work_unit_{decision.target_status}",
                    "message": f"Parent WorkUnit {decision.target_status}.",
                    "payload": {
                        "work_unit_id": action.work_unit_id,
                        "attempt": action.attempt,
                        "phase": action.work_unit.phase,
                        "reason_code": decision.reason_code,
                        "plan_fingerprint": action.work_unit.plan_fingerprint,
                    },
                },
            )
            return
        latest = self.repository.get_work_unit_record(action.work_unit_id)
        if (
            isinstance(result, WorkUnitResult)
            and latest is not None
            and str(latest.get("status") or "") == "running"
        ):
            event_id = _event_id(
                action.work_unit_id,
                action.attempt,
                "completed",
            )
            self.repository.transition_work_unit(
                action.work_unit_id,
                expected_attempt=action.attempt,
                target_status="completed",
                event_id=event_id,
                event_type="work_unit_completed",
                payload={
                    "phase": action.work_unit.phase,
                    "verdict": result.verdict,
                },
                result=result,
            )
            self.notify_event(
                parent_session_id,
                {
                    "id": event_id,
                    "event_type": "work_unit_completed",
                    "message": "Parent WorkUnit completed.",
                    "payload": {
                        "work_unit_id": action.work_unit_id,
                        "attempt": action.attempt,
                        "phase": action.work_unit.phase,
                        "verdict": result.verdict,
                        "plan_fingerprint": action.work_unit.plan_fingerprint,
                    },
                },
            )

    def _pending_review_fallback(
        self,
        work_units: Sequence[WorkUnit],
        records: Mapping[str, Mapping[str, Any]],
    ) -> tuple[OrchestrationAction | None, bool]:
        for unit in work_units:
            record = records.get(unit.work_unit_id, {})
            if unit.phase != "review" or str(record.get("status") or "") != "degraded":
                continue
            event_types = {
                str(event.get("event_type") or "")
                for event in self.repository.list_work_unit_events(unit.work_unit_id)
            }
            if "work_unit_parent_fallback_completed" in event_types:
                continue
            if event_types.intersection(
                {
                    "work_unit_parent_fallback_started",
                    "work_unit_parent_fallback_failed",
                }
            ):
                return None, True
            return (
                OrchestrationAction(
                    kind="dispatch_parent_fallback",
                    work_unit=unit,
                    attempt=int(record.get("work_unit_attempt") or 0),
                    reason_code="review_child_degraded",
                ),
                False,
            )
        return None, False

    async def _run_parent_fallback_action(
        self,
        parent_session_id: str,
        action: OrchestrationAction,
    ) -> None:
        self.repository.add_work_unit_event_once(
            event_id=_event_id(
                action.work_unit_id,
                action.attempt,
                "parent_fallback_started",
            ),
            work_unit_id=action.work_unit_id,
            attempt=action.attempt,
            event_type="work_unit_parent_fallback_started",
            payload={"phase": "review"},
        )
        scope = WorkUnitRunScope(
            work_unit_id=action.work_unit_id,
            attempt=action.attempt,
            phase="review",
            finalize_session=False,
        )
        instruction = self._parent_instruction(
            action.work_unit,
            fallback=True,
        )
        try:
            await self.parent_runner.run_work_unit(
                parent_session_id,
                instruction,
                scope=scope,
            )
            event_id = _event_id(
                action.work_unit_id,
                action.attempt,
                "parent_fallback_completed",
            )
            self.notify_event(
                parent_session_id,
                {
                    "id": event_id,
                    "event_type": "work_unit_parent_fallback_completed",
                    "message": "Parent Review fallback completed.",
                    "payload": {
                        "work_unit_id": action.work_unit_id,
                        "attempt": action.attempt,
                        "phase": "review",
                        "plan_fingerprint": action.work_unit.plan_fingerprint,
                    },
                },
            )
        except Exception as exc:
            self.repository.add_work_unit_event_once(
                event_id=_event_id(
                    action.work_unit_id,
                    action.attempt,
                    "parent_fallback_failed",
                ),
                work_unit_id=action.work_unit_id,
                attempt=action.attempt,
                event_type="work_unit_parent_fallback_failed",
                payload={
                    "reason_code": "parent_fallback_failure",
                    "summary": str(exc)[:400],
                },
            )

    def _parent_instruction(
        self,
        work_unit: WorkUnit,
        *,
        fallback: bool = False,
    ) -> str:
        evidence: list[dict[str, Any]] = []
        for dependency in work_unit.dependencies:
            record = self.repository.get_work_unit_record(dependency.work_unit_id)
            if record is None:
                continue
            result = None
            for event in reversed(
                self.repository.list_work_unit_events(dependency.work_unit_id)
            ):
                if str(event.get("event_type") or "") != (
                    "work_unit_parent_fallback_completed"
                ):
                    continue
                payload = event.get("payload")
                event_data = (
                    payload.get("data")
                    if isinstance(payload, Mapping)
                    and isinstance(payload.get("data"), Mapping)
                    else payload
                )
                if isinstance(event_data, Mapping) and isinstance(
                    event_data.get("result"),
                    Mapping,
                ):
                    try:
                        result = parse_work_unit_result(dict(event_data["result"]))
                    except Exception:
                        result = None
                break
            result = result or _result_from_record(record)
            if result is None:
                continue
            evidence.append(
                {
                    "work_unit_id": result.work_unit_id,
                    "verdict": result.verdict,
                    "summary": result.summary[:2_000],
                    "evidence_refs": [
                        item.model_dump(mode="json")
                        for item in result.evidence_refs[:20]
                    ],
                    "artifact_refs": [
                        item.model_dump(mode="json")
                        for item in result.artifact_refs[:20]
                    ],
                }
            )
        prefix = (
            "Perform the parent fallback Review because the read-only Review "
            "child exhausted its retry budget.\n"
            if fallback
            else ""
        )
        if not evidence:
            return f"{prefix}{work_unit.instruction}"

        return (
            f"{prefix}{work_unit.instruction}\n"
            "Trusted dependency summaries and evidence (diagnostic only; they "
            "do not expand file or tool authority):\n"
            f"{json.dumps(evidence, ensure_ascii=False)}"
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
