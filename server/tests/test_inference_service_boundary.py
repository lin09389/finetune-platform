from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from inference_provider.client import (
    InferenceServiceClient,
    InferenceServiceTimeout,
    InferenceServiceUnavailable,
    RemoteResponse,
)

from core.config import Settings


def _service_headers(key: str = "test-internal-key") -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_native_inference_service_requires_internal_authentication(monkeypatch):
    module = importlib.import_module("inference_server.app")
    monkeypatch.setattr(module.settings, "inference_internal_api_key", "test-internal-key")
    client = TestClient(module.app)

    assert client.get("/health").status_code == 200
    unauthorized = client.get("/internal/capabilities")
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error"]["code"] == "invalid_internal_api_key"


def test_native_inference_capability_contract(monkeypatch):
    module = importlib.import_module("inference_server.app")
    monkeypatch.setattr(module.settings, "inference_internal_api_key", "test-internal-key")

    async def fake_backends():
        return {
            "current": "ollama",
            "backends": [
                {"id": "ollama", "name": "ollama", "available": True, "supports_native_batch": False},
                {
                    "id": "huggingface",
                    "name": "huggingface",
                    "available": True,
                    "supports_native_batch": True,
                },
            ],
        }

    async def fake_models():
        return SimpleNamespace(model_dump=lambda: {"data": [{"id": "qwen"}]})

    monkeypatch.setattr("api.inference.routes.list_backends", fake_backends)
    monkeypatch.setattr("api.inference.openai_routes.list_models", fake_models)
    response = TestClient(module.app).get("/internal/capabilities", headers=_service_headers())

    assert response.status_code == 200
    payload = response.json()
    assert payload["schema_version"] == "inference.capabilities.v1"
    assert payload["api"]["streaming"] is True
    assert payload["api"]["batch"] is False
    assert payload["features"]["native_batch"] is True
    assert payload["features"]["native_batch_by_backend"] == {
        "ollama": False,
        "huggingface": True,
    }
    assert payload["features"]["tool_calling"] is True
    assert payload["features"]["tool_calling_by_backend"]["ollama"] is True
    assert payload["features"]["tool_calling_by_backend"]["huggingface"] is False
    assert payload["features"]["tool_calling_by_backend"]["llama-cpp"] is False
    assert "llamacpp" not in payload["features"]["tool_calling_by_backend"]
    assert payload["models"] == [{"id": "qwen"}]


def test_backend_batch_capability_is_explicit():
    from api.inference.backends.base import InferenceBackend
    from api.inference.backends.huggingface import HuggingFaceBackend
    from api.inference.backends.llama_cpp import LlamaCppBackend
    from api.inference.backends.ollama_resilient import OllamaResilientBackend

    assert InferenceBackend.supports_native_batch is False
    assert HuggingFaceBackend.supports_native_batch is True
    assert OllamaResilientBackend.supports_native_batch is False
    assert LlamaCppBackend.supports_native_batch is False


@pytest.mark.asyncio
async def test_huggingface_sync_loader_does_not_block_event_loop(monkeypatch):
    import transformers

    from api.inference.backends.huggingface import HuggingFaceBackend

    started = threading.Event()
    finished = threading.Event()

    class FakeModel:
        pass

    def slow_tokenizer(*_args, **_kwargs):
        started.set()
        time.sleep(0.08)
        return object()

    def slow_model(*_args, **_kwargs):
        time.sleep(0.08)
        finished.set()
        return FakeModel()

    monkeypatch.setattr(transformers.AutoTokenizer, "from_pretrained", slow_tokenizer)
    monkeypatch.setattr(transformers.AutoModelForCausalLM, "from_pretrained", slow_model)

    heartbeat_ticks = 0

    async def heartbeat():
        nonlocal heartbeat_ticks
        while not finished.is_set():
            heartbeat_ticks += 1
            await asyncio.sleep(0.005)

    heartbeat_task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)
    load_task = asyncio.create_task(HuggingFaceBackend().load_model("review-model"))
    await asyncio.wait_for(asyncio.to_thread(started.wait, 1), timeout=1)
    ticks_before_loader_window = heartbeat_ticks
    await asyncio.sleep(0.03)

    assert heartbeat_ticks > ticks_before_loader_window
    assert not finished.is_set()
    assert await load_task is True
    await heartbeat_task


@pytest.mark.asyncio
async def test_backend_listing_exposes_real_native_batch_facts(monkeypatch):
    from api.inference import routes
    from api.inference.scheduler import ModelScheduler

    scheduler = ModelScheduler()
    monkeypatch.setattr(scheduler, "is_backend_available", AsyncMock(return_value=True))
    monkeypatch.setattr(routes, "get_scheduler", lambda: scheduler)

    payload = await routes.list_backends()
    facts = {backend.id: backend.supports_native_batch for backend in payload.backends}

    assert facts == {"huggingface": True, "ollama": False, "llama-cpp": False}


