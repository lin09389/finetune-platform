import asyncio
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api import evaluation


class DummySettings:
    def __init__(self, root: Path):
        self.outputs_dir_resolved = root / "outputs"
        self.datasets_dir_resolved = root / "datasets"

@pytest.fixture
def test_app(tmp_path: Path, monkeypatch):
    settings = DummySettings(tmp_path)
    monkeypatch.setattr(evaluation, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(evaluation.router, prefix="/evaluation")
    return app

@pytest.mark.asyncio
async def test_sse_stream_receives_updates_incrementally(test_app, tmp_path: Path):
    run_id = "test_run_123"
    path = tmp_path / "outputs" / "evaluations" / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "run_id": run_id,
        "status": "running",
        "cases": []
    }
    await evaluation._write_run_payload(run_id, payload)

    async def simulate_background_flush():
        await asyncio.sleep(0.5)
        for i in range(1, 4):
            payload["cases"].append({"case_index": i, "base_output": f"out_{i}"})
            if i == 3:
                payload["status"] = "completed"
            async with evaluation._get_run_lock(run_id):
                await evaluation._write_run_payload(run_id, payload)
            if run_id in evaluation._run_events:
                evaluation._run_events[run_id].set()
            await asyncio.sleep(0.5)

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bg_task = asyncio.create_task(simulate_background_flush())

        events = []
        async with client.stream("GET", f"/evaluation/runs/{run_id}/stream") as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    events.append(data)
                    if data.get("status") == "completed":
                        break

        await bg_task

        assert len(events) >= 3
        assert len(events[-1]["cases"]) == 3
        assert events[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_sse_serializes_only_changed_versions_and_emits_one_terminal_event(monkeypatch):
    run_id = "versioned-sse-regression"
    cases = [{"case_index": 0, "base_output": "stable"}]
    terminal_cases = [*cases, {"case_index": 1, "base_output": "done"}]
    records = [
        ({"run_id": run_id, "status": "running", "cases": cases}, 1),
        ({"run_id": run_id, "status": "running", "cases": cases}, 1),
        ({"run_id": run_id, "status": "completed", "cases": terminal_cases}, 2),
    ]
    record_index = 0
    payload_index = 0
    payload_records = [records[0], records[0], records[1], records[2]]

    async def fake_read_payload(_run_id):
        nonlocal payload_index
        record = payload_records[min(payload_index, len(payload_records) - 1)]
        payload_index += 1
        return record[0]

    async def fake_read_record(_run_id):
        nonlocal record_index
        record = records[min(record_index, len(records) - 1)]
        record_index += 1
        return record

    monkeypatch.setattr(evaluation, "_read_run_payload", fake_read_payload)
    monkeypatch.setattr(evaluation, "_read_run_record", fake_read_record, raising=False)

    original_dumps = evaluation.json.dumps
    direct_case_serializations = 0

    def spy_dumps(value, *args, **kwargs):
        nonlocal direct_case_serializations
        if value is cases:
            direct_case_serializations += 1
        return original_dumps(value, *args, **kwargs)

    monkeypatch.setattr(evaluation.json, "dumps", spy_dumps)

    response = await evaluation.stream_evaluation_run(run_id)

    async def notify_updates():
        while run_id not in evaluation._run_events:
            await asyncio.sleep(0)
        stream_event = evaluation._run_events[run_id]
        await asyncio.sleep(0.05)
        stream_event.set()
        await asyncio.sleep(0.05)
        stream_event.set()

    notifier = asyncio.create_task(notify_updates())
    events = []
    async for chunk in response.body_iterator:
        for line in chunk.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    await notifier

    assert [event["status"] for event in events] == ["running", "completed"]
    assert sum(event["status"] == "completed" for event in events) == 1
    assert direct_case_serializations == 0

@pytest.mark.asyncio
async def test_standalone_judge_workflow(test_app, tmp_path: Path, monkeypatch):
    run_id = "test_run_456"
    path = tmp_path / "outputs" / "evaluations" / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "run_id": run_id,
        "scenario": "qa_assistant",
        "status": "completed",
        "cases": [
            {
                "prompt": "Hello",
                "base_output": "Hi",
                "finetuned_output": "Hello world",
                "human_score": {
                    "case_index": 0,
                    "score": "bad",
                    "notes": "LLM Auto Evaluated"
                }
            }
        ]
    }
    await evaluation._write_run_payload(run_id, payload)

    async def mock_run_model_inference_batch_with_retry(*args, **kwargs):
        # Select the fine-tuned answer in the deterministic blind A/B ordering.
        prompts = kwargs.get("prompts")
        import hashlib

        swapped = hashlib.sha256(b"Hello").digest()[0] % 2 == 1
        winner = "a" if swapped else "b"
        return [json.dumps({"winner": winner, "reason": "better"})] * len(prompts)

    monkeypatch.setattr(evaluation, "run_model_inference_batch_with_retry", mock_run_model_inference_batch_with_retry)

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(f"/evaluation/runs/{run_id}/judge", json={"judge_model": "gpt-4"})
        assert resp.status_code == 200

        # Poll till status complete
        for _ in range(50):
            resp = await client.get(f"/evaluation/runs/{run_id}")
            data = resp.json()
            if data["status"] == "completed":
                assert data["cases"][0]["human_score"]["score"] == "good"
                assert data["cases"][0]["human_score"]["notes"] == "LLM Auto Evaluated"
                assert data["cases"][0]["human_score"]["source"] == "llm_judge"
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("Judge task did not complete in time")
