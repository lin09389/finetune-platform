"""Durable Pi approval suspension and exact tool-call resume facts."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_session.repository import AgentSessionRepository

from .contracts import (
    ApprovalDecision,
    ApprovalResolutionRef,
    ApprovalSuspensionRef,
    CanonicalToolInvocation,
    RuntimeRestoreState,
    freeze_json_object,
)
from .repository import AgentRuntimeRepository, RuntimeIdentityConflict


class PiApprovalError(RuntimeError):
    """Stable approval failure that never includes arguments or local paths."""


class PiApprovalStale(PiApprovalError):
    pass


class PiRestoreStateUnavailable(PiApprovalError):
    def __init__(self, message: str, *, reason_code: str = "missing_restore_image") -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class PiApprovalResolution:
    resolution: ApprovalResolutionRef
    invocation: CanonicalToolInvocation
    restore_state: RuntimeRestoreState
    command_frame_id: str
    command_sequence: int
    duplicate: bool


def _now() -> datetime:
    return datetime.now(UTC)


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


class PiApprovalResumeCoordinator:
    def __init__(
        self,
        repository: AgentRuntimeRepository,
        session_repository: AgentSessionRepository | None = None,
    ) -> None:
        self.repository = repository
        self.session_repository = session_repository or AgentSessionRepository(repository.db_path)

    def suspend(
        self,
        invocation: CanonicalToolInvocation,
        *,
        reason: str = "Tool execution requires approval",
    ) -> dict[str, Any]:
        approval_id = f"pi-approval-{invocation.invocation_id}"
        suspension = ApprovalSuspensionRef(
            approval_id=approval_id,
            invocation_id=invocation.invocation_id,
            tool_call_id=invocation.tool_call_id,
            operation_id=invocation.operation_id,
            session_id=invocation.session_id,
            reason=reason[:10_000],
            suspended_at=_now(),
        )
        title = f"确认 {invocation.canonical_tool_name}"
        public_event = {
            "event_type": "permission_asked",
            "message": "Pi tool requires approval",
            "payload": {
                "runtime": "pi",
                "approval_id": approval_id,
                "invocation_id": invocation.invocation_id,
                "tool_call_id": invocation.tool_call_id,
                "tool": invocation.canonical_tool_name,
                "status": "pending",
            },
        }
        _, part = self.repository.suspend_tool_approval(
            session_id=invocation.session_id,
            frame_id=f"pi-approval-suspend-{invocation.invocation_id}",
            operation_id=invocation.operation_id,
            invocation_id=invocation.invocation_id,
            approval={
                **suspension.model_dump(mode="json"),
                "decision": "pending",
                "canonical_tool_name": invocation.canonical_tool_name,
            },
            title=title,
            content="This tool call is paused before dispatch.",
            public_event=public_event,
        )
        return part

    def resolve(self, part_id: str, *, approved: bool) -> PiApprovalResolution:
        part = self.session_repository.get_part(part_id)
        if not part:
            raise PiApprovalStale("permission part was not found")
        payload = part.get("payload") if isinstance(part.get("payload"), dict) else {}
        if payload.get("runtime") != "pi":
            raise PiApprovalStale("permission part is not owned by Pi")
        approval_id = str(payload.get("approval_id") or "")
        invocation_id = str(payload.get("invocation_id") or "")
        approval = self.repository.get_approval(approval_id)
        invocation_row = self.repository.get_invocation(invocation_id)
        if not approval or not invocation_row:
            raise PiApprovalStale("approval correlation was not found")
        session_id = str(part.get("session_id") or "")
        if approval.get("session_id") != session_id or invocation_row.get("session_id") != session_id:
            raise PiApprovalStale("approval ownership mismatch")
        decision = ApprovalDecision.APPROVE if approved else ApprovalDecision.REJECT
        command_digest = hashlib.sha256(f"{approval_id}:{decision.value}".encode()).hexdigest()[:32]
        command_operation_id = f"pi-approval-op-{command_digest}"
        command_frame_id = f"pi-approval-frame-{command_digest}"
        resolution = ApprovalResolutionRef(
            approval_id=approval_id,
            invocation_id=invocation_id,
            tool_call_id=str(invocation_row["tool_call_id"]),
            operation_id=command_operation_id,
            session_id=session_id,
            decision=decision,
            idempotency_key=f"{approval_id}:{decision.value}",
            resolved_at=_now(),
        )
        try:
            write = self.repository.resolve_tool_approval(
                session_id=session_id,
                frame_id=command_frame_id,
                operation_id=resolution.operation_id,
                approval_id=approval_id,
                part_id=part_id,
                decision=decision.value,
                resolution=resolution.model_dump(mode="json"),
                public_event={
                    "event_type": "permission_decided",
                    "message": "Pi tool approval was resolved",
                    "payload": {
                        "runtime": "pi",
                        "part_id": part_id,
                        "approval_id": approval_id,
                        "invocation_id": invocation_id,
                        "status": "approved" if approved else "blocked",
                        "decision": decision.value,
                    },
                },
            )
        except RuntimeIdentityConflict as exc:
            raise PiApprovalStale("approval is stale or already resolved differently") from exc
        invocation = self._invocation(invocation_row)
        return PiApprovalResolution(
            resolution=resolution,
            invocation=invocation,
            restore_state=self.restore_state(invocation),
            command_frame_id=command_frame_id,
            command_sequence=int(write.journal["sequence"]),
            duplicate=write.duplicate,
        )

    def restore_state(self, invocation: CanonicalToolInvocation) -> RuntimeRestoreState:
        requests = [
            item
            for item in self.repository.list_model_requests(invocation.session_id)
            if item.get("operation_id") == invocation.operation_id
            and item.get("turn_id") == invocation.turn_id
        ]
        if not requests:
            raise PiRestoreStateUnavailable("model request for approval restore was not found")
        request = requests[-1]
        completions = [
            event
            for event in self.repository.list_model_events(invocation.session_id, str(request["request_id"]))
            if event.get("event_type") == "model.completion"
        ]
        if not completions:
            raise PiRestoreStateUnavailable("assistant tool-call message was not durably stored")
        payload = completions[-1].get("payload")
        completion = payload.get("completion") if isinstance(payload, dict) else None
        assistant = completion.get("assistant_message") if isinstance(completion, dict) else None
        if not isinstance(assistant, dict):
            raise PiRestoreStateUnavailable("assistant tool-call message is invalid")
        messages = request.get("messages")
        tools = request.get("tools")
        if not isinstance(messages, list) or not isinstance(tools, list):
            raise PiRestoreStateUnavailable("model request restore image is invalid")
        try:
            return RuntimeRestoreState(
                system_prompt=self._system_prompt(invocation),
                model_ref=str(request.get("model_ref") or "server-authoritative-model"),
                messages=tuple(freeze_json_object(item) for item in [*messages, assistant]),
                tools=tuple(freeze_json_object(item) for item in tools),
                pending_invocation=invocation,
            )
        except Exception as exc:  # noqa: BLE001 - expose only stable recovery failure
            raise PiRestoreStateUnavailable("durable restore image failed validation") from exc

    def _system_prompt(self, invocation: CanonicalToolInvocation) -> str | None:
        """Recover the server-owned prompt from the accepted start command."""

        for event in reversed(self.repository.list_journal(invocation.session_id)):
            if event.get("event_type") != "runtime.command.accepted":
                continue
            if str(event.get("operation_id") or "") != invocation.operation_id:
                continue
            payload = event.get("payload")
            command = payload.get("payload") if isinstance(payload, dict) else None
            turn = command.get("turn") if isinstance(command, dict) else None
            if not isinstance(turn, dict) or turn.get("turn_id") != invocation.turn_id:
                continue
            prompt = turn.get("system_prompt")
            return str(prompt) if isinstance(prompt, str) else None
        raise PiRestoreStateUnavailable("accepted turn command for approval restore was not found")

    @staticmethod
    def _invocation(row: dict[str, Any]) -> CanonicalToolInvocation:
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        source = dict(payload)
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
        return CanonicalToolInvocation.model_validate(source)


__all__ = [
    "PiApprovalError",
    "PiApprovalResolution",
    "PiApprovalResumeCoordinator",
    "PiApprovalStale",
    "PiRestoreStateUnavailable",
]
