from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from agent_runtime.client_protocol import (
    CLIENT_COMMAND_KINDS,
    MAX_CLIENT_FRAME_BYTES,
    ClientProtocolError,
    decode_client_frame,
    encode_client_frame,
)

FIXTURE = Path(__file__).parents[1] / "agent_runtime" / "fixtures" / "agent.client.v2.golden.json"


def _golden() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_shared_golden_frames_round_trip_deterministically() -> None:
    golden = _golden()
    assert set(golden["commands"]) == CLIENT_COMMAND_KINDS
    for case in golden["valid"]:
        frame = decode_client_frame(json.dumps(case["frame"], ensure_ascii=False).encode())
        assert json.loads(encode_client_frame(frame)) == case["frame"], case["name"]


@pytest.mark.parametrize("case", _golden()["invalid"], ids=lambda item: item["name"])
def test_shared_invalid_cases_fail_closed(case: dict) -> None:
    if "raw" in case:
        raw = case["raw"].encode()
    else:
        frame = copy.deepcopy(_golden()["valid"][0]["frame"])
        frame.update(case.get("mutate", {}))
        frame["payload"].update(case.get("mutate_payload", {}))
        raw = json.dumps(frame).encode()
    with pytest.raises(ClientProtocolError):
        decode_client_frame(raw)


def test_invalid_utf8_and_oversize_are_rejected_before_json() -> None:
    with pytest.raises(ClientProtocolError, match="UTF-8"):
        decode_client_frame(b"\xff")
    with pytest.raises(ClientProtocolError, match="exceeds"):
        decode_client_frame(b"{" + b" " * MAX_CLIENT_FRAME_BYTES + b"}")


@pytest.mark.parametrize("kind", sorted(CLIENT_COMMAND_KINDS))
def test_every_command_kind_has_a_strict_payload_contract(kind: str) -> None:
    data = {
        "session.create": {"title": "Build"},
        "session.bind": {},
        "prompt": {"content": "inspect"},
        "approval": {"part_id": "part-1", "approved": True},
        "steering": {"text": "focus tests"},
        "follow_up": {"text": "then summarize"},
        "cancel": {"reason": "user"},
        "branch": {"target_id": "entry-1", "summarize": True},
        "compaction": {"custom_instructions": "keep decisions"},
        "diagnostics": {"reports": [{"sessionId": "session-1", "parseFailures": 1}]},
    }[kind]
    base = copy.deepcopy(_golden()["valid"][4]["frame"])
    base["payload"] = {"command_id": "command-1", "idempotency_key": "idem-1", "kind": kind, "data": data}
    if kind == "session.create":
        base["session_id"] = None
    decode_client_frame(json.dumps(base).encode())
    base["payload"]["data"]["future_field"] = True
    with pytest.raises(ClientProtocolError):
        decode_client_frame(json.dumps(base).encode())


def test_secret_fields_and_private_absolute_paths_never_cross_protocol() -> None:
    base = copy.deepcopy(_golden()["valid"][4]["frame"])
    base["payload"]["data"] = {"content": "Bearer secret", "runtime_token": "private"}
    with pytest.raises(ClientProtocolError):
        decode_client_frame(json.dumps(base).encode())
    base["payload"]["data"] = {"content": "read C:/Users/private/.env"}
    with pytest.raises(ClientProtocolError):
        decode_client_frame(json.dumps(base).encode())


def test_public_client_boundary_does_not_import_private_worker_transport_or_url_credentials() -> None:
    root = Path(__file__).parents[2]
    server_source = "\n".join(
        (root / path).read_text(encoding="utf-8")
        for path in ("server/agent_runtime/client_gateway.py", "server/api/agent_client.py")
    )
    renderer_source = "\n".join(
        (root / path).read_text(encoding="utf-8")
        for path in (
            "client/src/services/agentClientApi.ts",
            "client/src/agent/transport/piClientTransport.ts",
        )
    )
    assert "agent_runtime.websocket" not in server_source
    assert "agent.pi.runtime.v1" not in renderer_source
    assert "appendTokenToUrl" not in renderer_source
    assert "getAuthToken" not in renderer_source
    assert "runtime_token" not in renderer_source.lower()
