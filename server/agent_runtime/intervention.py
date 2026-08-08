"""Durable Pi Build steering/follow-up admission and worker framing.

The queue in this module is deliberately small.  SQLite owns admission,
identity, and state; this object only validates the bounded command and turns
the committed row back into the protocol frame that may be sent to Node.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import ValidationError

from .contracts import FollowUpCommand, SteeringCommand
from .protocol import (
    EnqueueFollowupFrame,
    EnqueueFollowupPayload,
    EnqueueSteeringFrame,
    EnqueueSteeringPayload,
    FrameType,
    RuntimeFrame,
)

InterventionKind = Literal["steering", "followup"]


class PiInterventionError(RuntimeError):
    """Base class for fail-closed intervention admission errors."""


class PiInterventionOverloaded(PiInterventionError):
    """The durable accepted queue has reached its configured bound."""

    code = "PI_INTERVENTION_OVERLOADED"
    retryable = True


class PiInterventionRejected(PiInterventionError):
    """The command cannot be admitted for the current durable turn."""

    code = "PI_INTERVENTION_REJECTED"
    retryable = False


class PiInterventionService:
    """Validate, admit, and frame one durable Pi queue entry."""

    def __init__(self, repository: Any, *, max_pending: int = 64) -> None:
        if max_pending < 1 or max_pending > 4096:
            raise ValueError("max_pending must be between 1 and 4096")
        self.repository = repository
        self.max_pending = max_pending

    @staticmethod
    def _identity_ids(session_id: str, kind: InterventionKind, idempotency_key: str) -> tuple[str, str, str]:
        digest = hashlib.sha256(
            f"{session_id}\x00{kind}\x00{idempotency_key}".encode()
        ).hexdigest()
        return (
            f"pi-queue-{digest}",
            f"pi-command-{digest}",
            f"pi-operation-{digest}",
        )

    def enqueue(
        self,
        *,
        session_id: str,
        turn_id: str,
        text: str,
        kind: InterventionKind,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if kind not in {"steering", "followup"}:
            raise PiInterventionRejected("unsupported Pi intervention kind")
        if not str(session_id).strip() or not str(turn_id).strip():
            raise PiInterventionRejected("Pi intervention correlation is incomplete")
        key = str(idempotency_key or uuid.uuid4().hex).strip()
        if not key:
            raise PiInterventionRejected("Pi intervention idempotency key is required")
        queue_entry_id, command_id, operation_id = self._identity_ids(session_id, kind, key)
        queued_at = datetime.now(UTC)
        model_type = SteeringCommand if kind == "steering" else FollowUpCommand
        try:
            command = model_type(
                command_id=command_id,
                queue_entry_id=queue_entry_id,
                operation_id=operation_id,
                session_id=session_id,
                text=text,
                idempotency_key=key,
                sequence=0,
                queued_at=queued_at,
                turn_id=turn_id,
            )
        except ValidationError as exc:
            raise PiInterventionRejected("Pi intervention text or identity is invalid") from exc
        command_value = command.model_dump(mode="json")
        operation_type = (
            FrameType.RUNTIME_ENQUEUE_STEERING.value
            if kind == "steering"
            else FrameType.RUNTIME_ENQUEUE_FOLLOWUP.value
        )
        self.repository.enqueue_intervention(
            session_id=session_id,
            frame_id=operation_id,
            operation_id=operation_id,
            idempotency_key=key,
            operation_type=operation_type,
            payload={kind: command_value},
            queue={
                "queue_entry_id": queue_entry_id,
                "command_id": command_id,
                "idempotency_key": key,
                "kind": kind,
                "text": text,
                "turn_id": turn_id,
            },
            max_pending=self.max_pending,
        )
        row_value = self.repository.get_queue(session_id, queue_entry_id)
        if not isinstance(row_value, dict):
            raise PiInterventionError("committed Pi queue entry is unavailable")
        return dict(row_value)

    def frame_for(self, row: dict[str, Any]) -> RuntimeFrame:
        kind = str(row.get("kind") or "")
        operation = self.repository.get_operation(str(row["session_id"]), str(row["operation_id"]))
        if operation is None:
            raise PiInterventionError("committed Pi queue operation is unavailable")
        operation_payload = operation.get("payload")
        if not isinstance(operation_payload, dict) or not isinstance(operation_payload.get(kind), dict):
            raise PiInterventionError("committed Pi queue command is malformed")
        command_value = dict(operation_payload[kind])
        command_value["queue_entry_id"] = str(row["queue_entry_id"])
        command_value["command_id"] = str(row["command_id"])
        command_value["operation_id"] = str(row["operation_id"])
        command_value["session_id"] = str(row["session_id"])
        command_value["idempotency_key"] = str(row["idempotency_key"])
        row_payload = row.get("payload")
        if isinstance(row_payload, dict) and row_payload.get("turn_id") is not None:
            command_value["turn_id"] = str(row_payload["turn_id"])
        try:
            if kind == "steering":
                steering_command = SteeringCommand.model_validate(command_value)
                return EnqueueSteeringFrame(
                    schema_version="agent.pi.runtime.v1",
                    frame_id=str(operation["frame_id"]),
                    correlation_id=str(row["queue_entry_id"]),
                    session_id=str(row["session_id"]),
                    operation_id=str(row["operation_id"]),
                    sequence=0,
                    sent_at=datetime.now(UTC),
                    payload=EnqueueSteeringPayload(steering=steering_command),
                )
            if kind == "followup":
                followup_command = FollowUpCommand.model_validate(command_value)
                return EnqueueFollowupFrame(
                    schema_version="agent.pi.runtime.v1",
                    frame_id=str(operation["frame_id"]),
                    correlation_id=str(row["queue_entry_id"]),
                    session_id=str(row["session_id"]),
                    operation_id=str(row["operation_id"]),
                    sequence=0,
                    sent_at=datetime.now(UTC),
                    payload=EnqueueFollowupPayload(followup=followup_command),
                )
        except ValidationError as exc:
            raise PiInterventionError("committed Pi queue command is malformed") from exc
        raise PiInterventionError("committed Pi queue kind is invalid")


# Short aliases make the boundary convenient for callers without creating a
# second queue implementation.
InterventionQueue = PiInterventionService
PiInterventionQueue = PiInterventionService


__all__ = [
    "InterventionKind",
    "InterventionQueue",
    "PiInterventionError",
    "PiInterventionOverloaded",
    "PiInterventionRejected",
    "PiInterventionQueue",
    "PiInterventionService",
]
