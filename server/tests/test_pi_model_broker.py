"""Task 3C tests for the Python-authoritative Pi model stream bridge."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_runtime.model_broker import ModelBroker, ModelBrokerConflict, ModelBrokerError
from agent_runtime.protocol import (
    ModelSampleFrame,
    decode_frame,
    encode_frame,
)
from agent_runtime.repository import AgentRuntimeRepository
from agent_runtime.worker_registry import RuntimeBootstrapGrant, WorkerRegistry
from agent_session.repository import AgentSessionRepository

NOW = datetime(2026, 8, 2, 4, 0, tzinfo=UTC)
PROVIDER_SECRET = "sk-provider-secret-must-not-leak"


def _session(tmp_path: Path, *, status: str = "idle") -> tuple[AgentSessionRepository, AgentRuntimeRepository]:
    db_path = str(tmp_path / "pi-model-broker.db")
    sessions = AgentSessionRepository(db_path)
    sessions.create_session(
        {
            "id": "session-1",
            "agent_id": "build",
            "status": status,
            "title": "Pi model bridge",
            "provider": "openai",
            "model": "server-authoritative-model",
            "metadata": {"model_params": {"max_tokens": 128}},
        }
    )
    return sessions, AgentRuntimeRepository(db_path)


def _frame(
    *,
    request_id: str = "request-1",
    model_ref: str = "pi-attacker-model",
    idempotency_key: str = "request-key-1",
    frame_id: str = "sample-frame-1",
    correlation_id: str | None = None,
) -> ModelSampleFrame:
    from agent_runtime.contracts import ModelRequest

    request = ModelRequest(
        request_id=request_id,
        operation_id="operation-1",
        session_id="session-1",
        turn_id="turn-1",
        model_ref=model_ref,
        messages=(
            {"role": "user", "content": "Explain the test."},
        ),
        tools=(),
        idempotency_key=idempotency_key,
        sequence=0,
        attempt=1,
        requested_at=NOW,
    )
    return ModelSampleFrame(
        frame_id=frame_id,
        correlation_id=correlation_id or request_id,
        session_id="session-1",
        operation_id="operation-1",
        sequence=0,
        sent_at=NOW,
        payload={"request": request},
    )


class FakeStreamingModel:
    def __init__(self, chunks: list[object] | None = None, *, error: BaseException | None = None) -> None:
        self.chunks = chunks or []
        self.error = error
        self.calls = 0
        self.contexts: list[object] = []

    async def astream(self, messages: object, **_: object):
        self.calls += 1
        self.contexts.append(messages)
        if self.error is not None:
            raise self.error
        for chunk in self.chunks:
            await asyncio.sleep(0)
            yield chunk


class BlockingStreamingModel:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def astream(self, _messages: object, **_: object):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        if False:
            yield None


def _worker(registry: WorkerRegistry) -> RuntimeBootstrapGrant:
    from agent_runtime.contracts import RuntimeCapabilities, RuntimeIdentity

    grant = registry.bootstrap(
        identity=RuntimeIdentity(
            runtime_name="pi",
            runtime_version="0.83.0",
            instance_id="runtime-1",
            process_binding_id="process-1",
        ),
        capabilities=RuntimeCapabilities(),
    )
    registry.register(
        identity=grant.identity,
        capabilities=grant.capabilities,
        token=grant.token.reveal(),
        connection_id="connection-1",
    )
    return grant


def _drain(registry: WorkerRegistry) -> list[object]:
    registration = registry.require("runtime-1")
    frames: list[object] = []
    while registration.connection.outbound.qsize():
        frames.append(decode_frame(registration.connection.pop_outbound(0.01)))
    return frames


@pytest.mark.asyncio
async def test_model_broker_uses_session_model_not_pi_model_ref_and_streams_text_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, repository = _session(tmp_path)
    registry = WorkerRegistry(repository=repository)
    _worker(registry)
    model = FakeStreamingModel(
        [
            SimpleNamespace(content="Hello "),
            SimpleNamespace(
                content="world",
                usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            ),
        ]
    )
    captured: list[object] = []

    def resolve(context: object) -> FakeStreamingModel:
        captured.append(context)
        return model

    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", resolve)
    broker = ModelBroker(repository=repository, worker_registry=registry)

    await broker.handle_model_sample(_frame(), runtime_instance_id="runtime-1")

    assert model.calls == 1
    assert captured[0].provider == "openai"
    assert captured[0].model == "server-authoritative-model"
    assert captured[0].model != "pi-attacker-model"
    output = _drain(registry)
    assert [item.type.value for item in output] == [
        "model.delta",
        "model.delta",
        "model.delta",
        "model.completion",
    ]
    assert [item.payload.delta.text for item in output[:2]] == ["Hello ", "world"]
    assert output[2].payload.delta.kind.value == "usage"
    assert output[2].payload.delta.usage == {
        "prompt_tokens": 3,
        "completion_tokens": 2,
        "total_tokens": 5,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    }
    assert output[-1].payload.completion.assistant_message == {
        "role": "assistant",
        "content": "Hello world",
    }
    assert repository.list_model_requests("session-1")[0]["status"] == "completed"
    assert [row["event_type"] for row in repository.list_journal("session-1")] == [
        "model.requested",
        "model.delta",
        "model.delta",
        "model.delta",
        "model.completion",
    ]
    assert sessions.get_session("session-1")["provider"] == "openai"


@pytest.mark.asyncio
async def test_interleaved_tool_deltas_keep_tool_call_ids_and_content_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    sent: list[object] = []
    model = FakeStreamingModel(
        [
            SimpleNamespace(
                tool_call_chunks=[
                    {"id": "call-a", "name": "read_file", "args": '{"path":"a"}', "index": 0},
                    {"id": "call-b", "name": "search", "args": '{"query":"b"}', "index": 1},
                ]
            ),
            SimpleNamespace(
                tool_call_chunks=[
                    {"id": "call-b", "args": ',"limit":2}', "index": 1},
                    {"id": "call-a", "args": ',"line":3}', "index": 0},
                ]
            ),
        ]
    )
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)
    broker = ModelBroker(repository=repository, send_frame=lambda _runtime, frame: sent.append(frame))

    await broker.handle_model_sample(_frame(), runtime_instance_id="runtime-1")

    deltas = [frame.payload.delta for frame in sent if frame.type.value == "model.delta"]
    assert [delta.kind.value for delta in deltas] == [
        "tool_call_start",
        "tool_call_start",
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_end",
        "tool_call_end",
    ]
    assert [delta.tool_call_id for delta in deltas] == [
        "call-a",
        "call-b",
        "call-b",
        "call-a",
        "call-a",
        "call-b",
    ]
    completion = next(frame for frame in sent if frame.type.value == "model.completion")
    assert completion.payload.completion.model_dump(mode="json")["assistant_message"]["content"] == [
        {"type": "toolCall", "id": "call-a", "name": "read_file", "arguments": {"path": "a", "line": 3}},
        {"type": "toolCall", "id": "call-b", "name": "search", "arguments": {"query": "b", "limit": 2}},
    ]


@pytest.mark.asyncio
async def test_model_broker_persists_each_response_before_enqueueing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    model = FakeStreamingModel([SimpleNamespace(content="ok")])
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)
    sent: list[object] = []

    def send(_runtime_id: str, frame: object) -> None:
        sent.append(frame)
        assert repository.get_journal_event("session-1", frame.frame_id) is not None

    broker = ModelBroker(repository=repository, send_frame=send)
    await broker.handle_model_sample(_frame(), runtime_instance_id="runtime-1")
    assert sent


@pytest.mark.asyncio
async def test_terminal_duplicate_replays_committed_frames_after_transport_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    model = FakeStreamingModel()
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)

    def fail_after_commit(_runtime_id: str, _frame_value: object) -> None:
        raise RuntimeError("transport disconnected")

    first = ModelBroker(repository=repository, send_frame=fail_after_commit)
    with pytest.raises(ModelBrokerError, match="model response could not be persisted"):
        await first.handle_model_sample(_frame(), runtime_instance_id="runtime-1")

    assert model.calls == 1
    assert repository.list_model_requests("session-1")[0]["status"] == "completed"
    committed = repository.list_model_events("session-1", "request-1")
    assert [event["event_type"] for event in committed] == ["model.completion"]

    replayed: list[object] = []
    second = ModelBroker(
        repository=repository,
        send_frame=lambda _runtime_id, frame: replayed.append(frame),
    )
    await second.handle_model_sample(_frame(), runtime_instance_id="runtime-1")

    assert model.calls == 1
    assert [frame.type.value for frame in replayed] == ["model.completion"]
    assert replayed[0].frame_id == committed[0]["frame_id"]
    assert replayed[0].sequence == committed[0]["sequence"]


@pytest.mark.asyncio
async def test_duplicate_active_request_calls_provider_once_and_conflict_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    model = FakeStreamingModel([SimpleNamespace(content="once")])
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)
    broker = ModelBroker(repository=repository, send_frame=lambda _runtime, _frame: None)
    frame = _frame()

    await asyncio.gather(
        broker.handle_model_sample(frame, runtime_instance_id="runtime-1"),
        broker.handle_model_sample(frame, runtime_instance_id="runtime-1"),
    )
    assert model.calls == 1

    with pytest.raises(ModelBrokerConflict, match="model request identity conflict"):
        await broker.handle_model_sample(
            _frame(model_ref="different-model", frame_id="sample-frame-2"),
            runtime_instance_id="runtime-1",
        )
    assert model.calls == 1


@pytest.mark.asyncio
async def test_model_sample_correlation_mismatch_fails_closed_before_provider_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    model = FakeStreamingModel([SimpleNamespace(content="must not run")])
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)
    broker = ModelBroker(repository=repository, send_frame=lambda _runtime, _frame: None)

    with pytest.raises(ModelBrokerConflict, match="model request identity conflict"):
        await broker.handle_model_sample(
            _frame(correlation_id="wrong-correlation"),
            runtime_instance_id="runtime-1",
        )

    assert model.calls == 0
    assert repository.list_model_requests("session-1") == []


@pytest.mark.asyncio
async def test_stale_requested_fact_is_interrupted_without_replaying_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    model = FakeStreamingModel([SimpleNamespace(content="must not replay")])
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)
    sample = _frame()
    repository.append_model_request(
        session_id="session-1",
        frame_id=sample.frame_id,
        operation_id="operation-1",
        request=sample.payload.request.model_dump(mode="json"),
    )
    sent: list[object] = []
    broker = ModelBroker(repository=repository, send_frame=lambda _runtime, frame: sent.append(frame))

    await broker.handle_model_sample(sample, runtime_instance_id="runtime-1")

    assert model.calls == 0
    assert sent[-1].payload.error.code == "MODEL_REQUEST_ABORTED"
    assert repository.list_model_requests("session-1")[0]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_timeout_maps_to_safe_failed_error_without_provider_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    model = FakeStreamingModel(error=RuntimeError(f"Authorization: Bearer {PROVIDER_SECRET} at C:\\secret\\file"))
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)
    sent: list[object] = []
    broker = ModelBroker(repository=repository, send_frame=lambda _runtime, frame: sent.append(frame), timeout_seconds=0.01)

    await broker.handle_model_sample(_frame(), runtime_instance_id="runtime-1")

    error = sent[-1]
    assert error.type.value == "model.error"
    assert error.payload.error.code == "MODEL_PROVIDER_ERROR"
    assert PROVIDER_SECRET not in encode_frame(error).decode()
    assert "C:\\secret\\file" not in encode_frame(error).decode()
    assert repository.list_model_requests("session-1")[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_provider_timeout_and_abort_are_distinct_and_restart_does_not_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    timeout_model = BlockingStreamingModel()
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: timeout_model)
    sent: list[object] = []
    broker = ModelBroker(repository=repository, send_frame=lambda _runtime, frame: sent.append(frame), timeout_seconds=0.01)

    await broker.handle_model_sample(_frame(), runtime_instance_id="runtime-1")
    assert sent[-1].payload.error.code == "MODEL_PROVIDER_TIMEOUT"
    assert repository.list_model_requests("session-1")[0]["status"] == "failed"

    sessions2, repository2 = _session(tmp_path / "restart", status="idle")
    blocking = BlockingStreamingModel()
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: blocking)
    sent2: list[object] = []
    broker2 = ModelBroker(repository=repository2, send_frame=lambda _runtime, frame: sent2.append(frame), timeout_seconds=10)
    task = asyncio.create_task(broker2.handle_model_sample(_frame(), runtime_instance_id="runtime-1"))
    await blocking.started.wait()
    assert broker2.cancel_session("unrelated-session") == 0
    assert await asyncio.to_thread(broker2.cancel_session, "session-1") == 1
    await task
    assert sent2[-1].payload.error.code == "MODEL_REQUEST_ABORTED"
    assert repository2.list_model_requests("session-1")[0]["status"] == "interrupted"

    # A new broker instance sees the terminal interrupted fact and does not
    # auto-replay the provider stream after an API/worker reconnect.
    calls_before = blocking.calls
    broker3 = ModelBroker(repository=repository2, send_frame=lambda _runtime, _frame: sent2.append(_frame))
    await broker3.handle_model_sample(_frame(), runtime_instance_id="runtime-1")
    assert blocking.calls == calls_before
    assert sessions2.get_session("session-1") is not None


@pytest.mark.asyncio
async def test_model_broker_does_not_expose_provider_environment_or_secret_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, repository = _session(tmp_path)
    model = FakeStreamingModel([SimpleNamespace(content="safe")])
    monkeypatch.setenv("OPENAI_API_KEY", PROVIDER_SECRET)
    monkeypatch.setattr("agent_runtime.model_broker.get_chat_model", lambda _context: model)
    sent: list[object] = []
    broker = ModelBroker(repository=repository, send_frame=lambda _runtime, frame: sent.append(frame))

    await broker.handle_model_sample(_frame(), runtime_instance_id="runtime-1")

    assert os.environ["OPENAI_API_KEY"] == PROVIDER_SECRET
    for frame in sent:
        encoded = encode_frame(frame).decode()
        assert PROVIDER_SECRET not in encoded
        assert "api_key" not in encoded.lower()
        assert "authorization" not in encoded.lower()
