"""Task 3B integration tests for the loopback bootstrap and internal WS."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime

import pytest
from agent_runtime.contracts import (
    Heartbeat,
    ModelRequest,
    RuntimeAcknowledgement,
    RuntimeCapabilities,
)
from agent_runtime.protocol import (
    HeartbeatFrame,
    HeartbeatPayload,
    ModelSampleFrame,
    RuntimeAckFrame,
    RuntimeAckPayload,
    encode_frame,
)
from agent_runtime.websocket import (
    BOOTSTRAP_PATH,
    CLOSE_PROTOCOL_ERROR,
    CLOSE_TOO_LARGE,
    STATUS_PATH,
    WEBSOCKET_PATH_TEMPLATE,
    register_runtime_routes,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient

NOW = datetime(2026, 8, 2, 4, 0, tzinfo=UTC)
INTERNAL_KEY = "internal-service-test-key"


def make_app(model_broker: object | None = None) -> tuple[FastAPI, object]:
    app = FastAPI()
    registry = register_runtime_routes(
        app,
        internal_service_key=INTERNAL_KEY,
        model_broker=model_broker,
    )
    return app, registry


class LoopbackClientApp:
    """TestClient 0.35 omits scope.client; inject a real loopback peer."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in {"http", "websocket"}:
            scope = dict(scope)
            scope["client"] = ("127.0.0.1", 50123)
        await self.app(scope, receive, send)


def _mounted_paths(app: FastAPI) -> set[str]:
    """Flatten app.routes across FastAPI include styles.

    FastAPI 0.141 represents included routers as _IncludedRouter wrappers
    without a top-level ``path``; older versions flatten every route.
    """

    paths: set[str] = set()
    stack: list[object] = list(app.routes)
    while stack:
        route = stack.pop()
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        inner = getattr(route, "original_router", None)
        if inner is None:
            inner = getattr(route, "router", None)
        nested = getattr(inner, "routes", None)
        if nested:
            stack.extend(nested)
    return paths


