"""Durable restart recovery for explicit Pi Build sessions.

The coordinator is deliberately a small authority adapter around the existing
SQLite journal, operation, snapshot, and worker-registry contracts.  It does
not execute tools or model calls.  A recovery command is claimed in SQLite
before the provider is allowed to put ``runtime.restore`` on a Worker queue.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from agent_session.repository import AgentSessionRepository
from agent_session.session_state_machine import AgentSessionStateMachine
from agent_session.status import (
    ACTIVE_SESSION_STATUSES,
    TERMINAL_SESSION_STATUSES,
    WAITING_SESSION_STATUSES,
)

from .approval_resume import PiApprovalResumeCoordinator, PiRestoreStateUnavailable
from .contracts import (
    PlatformSessionState,
    ResultArtifactKind,
    ResultRef,
    RuntimeRestoreState,
    thaw_json,
)
from .protocol import RestoreFrame, RestorePayload
from .reducer import SNAPSHOT_SCHEMA_VERSION, ReducerError, replay_events, state_digest
from .repository import AgentRuntimeRepository, RuntimeWriteResult, canonical_json, utc_now
from .worker_registry import PI_RUNTIME_VERSION

PI_RECOVERY_SCHEMA_VERSION = "platform.pi.recovery.v1"

# Keep this set local to avoid importing the Tool Gateway while the runtime
# package is being assembled.  These are the only Pi operations whose unknown
# outcome can represent an externally visible side effect.
PI_MUTATING_TOOL_NAMES = frozenset(
    {
        "workspace.write_file",
        "workspace.edit_file",
        "workspace.execute",
        "workspace.run_tests",
    }
)

_MANUAL_REASON_CODES = frozenset(
    {
        "missing_start_command",
        "missing_snapshot",
        "snapshot_invalid",
        "snapshot_schema_mismatch",
        "snapshot_session_mismatch",
        "snapshot_sequence_mismatch",
        "snapshot_digest_mismatch",
        "snapshot_correlation_mismatch",
        "incompatible_worker",
        "unknown_mutation_outcome",
        "unknown_invocation_result",
        "missing_restore_image",
        "resource_manifest_mismatch",
        "recovery_timeout",
        "restore_delivery_failed",
        "binding_correlation_mismatch",
    }
)
_USER_MESSAGES = {
    "missing_start_command": "Pi recovery facts are incomplete. Start a new Build turn.",
    "missing_snapshot": "The Pi recovery snapshot is missing. Review the session before continuing.",
    "snapshot_invalid": "The Pi recovery snapshot is invalid. Review the session before continuing.",
    "snapshot_schema_mismatch": "The Pi recovery snapshot version is unsupported. Review the session before continuing.",
    "snapshot_session_mismatch": "The Pi recovery snapshot belongs to another session. Review the session before continuing.",
    "snapshot_sequence_mismatch": "The Pi recovery journal sequence is inconsistent. Review the session before continuing.",
    "snapshot_digest_mismatch": "The Pi recovery snapshot digest does not match its content. Review the session before continuing.",
    "snapshot_correlation_mismatch": "The Pi recovery facts do not correlate. Review the session before continuing.",
    "incompatible_worker": "No compatible Pi Worker can safely restore this turn.",
    "unknown_mutation_outcome": "A Pi mutation may have run before restart. Review it before retrying.",
    "unknown_invocation_result": "A Pi tool result is unknown. Review the session before retrying.",
    "missing_restore_image": "The exact Pi continuation image is missing. Review the session before continuing.",
    "resource_manifest_mismatch": "The Pi Workspace resources changed during recovery. Review the session before continuing.",
    "memory_snapshot_mismatch": "The admitted Pi memory snapshot is unavailable. Review the session before continuing.",
    "recovery_timeout": "Pi recovery timed out. Review the session before continuing.",
    "restore_delivery_failed": "Pi recovery could not reach the Worker. Review the session before continuing.",
    "binding_correlation_mismatch": "The Pi runtime binding is inconsistent. Review the session before continuing.",
}


def _decision(
    classification: str,
    reason_code: str,
    action: str,
) -> dict[str, Any]:
    return {
        "classification": classification,
        "reason_code": reason_code,
        "action": action,
        "auto_retry": False,
    }


def classify_pi_recovery(
    *,
    terminal: bool = False,
    cancelled: bool = False,
    has_start_command: bool = False,
    has_snapshot: bool = False,
    snapshot_valid: bool = False,
    snapshot_schema_valid: bool = True,
    snapshot_session_valid: bool = True,
    snapshot_sequence_valid: bool = True,
    snapshot_digest_valid: bool = True,
    snapshot_correlation_valid: bool = True,
    binding_correlation_valid: bool = True,
    worker_ready: bool = False,
    worker_compatible: bool = True,
    pending_approval: bool = False,
    unknown_mutating_invocation: bool = False,
    unknown_invocation_result: bool = False,
    recovery_timed_out: bool = False,
) -> dict[str, Any]:
    """Classify committed Pi facts without transport or side effects.

    The return shape and reason codes are intentionally stable.  This function
    accepts facts rather than repositories so it remains suitable for replay
    fixtures and cannot accidentally perform a recovery as part of a check.
    """

    if terminal or cancelled:
        return _decision("terminal", "turn_terminal" if terminal else "cancelled", "do_not_recover")
    if not has_start_command:
        return _decision("manual_review", "missing_start_command", "review_pi_recovery")
    if not has_snapshot:
        return _decision("manual_review", "missing_snapshot", "review_pi_recovery")
    if not snapshot_schema_valid:
        return _decision("manual_review", "snapshot_schema_mismatch", "review_pi_recovery")
    if not snapshot_session_valid:
        return _decision("manual_review", "snapshot_session_mismatch", "review_pi_recovery")
    if not snapshot_sequence_valid:
        return _decision("manual_review", "snapshot_sequence_mismatch", "review_pi_recovery")
    if not snapshot_digest_valid:
        return _decision("manual_review", "snapshot_digest_mismatch", "review_pi_recovery")
    if not snapshot_correlation_valid:
        return _decision("manual_review", "snapshot_correlation_mismatch", "review_pi_recovery")
    if not binding_correlation_valid:
        return _decision("manual_review", "binding_correlation_mismatch", "review_pi_recovery")
    if not snapshot_valid:
        return _decision("manual_review", "snapshot_invalid", "review_pi_recovery")
    if unknown_mutating_invocation:
        return _decision("manual_review", "unknown_mutation_outcome", "review_pi_recovery")
    if unknown_invocation_result:
        return _decision("manual_review", "unknown_invocation_result", "review_pi_recovery")
    if recovery_timed_out:
        return _decision("manual_review", "recovery_timeout", "review_pi_recovery")
    if worker_ready and not worker_compatible:
        return _decision("manual_review", "incompatible_worker", "review_pi_recovery")
    if not worker_ready:
        return _decision("wait_for_worker", "worker_unavailable", "wait_for_compatible_worker")
    if pending_approval:
        return _decision("recoverable", "pending_approval", "restore_pending_approval")
    return _decision("recoverable", "snapshot_restore_ready", "send_runtime_restore")


# A short alias makes the classifier discoverable to callers that already use
# the generic recovery vocabulary while keeping the Pi-specific name explicit.
classify_recovery = classify_pi_recovery


@dataclass(frozen=True, slots=True)
class PiRecoveryDecision:
    classification: str
    reason_code: str
    action: str
    auto_retry: bool = False
    turn_id: str | None = None
    operation_id: str | None = None
    snapshot_id: str | None = None
    snapshot_sequence: int | None = None
    pending_invocation_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        value = {
            "classification": self.classification,
            "reason_code": self.reason_code,
            "action": self.action,
            "auto_retry": self.auto_retry,
        }
        for key, item in (
            ("turn_id", self.turn_id),
            ("operation_id", self.operation_id),
            ("snapshot_id", self.snapshot_id),
            ("snapshot_sequence", self.snapshot_sequence),
            ("pending_invocation_id", self.pending_invocation_id),
        ):
            if item is not None:
                value[key] = item
        return value


@dataclass(frozen=True, slots=True)
class PiRecoveryDispatch:
    session_id: str
    turn_id: str
    operation_id: str
    frame: RestoreFrame
    decision: PiRecoveryDecision
    duplicate: bool
    timeout_seconds: float | None


@dataclass(frozen=True, slots=True)
class _SnapshotFacts:
    snapshot: dict[str, Any] | None
    valid: bool
    schema_valid: bool = True
    session_valid: bool = True
    sequence_valid: bool = True
    digest_valid: bool = True
    correlation_valid: bool = True
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class _TurnFacts:
    operation_id: str | None
    turn_id: str | None
    start_command: Mapping[str, Any] | None
    terminal: bool
    cancelled: bool


def _worker_value(worker: Any, name: str, default: Any = None) -> Any:
    if worker is None:
        return default
    value = getattr(worker, name, None)
    if value is not None:
        return value
    if isinstance(worker, Mapping):
        return worker.get(name, default)
    return default


def _worker_identity(worker: Any) -> Any:
    identity = _worker_value(worker, "identity")
    return identity if identity is not None else worker


def _worker_capabilities(worker: Any) -> Any:
    capabilities = _worker_value(worker, "capabilities")
    return capabilities if capabilities is not None else {}


def _worker_is_compatible(worker: Any, *, pending_approval: bool) -> bool:
    if worker is None:
        return False
    identity = _worker_identity(worker)
    capabilities = _worker_capabilities(worker)

    def identity_value(key: str, default: Any = None) -> Any:
        return _worker_value(identity, key, default)

    def capability_value(key: str, default: Any = None) -> Any:
        return _worker_value(capabilities, key, default)
    if identity_value("runtime_name") != "pi":
        return False
    if identity_value("runtime_version") != PI_RUNTIME_VERSION:
        return False
    if not str(identity_value("instance_id") or "").strip() or not str(
        identity_value("process_binding_id") or ""
    ).strip():
        return False
    if capability_value("protocol_version") != "agent.pi.runtime.v1":
        return False
    if capability_value("tool_execution") != "sequential":
        return False
    if capability_value("supports_snapshots") is not True:
        return False
    if pending_approval and capability_value("supports_approval_resume") is not True:
        return False
    return True


def _is_pi_build(session: Mapping[str, Any]) -> bool:
    metadata = session.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    runtime = str(metadata.get("runtime_provider") or metadata.get("runtime") or "").strip().lower()
    return (
        runtime == "pi"
        and str(session.get("agent_id") or "build") == "build"
        and str(metadata.get("task_mode") or "build").strip().lower() == "build"
    )


def _session_id(session: Mapping[str, Any]) -> str:
    return str(session.get("id") or session.get("session_id") or "").strip()


def _turn_facts(journal: list[dict[str, Any]], session_id: str) -> _TurnFacts:
    start: tuple[str, str, Mapping[str, Any]] | None = None
    terminal_operations: set[str] = set()
    cancelled_operations: set[str] = set()
    for event in journal:
        operation_id = str(event.get("operation_id") or "")
        event_type = str(event.get("event_type") or "")
        payload = event.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        if event_type in {"turn.completed", "turn.failed"}:
            terminal_operations.add(operation_id)
        if event_type == "runtime.cancellation.applied":
            target = str(payload.get("target_operation_id") or "")
            if target:
                cancelled_operations.add(target)
        if event_type != "runtime.command.accepted" or payload.get("operation_type") != "runtime.start_turn":
            continue
        command = payload.get("payload")
        turn = command.get("turn") if isinstance(command, Mapping) else None
        if not isinstance(turn, Mapping):
            continue
        if str(turn.get("session_id") or "") != session_id:
            continue
        turn_id = str(turn.get("turn_id") or "").strip()
        if turn_id and operation_id:
            start = (operation_id, turn_id, turn)
    if start is None:
        return _TurnFacts(None, None, None, False, False)
    operation_id, turn_id, turn = start
    return _TurnFacts(
        operation_id=operation_id,
        turn_id=turn_id,
        start_command=turn,
        terminal=operation_id in terminal_operations,
        cancelled=operation_id in cancelled_operations,
    )


def _validate_snapshot(
    repository: AgentRuntimeRepository,
    *,
    session_id: str,
    operation_id: str | None,
    turn_id: str | None,
) -> _SnapshotFacts:
    snapshots = repository.list_snapshots(session_id)
    if not snapshots:
        return _SnapshotFacts(None, False, reason_code="missing_snapshot")
    snapshot = snapshots[0]
    state = snapshot.get("state")
    schema_valid = snapshot.get("schema_version") == SNAPSHOT_SCHEMA_VERSION and isinstance(state, Mapping)
    if not schema_valid:
        return _SnapshotFacts(snapshot, False, schema_valid=False, reason_code="snapshot_schema_mismatch")
    state_value = dict(cast(Mapping[str, Any], state))
    session_valid = state_value.get("session_id") == session_id
    if not session_valid:
        return _SnapshotFacts(snapshot, False, session_valid=False, reason_code="snapshot_session_mismatch")
    try:
        snapshot_sequence = int(snapshot.get("sequence", -1))
        state_sequence = int(state_value.get("sequence", -2))
    except (TypeError, ValueError):
        return _SnapshotFacts(snapshot, False, sequence_valid=False, reason_code="snapshot_sequence_mismatch")
    if snapshot_sequence < 0 or state_sequence != snapshot_sequence:
        return _SnapshotFacts(snapshot, False, sequence_valid=False, reason_code="snapshot_sequence_mismatch")
    try:
        calculated_digest = state_digest(state_value)
    except (TypeError, ValueError):
        return _SnapshotFacts(snapshot, False, reason_code="snapshot_invalid")
    if calculated_digest != snapshot.get("state_digest"):
        return _SnapshotFacts(snapshot, False, digest_valid=False, reason_code="snapshot_digest_mismatch")

    journal = repository.list_journal(session_id)
    try:
        prefix = [
            event
            for event in journal
            if int(event.get("sequence", -1)) <= snapshot_sequence
        ]
    except (TypeError, ValueError):
        return _SnapshotFacts(snapshot, False, sequence_valid=False, reason_code="snapshot_sequence_mismatch")
    if len(prefix) != snapshot_sequence + 1:
        return _SnapshotFacts(snapshot, False, sequence_valid=False, reason_code="snapshot_sequence_mismatch")
    try:
        authoritative = replay_events(prefix, session_id=session_id)
        authoritative_digest = state_digest(authoritative)
    except (ReducerError, TypeError, ValueError):
        return _SnapshotFacts(snapshot, False, sequence_valid=False, reason_code="snapshot_sequence_mismatch")
    if authoritative_digest != calculated_digest:
        return _SnapshotFacts(snapshot, False, correlation_valid=False, reason_code="snapshot_correlation_mismatch")
    if operation_id and turn_id:
        has_correlated_start = any(
            event.get("event_type") == "runtime.command.accepted"
            and str(event.get("operation_id") or "") == operation_id
            and isinstance(event.get("payload"), Mapping)
            and event["payload"].get("operation_type") == "runtime.start_turn"
            and isinstance(event["payload"].get("payload"), Mapping)
            and isinstance(event["payload"]["payload"].get("turn"), Mapping)
            and str(event["payload"]["payload"]["turn"].get("turn_id") or "") == turn_id
            for event in prefix
        )
        if not has_correlated_start:
            return _SnapshotFacts(snapshot, False, correlation_valid=False, reason_code="snapshot_correlation_mismatch")
    state_turn_id = state_value.get("turn_id")
    if state_turn_id is not None and turn_id is not None and str(state_turn_id) != turn_id:
        return _SnapshotFacts(snapshot, False, correlation_valid=False, reason_code="snapshot_correlation_mismatch")

    candidates = []
    for event in journal:
        if event.get("event_type") != "runtime.snapshot.candidate":
            continue
        if operation_id and str(event.get("operation_id") or "") != operation_id:
            continue
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            candidates.append(payload)
    if candidates:
        candidate = candidates[-1]
        try:
            candidate_sequence = int(candidate.get("sequence", -1))
        except (TypeError, ValueError):
            return _SnapshotFacts(snapshot, False, correlation_valid=False, reason_code="snapshot_correlation_mismatch")
        if (
            str(candidate.get("snapshot_id") or "") != str(snapshot.get("snapshot_id") or "")
            or candidate_sequence != snapshot_sequence
            or str(candidate.get("state_digest") or "") != str(snapshot.get("state_digest") or "")
        ):
            return _SnapshotFacts(snapshot, False, correlation_valid=False, reason_code="snapshot_correlation_mismatch")
    return _SnapshotFacts(snapshot, True)


def _binding_is_valid(repository: AgentRuntimeRepository, session_id: str) -> bool:
    binding = repository.get_runtime_binding(session_id)
    if not isinstance(binding, Mapping):
        return False
    return (
        str(binding.get("session_id") or "") == session_id
        and str(binding.get("binding_id") or "").strip() != ""
        and str(binding.get("runtime_name") or "") == "pi"
        and str(binding.get("runtime_version") or "") == PI_RUNTIME_VERSION
        and str(binding.get("protocol_version") or "") == "agent.pi.runtime.v1"
        and str(binding.get("task_mode") or "") == "build"
        and str(binding.get("instance_id") or "").strip() != ""
        and str(binding.get("process_binding_id") or "").strip() != ""
    )


def _snapshot_ref(snapshot: Mapping[str, Any]) -> ResultRef:
    state = snapshot.get("state")
    encoded = canonical_json(state).encode("utf-8")
    return ResultRef(
        ref_id=str(snapshot["snapshot_id"]),
        artifact_kind=ResultArtifactKind.SNAPSHOT,
        byte_length=len(encoded),
        content_type="application/json",
        digest_sha256=str(snapshot["state_digest"]),
    )


def _invocation_from_row(row: Mapping[str, Any]):
    payload = row.get("payload")
    source = dict(payload) if isinstance(payload, Mapping) else {}
    source.pop("status", None)
    source.pop("result", None)
    if not source:
        source = {
            "invocation_id": row["invocation_id"],
            "tool_call_id": row["tool_call_id"],
            "operation_id": row["operation_id"],
            "session_id": row["session_id"],
            "turn_id": row["turn_id"],
            "canonical_tool_name": row["canonical_tool_name"],
            "arguments": row.get("arguments") or {},
            "idempotency_key": row["idempotency_key"],
            "sequence": row["sequence"],
            "attempt": row["attempt"],
            "requested_at": row["created_at"],
        }
    from .contracts import CanonicalToolInvocation

    return CanonicalToolInvocation.model_validate(source)


class PiRecoveryCoordinator:
    """Classify, claim, and prepare deterministic Pi restart restores."""

    def __init__(
        self,
        repository: AgentRuntimeRepository,
        session_repository: AgentSessionRepository | None = None,
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.repository = repository
        self.session_repository = session_repository or AgentSessionRepository(repository.db_path)
        self.state_machine = AgentSessionStateMachine(self.session_repository)
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self._approval_resume = PiApprovalResumeCoordinator(repository, self.session_repository)
        self.last_summary: dict[str, int] = {}

    def _session(self, session_id: str) -> dict[str, Any] | None:
        return self.session_repository.get_session(session_id)

    def _facts(
        self,
        session_id: str,
    ) -> tuple[dict[str, Any] | None, _TurnFacts, _SnapshotFacts, bool, bool, str | None, bool]:
        session = self._session(session_id)
        if session is None or not _is_pi_build(session):
            return (
                session,
                _TurnFacts(None, None, None, True, False),
                _SnapshotFacts(None, False),
                False,
                False,
                None,
                True,
            )
        journal = self.repository.list_journal(session_id)
        turn = _turn_facts(journal, session_id)
        snapshot = _validate_snapshot(
            self.repository,
            session_id=session_id,
            operation_id=turn.operation_id,
            turn_id=turn.turn_id,
        )
        pending_invocation_id: str | None = None
        pending_approval = False
        unknown_mutating = False
        unknown_result = False
        for row in self.repository.list_invocations(session_id):
            if turn.turn_id and str(row.get("turn_id") or "") != turn.turn_id:
                continue
            status = str(row.get("status") or "")
            tool_name = str(row.get("canonical_tool_name") or "")
            if status in {"running", "unknown"} and tool_name in PI_MUTATING_TOOL_NAMES:
                unknown_mutating = True
            elif status == "unknown":
                unknown_result = True
            if status == "pending_approval":
                pending_invocation_id = str(row.get("invocation_id") or "")
                pending_approval = bool(pending_invocation_id)
        for approval in self.repository.list_approvals(session_id):
            if str(approval.get("decision") or "") != "pending":
                continue
            invocation_id = str(approval.get("invocation_id") or "")
            approval_row = self.repository.get_invocation(invocation_id) if invocation_id else None
            if approval_row is not None and (
                not turn.turn_id or str(approval_row.get("turn_id") or "") == turn.turn_id
            ):
                pending_invocation_id = invocation_id
                pending_approval = True
        return (
            session,
            turn,
            snapshot,
            pending_approval,
            unknown_mutating or unknown_result,
            pending_invocation_id,
            _binding_is_valid(self.repository, session_id),
        )

    def classify_session(
        self,
        session_id: str,
        *,
        worker: Any | None = None,
        recovery_timed_out: bool = False,
    ) -> PiRecoveryDecision:
        (
            session,
            turn,
            snapshot,
            pending_approval,
            unknown_result,
            pending_invocation_id,
            binding_valid,
        ) = self._facts(session_id)
        if session is None or not _is_pi_build(session):
            return PiRecoveryDecision("terminal", "not_explicit_pi_build", "do_not_recover")
        worker_ready = worker is not None
        worker_compatible = _worker_is_compatible(worker, pending_approval=pending_approval)
        status = str(session.get("status") or "")
        terminal = status in TERMINAL_SESSION_STATUSES or turn.terminal
        cancelled = turn.cancelled or status == "interrupted"
        facts = classify_pi_recovery(
            terminal=terminal,
            cancelled=cancelled,
            has_start_command=turn.operation_id is not None and turn.turn_id is not None,
            has_snapshot=snapshot.snapshot is not None,
            snapshot_valid=snapshot.valid,
            snapshot_schema_valid=snapshot.schema_valid,
            snapshot_session_valid=snapshot.session_valid,
            snapshot_sequence_valid=snapshot.sequence_valid,
            snapshot_digest_valid=snapshot.digest_valid,
            snapshot_correlation_valid=snapshot.correlation_valid,
            binding_correlation_valid=binding_valid,
            worker_ready=worker_ready,
            worker_compatible=worker_compatible,
            pending_approval=pending_approval,
            unknown_mutating_invocation=unknown_result
            and any(
                str(item.get("status") or "") in {"running", "unknown"}
                and str(item.get("canonical_tool_name") or "") in PI_MUTATING_TOOL_NAMES
                for item in self.repository.list_invocations(session_id)
            ),
            unknown_invocation_result=unknown_result
            and not any(
                str(item.get("status") or "") in {"running", "unknown"}
                and str(item.get("canonical_tool_name") or "") in PI_MUTATING_TOOL_NAMES
                for item in self.repository.list_invocations(session_id)
            ),
            recovery_timed_out=recovery_timed_out,
        )
        return PiRecoveryDecision(
            classification=str(facts["classification"]),
            reason_code=str(facts["reason_code"]),
            action=str(facts["action"]),
            auto_retry=bool(facts["auto_retry"]),
            turn_id=turn.turn_id,
            operation_id=turn.operation_id,
            snapshot_id=str(snapshot.snapshot.get("snapshot_id")) if snapshot.snapshot else None,
            snapshot_sequence=int(snapshot.snapshot["sequence"]) if snapshot.snapshot else None,
            pending_invocation_id=pending_invocation_id,
        )

    def _classification_identity(
        self,
        session_id: str,
        decision: PiRecoveryDecision,
        *,
        state: str | None,
    ) -> str:
        value = f"{session_id}:{decision.turn_id or ''}:{decision.operation_id or ''}:{decision.snapshot_id or ''}:{decision.snapshot_sequence}:{decision.reason_code}:{state or decision.classification}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]

    def _safe_recovery_payload(self, decision: PiRecoveryDecision, *, state: str | None = None) -> dict[str, Any]:
        payload = decision.as_dict()
        payload.update(
            {
                "schema_version": PI_RECOVERY_SCHEMA_VERSION,
                "runtime": "pi",
                "state": state or decision.classification,
                "next_action": "review_pi_recovery"
                if decision.classification == "manual_review"
                else "wait_for_compatible_worker"
                if decision.classification == "wait_for_worker"
                else "continue_pi_turn"
                if decision.classification == "recoverable"
                else "do_not_recover",
            }
        )
        return payload

    def _persist_decision(self, session_id: str, decision: PiRecoveryDecision, *, state: str | None = None) -> RuntimeWriteResult | None:
        identity = self._classification_identity(session_id, decision, state=state)
        facts = self._safe_recovery_payload(decision, state=state)
        if decision.classification == "manual_review":
            facts["recovery_category"] = decision.classification
            facts["classification"] = "needs_manual_review"
        with self.repository.unit_of_work() as unit_of_work:
            write = cast(RuntimeWriteResult, unit_of_work.record_recovery_classification(
                session_id=session_id,
                frame_id=f"pi-recovery-classification-{identity}",
                operation_id=f"pi-recovery-classification-op-{identity}",
                classification_facts=facts,
                public_event={
                    "event_type": "runtime.recovery_classified",
                    "message": "Pi recovery state updated",
                    "payload": {
                        "runtime": "pi",
                        # Preserve the existing public recovery vocabulary;
                        # the durable classifier itself uses the stable
                        # ``manual_review`` category.
                        "classification": (
                            "needs_manual_review"
                            if decision.classification == "manual_review"
                            else decision.classification
                        ),
                        "reason_code": decision.reason_code,
                        "next_action": facts["next_action"],
                    },
                },
            ))
        self._write_metadata(session_id, decision, state=state)
        return write

    def _write_metadata(self, session_id: str, decision: PiRecoveryDecision, *, state: str | None = None) -> None:
        session = self._session(session_id)
        if session is None:
            return
        metadata = dict(session.get("metadata") or {})
        recovery = dict(metadata.get("pi_recovery") or {})
        recovery.update(
            {
                "schema_version": PI_RECOVERY_SCHEMA_VERSION,
                "state": state or decision.classification,
                "classification": decision.classification,
                "reason_code": decision.reason_code,
                "action": decision.action,
                "auto_retry": False,
                "updated_at": utc_now(),
            }
        )
        for key, value in (
            ("turn_id", decision.turn_id),
            ("operation_id", decision.operation_id),
            ("snapshot_id", decision.snapshot_id),
            ("snapshot_sequence", decision.snapshot_sequence),
            ("pending_invocation_id", decision.pending_invocation_id),
        ):
            if value is not None:
                recovery[key] = value
        metadata["pi_recovery"] = recovery
        metadata["next_action"] = str(recovery.get("next_action") or self._safe_recovery_payload(decision, state=state)["next_action"])
        if decision.classification == "manual_review":
            message = _USER_MESSAGES.get(decision.reason_code, "Pi recovery requires manual review.")
            metadata["recoverable"] = False
            metadata["latest_error"] = message
            self.state_machine.mark_failed(
                session_id,
                metadata=metadata,
                status="needs_manual_review",
                error=message,
            )
        else:
            self.session_repository.update_session(session_id, metadata=metadata)

    def prepare_startup(self, session_id: str) -> PiRecoveryDecision:
        """Record startup state without claiming or sending a Worker command."""

        decision = self.classify_session(session_id)
        # Ordinary waiting approval/permission sessions are reconciled by the
        # existing AgentSession path.  Only a Pi turn with a durable start is
        # eligible for this coordinator.
        if decision.reason_code == "not_explicit_pi_build":
            return decision
        startup_state = "recovering" if decision.classification in {"wait_for_worker", "recoverable"} else None
        self._persist_decision(session_id, decision, state=startup_state)
        return decision

    def prepare_for_worker(
        self,
        worker: Any,
        *,
        restore_state_transform: Callable[[str, RuntimeRestoreState], RuntimeRestoreState] | None = None,
        restore_adapter_facts: Callable[[str, PlatformSessionState], Mapping[str, Any]] | None = None,
        timeout_seconds: float | None = None,
    ) -> list[PiRecoveryDispatch]:
        """Claim all safe active Pi restores for one compatible Worker.

        The method has no transport side effect.  The provider calls
        ``send_command`` only for dispatches whose durable operation was newly
        accepted; duplicate claims are deliberately returned as ``duplicate``.
        """

        sessions = self.session_repository.list_sessions_by_status(set(ACTIVE_SESSION_STATUSES))
        dispatches: list[PiRecoveryDispatch] = []
        summary = {
            "recoverable": 0,
            "wait_for_worker": 0,
            "manual_review": 0,
            "terminal": 0,
        }
        for session in sessions:
            session_id = _session_id(session)
            if not session_id or not _is_pi_build(session):
                continue
            # Waiting approval/permission has its established resolution
            # path: the approval command constructs the exact restore image
            # when the user decides.  Do not pre-resume a waiting session at
            # Worker connect just because a stale snapshot exists.
            if str(session.get("status") or "") in WAITING_SESSION_STATUSES:
                continue
            decision = self.classify_session(session_id, worker=worker)
            if decision.classification != "recoverable":
                summary[decision.classification] = summary.get(decision.classification, 0) + 1
                self._persist_decision(session_id, decision)
                continue
            summary["recoverable"] += 1
            try:
                dispatch = self._claim_restore(
                    session_id,
                    decision,
                    worker,
                    restore_state_transform=restore_state_transform,
                    restore_adapter_facts=restore_adapter_facts,
                    timeout_seconds=timeout_seconds,
                )
            except PiRestoreStateUnavailable as exc:
                failed = PiRecoveryDecision(
                    "manual_review",
                    exc.reason_code if exc.reason_code in _MANUAL_REASON_CODES else "missing_restore_image",
                    "review_pi_recovery",
                    turn_id=decision.turn_id,
                    operation_id=decision.operation_id,
                    snapshot_id=decision.snapshot_id,
                    snapshot_sequence=decision.snapshot_sequence,
                    pending_invocation_id=decision.pending_invocation_id,
                )
                self._persist_decision(session_id, failed)
                summary["recoverable"] -= 1
                summary["manual_review"] += 1
                continue
            except Exception:
                failed = PiRecoveryDecision(
                    "manual_review",
                    "binding_correlation_mismatch",
                    "review_pi_recovery",
                    turn_id=decision.turn_id,
                    operation_id=decision.operation_id,
                    snapshot_id=decision.snapshot_id,
                    snapshot_sequence=decision.snapshot_sequence,
                    pending_invocation_id=decision.pending_invocation_id,
                )
                self._persist_decision(session_id, failed)
                summary["recoverable"] -= 1
                summary["manual_review"] += 1
                continue
            dispatches.append(dispatch)
        self.last_summary = summary
        return dispatches

    def _claim_restore(
        self,
        session_id: str,
        decision: PiRecoveryDecision,
        worker: Any,
        *,
        restore_state_transform: Callable[[str, RuntimeRestoreState], RuntimeRestoreState] | None,
        restore_adapter_facts: Callable[[str, PlatformSessionState], Mapping[str, Any]] | None,
        timeout_seconds: float | None,
    ) -> PiRecoveryDispatch:
        if decision.snapshot_id is None or decision.snapshot_sequence is None or decision.turn_id is None or decision.operation_id is None:
            raise PiRestoreStateUnavailable("recovery facts are incomplete")
        snapshots = self.repository.list_snapshots(session_id)
        snapshot = next((item for item in snapshots if item.get("snapshot_id") == decision.snapshot_id), None)
        if snapshot is None:
            raise PiRestoreStateUnavailable("recovery snapshot disappeared")
        pending_state: RuntimeRestoreState | None = None
        adapter_facts: Mapping[str, Any] | None = None
        if decision.pending_invocation_id:
            row = self.repository.get_invocation(decision.pending_invocation_id)
            if row is None:
                raise PiRestoreStateUnavailable("pending invocation disappeared")
            pending_state = self._approval_resume.restore_state(_invocation_from_row(row))
            if restore_state_transform is not None:
                pending_state = restore_state_transform(session_id, pending_state)
        snapshot_ref = _snapshot_ref(snapshot)
        restore_payload: dict[str, Any] = {
            "restore_sequence": decision.snapshot_sequence,
            "snapshot_ref": snapshot_ref.model_dump(mode="json"),
        }
        snapshot_state = snapshot.get("state")
        pi_session_state = snapshot_state.get("pi_session") if isinstance(snapshot_state, Mapping) else None
        if pi_session_state is not None:
            try:
                restored_state = PlatformSessionState.model_validate(pi_session_state)
                restore_payload["session_state"] = thaw_json(restored_state.model_dump(mode="python"))
                restore_payload["source_operation_id"] = restored_state.operation_id
            except Exception as exc:  # noqa: BLE001 - corrupt restore images fail closed
                raise PiRestoreStateUnavailable("durable Pi session-state image is invalid") from exc
            if restore_adapter_facts is not None:
                adapter_facts = restore_adapter_facts(session_id, restored_state)
                if not isinstance(adapter_facts, Mapping):
                    raise PiRestoreStateUnavailable("Pi restore adapter facts are invalid")
        if pending_state is not None:
            restore_payload["pending_invocation_id"] = decision.pending_invocation_id
            restore_payload["restore_state"] = pending_state.model_dump(mode="json")
        digest = hashlib.sha256(
            f"{session_id}:{decision.turn_id}:{decision.snapshot_id}:{snapshot.get('state_digest')}".encode()
        ).hexdigest()[:32]
        restore_operation_id = f"pi-recovery-restore-op-{digest}"
        restore_frame_id = f"pi-recovery-restore-frame-{digest}"
        write = self.repository.accept_command(
            session_id=session_id,
            frame_id=restore_frame_id,
            operation_id=restore_operation_id,
            idempotency_key=f"pi-recovery-restore:{digest}",
            operation_type="runtime.restore",
            payload=restore_payload,
            public_event={
                "event_type": "runtime.restore.accepted",
                "message": "Pi recovery restore accepted",
                "payload": {
                    "runtime": "pi",
                    "turn_id": decision.turn_id,
                    "snapshot_id": decision.snapshot_id,
                    "restore_sequence": decision.snapshot_sequence,
                    "pending_approval": pending_state is not None,
                },
            },
        )
        committed = PiRecoveryDecision(
            decision.classification,
            decision.reason_code,
            decision.action,
            turn_id=decision.turn_id,
            operation_id=decision.operation_id,
            snapshot_id=decision.snapshot_id,
            snapshot_sequence=decision.snapshot_sequence,
            pending_invocation_id=decision.pending_invocation_id,
        )
        self._persist_decision(session_id, committed, state="restore_committed")
        # A duplicate claim is already owned by the first coordinator.  Do
        # not rotate the durable binding to a second Worker or resend the
        # frame: the prior delivery outcome is intentionally unknown.  New
        # claims bind only after the operation and recovery state are durable.
        if not write.duplicate:
            self._bind_worker(session_id, worker)
        frame_payload = dict(restore_payload)
        if adapter_facts is not None:
            # The adapter/resource roots exist only on this authenticated
            # Python-to-Worker frame.  The safe restore_payload accepted above
            # is the only value written to the SQLite operation/journal.
            frame_payload["adapter_facts"] = dict(adapter_facts)
        frame = RestoreFrame(
            frame_id=restore_frame_id,
            correlation_id=decision.turn_id,
            session_id=session_id,
            operation_id=restore_operation_id,
            sequence=int(write.journal["sequence"]),
            sent_at=datetime.now(UTC),
            payload=RestorePayload.model_validate(frame_payload),
        )
        return PiRecoveryDispatch(
            session_id=session_id,
            turn_id=decision.turn_id,
            operation_id=restore_operation_id,
            frame=frame,
            decision=committed,
            duplicate=write.duplicate,
            timeout_seconds=self.timeout_seconds if timeout_seconds is None else max(0.0, float(timeout_seconds)),
        )

    def _bind_worker(self, session_id: str, worker: Any) -> None:
        identity = _worker_identity(worker)
        capabilities = _worker_capabilities(worker)
        values = {
            "runtime_version": str(_worker_value(identity, "runtime_version") or ""),
            "instance_id": str(_worker_value(identity, "instance_id") or ""),
            "process_binding_id": str(_worker_value(identity, "process_binding_id") or ""),
            "capabilities": capabilities.model_dump(mode="json")
            if hasattr(capabilities, "model_dump")
            else dict(capabilities),
        }
        binding = self.repository.get_runtime_binding(session_id)
        if binding is not None and not _binding_is_valid(self.repository, session_id):
            raise RuntimeError("runtime binding correlation is invalid")
        binding_id = str(binding.get("binding_id") if binding else f"binding-{session_id}")
        if binding is None:
            self.repository.bind_runtime(session_id=session_id, binding_id=binding_id, **values)
        else:
            self.repository.rebind_runtime(session_id=session_id, binding_id=binding_id, **values)

    def mark_progress(self, session_id: str, *, turn_id: str, operation_id: str | None = None) -> bool:
        session = self._session(session_id)
        if session is None:
            return True
        recovery = dict((session.get("metadata") or {}).get("pi_recovery") or {})
        recovery_state = str(recovery.get("state") or "")
        if recovery_state == "recovering":
            return False
        if recovery_state != "restore_committed":
            return True
        if str(recovery.get("turn_id") or turn_id) != turn_id:
            return False
        decision = PiRecoveryDecision(
            "recoverable",
            str(recovery.get("reason_code") or "snapshot_restore_ready"),
            "send_runtime_restore",
            turn_id=turn_id,
            operation_id=operation_id or recovery.get("operation_id"),
            snapshot_id=recovery.get("snapshot_id"),
            snapshot_sequence=recovery.get("snapshot_sequence"),
            pending_invocation_id=recovery.get("pending_invocation_id"),
        )
        self._persist_decision(session_id, decision, state="recovered")
        return True

    def mark_wait_for_worker(self, session_id: str) -> PiRecoveryDecision:
        decision = self.classify_session(session_id)
        if decision.classification not in {"wait_for_worker", "recoverable"}:
            return decision
        wait = PiRecoveryDecision(
            "wait_for_worker",
            "worker_unavailable",
            "wait_for_compatible_worker",
            turn_id=decision.turn_id,
            operation_id=decision.operation_id,
            snapshot_id=decision.snapshot_id,
            snapshot_sequence=decision.snapshot_sequence,
            pending_invocation_id=decision.pending_invocation_id,
        )
        self._persist_decision(session_id, wait)
        return wait

    def mark_manual_review(self, session_id: str, reason_code: str, *, operation_id: str | None = None) -> PiRecoveryDecision:
        normalized = reason_code if reason_code in _MANUAL_REASON_CODES else "snapshot_invalid"
        current = self.classify_session(session_id)
        decision = PiRecoveryDecision(
            "manual_review",
            normalized,
            "review_pi_recovery",
            turn_id=current.turn_id,
            operation_id=operation_id or current.operation_id,
            snapshot_id=current.snapshot_id,
            snapshot_sequence=current.snapshot_sequence,
            pending_invocation_id=current.pending_invocation_id,
        )
        self._persist_decision(session_id, decision)
        return decision

    def mark_timeout(self, session_id: str, *, operation_id: str | None = None) -> PiRecoveryDecision:
        return self.mark_manual_review(session_id, "recovery_timeout", operation_id=operation_id)


__all__ = [
    "PI_MUTATING_TOOL_NAMES",
    "PI_RECOVERY_SCHEMA_VERSION",
    "PiRecoveryCoordinator",
    "PiRecoveryDecision",
    "PiRecoveryDispatch",
    "classify_pi_recovery",
    "classify_recovery",
]
