from __future__ import annotations

import json

from agent_session.events import canonicalize_work_unit_event
from agent_session.services.event_broadcast import EventBroadcastService


def test_canonicalize_work_unit_event_binds_identity_and_redacts_recursively() -> None:
    event = canonicalize_work_unit_event(
        {
            "id": "wue_existing",
            "event_type": "work_unit_completed",
            "message": "WorkUnit completed",
            "payload": {
                "work_unit_id": "wu_12345678",
                "attempt": 2,
                "phase": "verify",
                "plan_fingerprint": "a" * 64,
                "evidence_refs": [
                    {"ref_type": "test", "ref_id": "pytest:verify", "label": "verify"}
                ],
                "artifact_refs": [
                    {"kind": "test_report", "logical_ref": "reports/verify.json"}
                ],
                "nested": {
                    "token": "secret-token",
                    "Authorization": "Bearer secret-value",
                    "reasoning": "hidden chain of thought",
                    "host_path": "C:/Users/private/report.txt",
                },
            },
        },
        parent_session_id="session-123",
    )

    payload = event["payload"]
    assert event["id"] == payload["event_id"]
    assert payload["schema_version"] == "agent.work_unit.event.v1"
    assert payload["parent_session_id"] == "session-123"
    assert payload["work_unit_id"] == "wu_12345678"
    assert payload["attempt"] == 2
    assert payload["phase"] == "verify"
    assert payload["plan_fingerprint"] == "a" * 64
    assert payload["evidence_refs"] == [
        {"ref_type": "test", "ref_id": "pytest:verify", "label": "verify"}
    ]
    assert payload["artifact_refs"] == [
        {"kind": "test_report", "logical_ref": "reports/verify.json"}
    ]
    dumped = json.dumps(payload)
    assert "secret-token" not in dumped
    assert "secret-value" not in dumped
    assert "hidden chain of thought" not in dumped
    assert "C:/Users/private" not in dumped


def test_work_unit_event_id_is_stable_and_unknown_workbench_event_uses_generic_fallback() -> None:
    source = {
        "event_type": "work_unit_retrying",
        "message": "retrying",
        "payload": {
            "work_unit_id": "wu_12345678",
            "attempt": 1,
            "phase": "inspect",
            "plan_fingerprint": "b" * 64,
        },
    }

    first = canonicalize_work_unit_event(source, parent_session_id="session-123")
    second = canonicalize_work_unit_event(source, parent_session_id="session-123")

    assert first["id"] == second["id"]
    assert first["payload"]["event_id"] == second["payload"]["event_id"]
    assert EventBroadcastService._stream_chunk_type(
        first["event_type"], first["payload"], None
    ) == "event"


def test_canonicalize_work_unit_event_leaves_legacy_async_subtask_events_unchanged() -> None:
    event = {
        "id": "aste_legacy",
        "event_type": "async_subtask_completed",
        "payload": {"task_id": "task-1", "async_status": "completed"},
    }

    assert canonicalize_work_unit_event(event, parent_session_id="session-123") == event