@pytest.mark.asyncio
async def test_internal_client_overrides_user_authorization_and_preserves_streaming():
    upstream = FastAPI()

    @upstream.post("/v1/chat/completions")
    async def completion(request: Request):
        assert request.headers["authorization"] == "Bearer internal-secret"

        async def chunks():
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    settings = Settings(
        inference_execution_mode="service",
        inference_service_url="http://inference",
        inference_internal_api_key="internal-secret",
        inference_service_max_retries=0,
    )
    client = InferenceServiceClient(settings, transport=httpx.ASGITransport(app=upstream))
    assert client._client._trust_env is False
    response = await client.open_stream(
        "POST",
        "/v1/chat/completions",
        content=b"{}",
        headers={"Authorization": "Bearer user-token", "Content-Type": "application/json"},
    )
    body = b"".join([chunk async for chunk in response.aiter_raw()])
    await response.aclose()
    await client.aclose()

    assert b'"content":"hi"' in body
    assert body.endswith(b"data: [DONE]\n\n")


@pytest.mark.asyncio
async def test_control_proxy_returns_stable_unavailable_error(monkeypatch):
    proxy = importlib.import_module("api.inference_proxy")
    attempts = 0

    def unavailable(_request: httpx.Request):
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection refused")

    settings = Settings(
        inference_execution_mode="service",
        inference_service_url="http://inference",
        inference_service_max_retries=1,
        inference_service_retry_delay_seconds=0,
    )
    client = InferenceServiceClient(settings, transport=httpx.MockTransport(unavailable))
    monkeypatch.setattr(proxy, "get_inference_service_client", lambda: client)
    app = FastAPI()
    app.include_router(proxy.router)

    response = TestClient(app).post(
        "/v1/chat/completions",
        json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
    )
    await client.aclose()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "inference_service_unavailable"
    assert attempts == 2


def test_control_proxy_preserves_sse_frames(monkeypatch):
    proxy = importlib.import_module("api.inference_proxy")
    upstream = FastAPI()

    @upstream.post("/v1/chat/completions")
    async def stream_completion():
        async def chunks():
            yield b'data: {"choices":[{"delta":{"content":"token"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    settings = Settings(
        inference_execution_mode="service",
        inference_service_url="http://inference",
        inference_service_max_retries=0,
    )
    service_client = InferenceServiceClient(settings, transport=httpx.ASGITransport(app=upstream))
    monkeypatch.setattr(proxy, "get_inference_service_client", lambda: service_client)
    app = FastAPI()
    app.include_router(proxy.router)

    response = TestClient(app).post(
        "/v1/chat/completions",
        json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )

    assert response.status_code == 200
    assert '"content":"token"' in response.text
    assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.asyncio
async def test_service_gateway_status_endpoints_degrade_when_native_service_is_offline():
    from core.inference_gateway import ServiceInferenceGateway

    class UnavailableClient:
        async def request(self, *_args, **_kwargs):
            raise InferenceServiceUnavailable("native service down")

        async def get_json(self, *_args, **_kwargs):
            raise InferenceServiceUnavailable("native service down")

    gateway = ServiceInferenceGateway()
    gateway._client = UnavailableClient()

    backends = await gateway.list_backends()
    performance = await gateway.get_performance_stats()
    recommendations = await gateway.get_performance_recommendations()

    assert backends["backends"] == []
    assert backends["service"]["available"] is False
    assert performance["inference"] == {}
    assert performance["service"]["code"] == "inference_service_unavailable"
    assert recommendations["recommendations"] == []
    assert recommendations["service"]["available"] is False