def bootstrap(
    client: TestClient, *, instance_id: str = "runtime-1", binding_id: str = "process-1"
) -> dict:
    response = client.post(
        BOOTSTRAP_PATH,
        headers={"Authorization": f"Bearer {INTERNAL_KEY}"},
        json={
            "schema_version": "agent.pi.runtime.bootstrap.v1",
            "runtime_name": "pi",
            "runtime_version": "0.83.0",
            "runtime_instance_id": instance_id,
            "process_binding_id": binding_id,
            "protocol_version": "agent.pi.runtime.v1",
            "capabilities": RuntimeCapabilities().model_dump(mode="json"),
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def handshake(instance_id: str, binding_id: str) -> dict:
    return {
        "type": "runtime.handshake",
        "schema_version": "agent.pi.runtime.handshake.v1",
        "runtime": {
            "runtime_name": "pi",
            "runtime_version": "0.83.0",
            "instance_id": instance_id,
            "process_binding_id": binding_id,
        },
        "capabilities": RuntimeCapabilities().model_dump(mode="json"),
    }


def heartbeat_frame(instance_id: str = "runtime-1") -> bytes:
    return encode_frame(
        HeartbeatFrame(
            frame_id="heartbeat-1",
            correlation_id="heartbeat-correlation-1",
            session_id="runtime-session",
            operation_id="runtime-heartbeat",
            sequence=0,
            sent_at=NOW,
            payload=HeartbeatPayload(
                heartbeat=Heartbeat(
                    runtime_instance_id=instance_id,
                    sequence=0,
                    sent_at=NOW,
                )
            ),
        )
    )


def ack_frame() -> RuntimeAckFrame:
    return RuntimeAckFrame(
        frame_id="ack-1",
        correlation_id="ack-correlation-1",
        session_id="runtime-session",
        operation_id="runtime-ack",
        sequence=0,
        sent_at=NOW,
        payload=RuntimeAckPayload(
            ack=RuntimeAcknowledgement(
                operation_id="runtime-ack",
                session_id="runtime-session",
                accepted=True,
                ack_for_type="runtime.cancel",
                acknowledged_at=NOW,
            )
        ),
    )


def model_sample_frame() -> ModelSampleFrame:
    request = ModelRequest(
        request_id="request-1",
        operation_id="operation-1",
        session_id="session-1",
        turn_id="turn-1",
        model_ref="pi-must-not-select-provider",
        messages=({"role": "user", "content": "hello"},),
        tools=(),
        idempotency_key="request-key-1",
        sequence=0,
        requested_at=NOW,
    )
    return ModelSampleFrame(
        frame_id="sample-frame-1",
        correlation_id="request-1",
        session_id="session-1",
        operation_id="operation-1",
        sequence=0,
        sent_at=NOW,
        payload={"request": request},
    )


def test_bootstrap_requires_loopback_internal_key_and_is_not_public_schema() -> None:
    app, _ = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        unauthorized = client.post(BOOTSTRAP_PATH, json={})
        assert unauthorized.status_code == 401
        assert BOOTSTRAP_PATH not in (
            client.get("/openapi.json").json().get("paths") or {}
        )


def test_bootstrap_token_is_hidden_from_dto_repr_and_capability_drift_is_stable() -> (
    None
):
    from agent_runtime.websocket import RuntimeBootstrapResponse

    dto = RuntimeBootstrapResponse(
        schema_version="agent.pi.runtime.bootstrap.v1",
        runtime_instance_id="runtime-1",
        process_binding_id="process-1",
        protocol_version="agent.pi.runtime.v1",
        websocket_url="ws://127.0.0.1:8010/internal/agent-runtime/ws/runtime-1/process-1",
        websocket_path="/internal/agent-runtime/ws/runtime-1/process-1",
        session_host="coding-agent",
        token="secret-runtime-token-that-must-not-appear",
    )
    assert "secret-runtime-token" not in repr(dto)

    app, _ = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        default_payload = bootstrap(client)
        assert default_payload["session_host"] == "coding-agent"
        payload = {
            "schema_version": "agent.pi.runtime.bootstrap.v1",
            "runtime_name": "pi",
            "runtime_version": "0.83.0",
            "runtime_instance_id": "runtime-1",
            "process_binding_id": "process-1",
            "protocol_version": "agent.pi.runtime.v1",
            "capabilities": RuntimeCapabilities(
                supports_snapshots=False,
            ).model_dump(mode="json"),
        }
        response = client.post(
            BOOTSTRAP_PATH,
            headers={"Authorization": f"Bearer {INTERNAL_KEY}"},
            json=payload,
        )
        assert response.status_code == 409
        assert response.json() == {"detail": "runtime bootstrap identity conflict"}


def test_bootstrap_reports_python_authoritative_session_host_and_rejects_invalid_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        monkeypatch.setenv("PI_SESSION_HOST", "coding-agent")
        response = bootstrap(
            client, instance_id="runtime-coding", binding_id="process-coding"
        )
        assert response["session_host"] == "coding-agent"
        assert "api_key" not in json.dumps(response).lower()

        monkeypatch.setenv("PI_SESSION_HOST", "deepagents")
        rejected = client.post(
            BOOTSTRAP_PATH,
            headers={"Authorization": f"Bearer {INTERNAL_KEY}"},
            json={
                "schema_version": "agent.pi.runtime.bootstrap.v1",
                "runtime_name": "pi",
                "runtime_version": "0.83.0",
                "runtime_instance_id": "runtime-invalid",
                "process_binding_id": "process-invalid",
                "protocol_version": "agent.pi.runtime.v1",
                "capabilities": RuntimeCapabilities().model_dump(mode="json"),
            },
        )
        assert rejected.status_code == 400


def test_real_websocket_authentication_negotiation_heartbeat_and_bidirectional_frame() -> (
    None
):
    app, registry = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        response = bootstrap(client)
        token = response["token"]
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with client.websocket_connect(
            ws_path,
            headers={"Authorization": f"Bearer {token}"},
        ) as websocket:
            websocket.send_json(handshake("runtime-1", "process-1"))
            accepted = websocket.receive_json()
            assert accepted["type"] == "runtime.handshake.accepted"
            assert "token" not in json.dumps(accepted)

            registry.enqueue_outbound("runtime-1", ack_frame())
            outbound = websocket.receive_bytes()
            assert json.loads(outbound)["type"] == "runtime.ack"

            websocket.send_bytes(heartbeat_frame())
            assert registry.get("runtime-1").last_heartbeat_at is not None


def test_websocket_dispatches_model_sample_to_broker_without_inbound_queue() -> None:
    class RecordingBroker:
        def __init__(self) -> None:
            self.frames: list[tuple[object, str]] = []
            self.done = threading.Event()

        async def handle_model_sample(
            self, frame: object, *, runtime_instance_id: str
        ) -> None:
            self.frames.append((frame, runtime_instance_id))
            self.done.set()

    broker = RecordingBroker()
    app, registry = make_app(broker)
    with TestClient(LoopbackClientApp(app)) as client:
        response = bootstrap(client)
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with client.websocket_connect(
            ws_path,
            headers={"Authorization": f"Bearer {response['token']}"},
        ) as websocket:
            websocket.send_json(handshake("runtime-1", "process-1"))
            websocket.receive_json()
            websocket.send_bytes(encode_frame(model_sample_frame()))
            assert broker.done.wait(1.0)
            assert registry.get("runtime-1").connection.inbound.qsize() == 0
    assert len(broker.frames) == 1
    assert broker.frames[0][1] == "runtime-1"


def test_bad_token_is_rejected_before_websocket_accept() -> None:
    app, _ = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        response = bootstrap(client)
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with pytest.raises(Exception) as excinfo, client.websocket_connect(
            ws_path,
            headers={"Authorization": "Bearer wrong-token"},
        ):
            pass
        # Starlette >= 0.49 raises WebSocketDisconnect with an empty str;
        # the close code is only on the exception attribute.
        assert getattr(excinfo.value, "code", None) in (403, 4401) or "403" in str(
            excinfo.value
        )


def test_websocket_rejects_every_query_string_before_accept() -> None:
    app, _ = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        response = bootstrap(client)
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with pytest.raises(Exception) as excinfo, client.websocket_connect(
            f"{ws_path}?authorization={response['token']}",
            headers={"Authorization": f"Bearer {response['token']}"},
        ):
            pass
        assert getattr(excinfo.value, "code", None) in (403, 4401) or "403" in str(
            excinfo.value
        )


def test_strict_frame_and_size_fail_with_stable_close_codes() -> None:
    app, _ = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        response = bootstrap(client)
        token = response["token"]
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with client.websocket_connect(
            ws_path, headers={"Authorization": f"Bearer {token}"}
        ) as websocket:
            websocket.send_json(handshake("runtime-1", "process-1"))
            websocket.receive_json()
            websocket.send_bytes(
                b'{"schema_version":"agent.pi.runtime.v1","type":"unknown"}'
            )
            closed = websocket.receive()
            assert closed["type"] == "websocket.close"
            assert closed["code"] == CLOSE_PROTOCOL_ERROR

        response = bootstrap(client, instance_id="runtime-2", binding_id="process-2")
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with client.websocket_connect(
            ws_path, headers={"Authorization": f"Bearer {response['token']}"}
        ) as websocket:
            websocket.send_json(handshake("runtime-2", "process-2"))
            websocket.receive_json()
            websocket.send_bytes(b"x" * (1_048_576 + 1))
            closed = websocket.receive()
            assert closed["type"] == "websocket.close"
            assert closed["code"] == CLOSE_TOO_LARGE


def test_websocket_rejects_invalid_utf8_and_correlation_mismatch() -> None:
    app, _ = make_app()
    with TestClient(LoopbackClientApp(app)) as client:
        response = bootstrap(client, instance_id="runtime-3", binding_id="process-3")
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with client.websocket_connect(
            ws_path, headers={"Authorization": f"Bearer {response['token']}"}
        ) as websocket:
            websocket.send_json(handshake("runtime-3", "process-3"))
            websocket.receive_json()
            websocket.send_bytes(b"\xff")
            closed = websocket.receive()
            assert closed["type"] == "websocket.close"
            assert closed["code"] == CLOSE_PROTOCOL_ERROR

        response = bootstrap(client, instance_id="runtime-4", binding_id="process-4")
        ws_path = response["websocket_url"].split("127.0.0.1:8010", 1)[-1]
        with client.websocket_connect(
            ws_path, headers={"Authorization": f"Bearer {response['token']}"}
        ) as websocket:
            websocket.send_json(handshake("runtime-4", "process-4"))
            websocket.receive_json()
            mismatched = json.loads(heartbeat_frame("runtime-4"))
            mismatched["payload"]["heartbeat"]["session_id"] = "wrong-session"
            websocket.send_bytes(json.dumps(mismatched).encode("utf-8"))
            closed = websocket.receive()
            assert closed["type"] == "websocket.close"
            assert closed["code"] == CLOSE_PROTOCOL_ERROR


def test_agent_and_combined_profiles_mount_private_runtime_routes_only() -> None:
    from apps.agent import app as agent_app
    from apps.combined import app as combined_app
    from apps.finetune import app as finetune_app

    for app in (agent_app, combined_app):
        paths = _mounted_paths(app)
        assert BOOTSTRAP_PATH in paths
        assert STATUS_PATH in paths
        assert WEBSOCKET_PATH_TEMPLATE in paths
        assert BOOTSTRAP_PATH not in (app.openapi().get("paths") or {})
        assert STATUS_PATH not in (app.openapi().get("paths") or {})
    finetune_paths = _mounted_paths(finetune_app)
    assert BOOTSTRAP_PATH not in finetune_paths