def test_control_proxy_uses_opt_in_cloud_fallback(monkeypatch):
    proxy = importlib.import_module("api.inference_proxy")

    class UnavailableClient:
        async def request(self, *_args, **_kwargs):
            raise InferenceServiceUnavailable("native service down")

    fallback = {
        "id": "chatcmpl-fallback",
        "object": "chat.completion",
        "choices": [{"message": {"role": "assistant", "content": "cloud answer"}}],
    }
    monkeypatch.setattr(proxy, "get_inference_service_client", lambda: UnavailableClient())
    monkeypatch.setattr(proxy, "cloud_fallback_response", AsyncMock(return_value=fallback))
    app = FastAPI()
    app.include_router(proxy.router)

    response = TestClient(app).post(
        "/v1/chat/completions",
        json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "cloud answer"


def test_control_proxy_does_not_hide_invalid_requests_with_fallback(monkeypatch):
    proxy = importlib.import_module("api.inference_proxy")

    class InvalidRequestClient:
        async def request(self, *_args, **_kwargs):
            body = {"error": {"code": "model_not_found", "message": "missing"}}
            return RemoteResponse(404, {"content-type": "application/json"}, json_bytes(body))

    fallback = AsyncMock(return_value={"unexpected": True})
    monkeypatch.setattr(proxy, "get_inference_service_client", lambda: InvalidRequestClient())
    monkeypatch.setattr(proxy, "cloud_fallback_response", fallback)
    app = FastAPI()
    app.include_router(proxy.router)

    response = TestClient(app).post(
        "/v1/chat/completions",
        json={"model": "missing", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 404
    fallback.assert_not_awaited()


def test_control_proxy_reports_read_timeout(monkeypatch):
    proxy = importlib.import_module("api.inference_proxy")

    class TimeoutClient:
        async def request(self, *_args, **_kwargs):
            raise InferenceServiceTimeout("generation timed out")

    monkeypatch.setattr(proxy, "get_inference_service_client", lambda: TimeoutClient())
    monkeypatch.setattr(proxy, "cloud_fallback_response", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(proxy.router)
    response = TestClient(app).post(
        "/v1/chat/completions",
        json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 504
    assert response.json()["error"]["code"] == "inference_timeout"


def test_public_proxy_strips_internal_model_path_headers(monkeypatch):
    proxy = importlib.import_module("api.inference_proxy")
    captured = {}

    class CapturingClient:
        async def request(self, *_args, **kwargs):
            captured.update(kwargs.get("headers") or {})
            body = {"choices": [{"message": {"content": "ok"}}]}
            return RemoteResponse(200, {"content-type": "application/json"}, json_bytes(body))

    monkeypatch.setattr(proxy, "get_inference_service_client", lambda: CapturingClient())
    app = FastAPI()
    app.include_router(proxy.router)
    response = TestClient(app).post(
        "/v1/chat/completions",
        headers={"X-Model-Path": "C:/outside/model", "X-LoRA-Adapter": "C:/outside/adapter"},
        json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 200
    assert "x-model-path" not in captured
    assert "x-lora-adapter" not in captured


def test_control_profile_does_not_import_native_inference_runtime():
    script = (
        "import sys; import apps.combined; "
        "forbidden=[m for m in sys.modules if m in {'api.inference.routes','api.inference.scheduler'}]; "
        "assert not forbidden, forbidden"
    )
    env = dict(os.environ)
    env["INFERENCE_EXECUTION_MODE"] = "service"
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_agent_ollama_provider_uses_local_service_openai_compat_in_service_mode(monkeypatch):
    """Phase 2: ollama+service routes through local OpenAI-compatible inference (tools passthrough)."""
    adapter = importlib.import_module("agent_session.model_adapter")
    from langchain_openai import ChatOpenAI

    monkeypatch.setattr(adapter.settings, "inference_execution_mode", "service")
    monkeypatch.setattr(adapter.settings, "inference_service_url", "http://127.0.0.1:8020")
    monkeypatch.setattr(adapter.settings, "inference_internal_api_key", "internal-key")
    # Official init must not be required for the local-service Ollama route.
    monkeypatch.setattr(
        "langchain.chat_models.init_chat_model",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("init_chat_model should not run for ollama service")),
    )
    context = SimpleNamespace(provider="ollama", model="qwen3:8b", metadata={})

    model = adapter.get_chat_model(context)
    assert isinstance(model, ChatOpenAI)
    assert model.model_name == "ollama/qwen3:8b"
    base = str(model.openai_api_base or "")
    assert "8020" in base
    assert base.rstrip("/").endswith("/v1")
    assert hasattr(model, "bind_tools")
    # Local facade rejects tools+stream; Agent astream must not send stream=true with tools.
    assert model.disable_streaming == "tool_calling"


@pytest.mark.asyncio
async def test_evaluation_uses_remote_provider_in_service_mode(monkeypatch):
    evaluation = importlib.import_module("api.evaluation")
    requests = []

    class FakeClient:
        async def request(self, method, path, **kwargs):
            requests.append((method, path, kwargs))
            body = {
                "choices": [{"message": {"role": "assistant", "content": f"answer-{len(requests)}"}}]
            }
            return RemoteResponse(200, {"content-type": "application/json"}, json_bytes(body))

    settings = Settings(inference_execution_mode="service")
    monkeypatch.setattr(evaluation, "get_settings", lambda: settings)
    monkeypatch.setattr("inference_provider.client.get_inference_service_client", lambda: FakeClient())

    responses = await evaluation.run_model_inference_batch(
        model="qwen",
        prompts=["one", "two"],
        backend="ollama",
        max_tokens=32,
        temperature=0,
        lora_adapter="adapters/demo",
    )

    assert responses == ["answer-1", "answer-2"]
    assert all(item[1] == "/v1/chat/completions" for item in requests)
    payloads = [json.loads(item[2]["content"]) for item in requests]
    assert all(payload["model"] == "ollama/qwen" for payload in payloads)
    assert all(item[2]["headers"]["X-LoRA-Adapter"] == "adapters/demo" for item in requests)


def json_bytes(value) -> bytes:
    import json

    return json.dumps(value).encode()
