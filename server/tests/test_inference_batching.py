import asyncio

import pytest

from api.inference.backends.base import GenerationResult
from api.inference.pipeline import LocalInferencePipeline
from core.batching import DynamicBatcher


@pytest.mark.asyncio
async def test_local_inference_pipeline_attaches_queue_metadata():
    pipeline = LocalInferencePipeline()

    async def make_result():
        await asyncio.sleep(0.01)
        return GenerationResult(
            text="ok",
            tokens_generated=2,
            finish_reason="stop",
            model="demo",
            metadata={},
        )

    results = await asyncio.gather(
        pipeline.submit(
            pipeline_key="huggingface:demo:generate",
            prompt="hello",
            max_batch_size=4,
            max_wait_ms=20,
            timeout=5.0,
            executor=make_result,
        ),
        pipeline.submit(
            pipeline_key="huggingface:demo:generate",
            prompt="world",
            max_batch_size=4,
            max_wait_ms=20,
            timeout=5.0,
            executor=make_result,
        ),
    )

    assert all(isinstance(item, GenerationResult) for item in results)
    assert all("queue_wait_ms" in item.metadata for item in results)
    assert all(item.metadata["batch_size"] >= 1 for item in results)

    stats = pipeline.get_stats()
    assert "huggingface:demo:generate" in stats
    assert stats["huggingface:demo:generate"]["total_requests"] == 2

    await pipeline.shutdown()


@pytest.mark.asyncio
async def test_batcher_does_not_retain_completed_batch_results():
    batcher = DynamicBatcher(max_batch_size=1, max_wait_time=0.001)
    await batcher.start()
    try:
        await asyncio.gather(
            batcher.submit("first"),
            batcher.submit("second"),
            batcher.submit("third"),
        )

        assert not getattr(batcher, "_results", {})
    finally:
        await batcher.stop()


@pytest.mark.asyncio
async def test_batcher_does_not_retain_failed_timed_out_or_cancelled_results():
    batcher = DynamicBatcher(max_batch_size=1, max_wait_time=0.001, timeout=1.0)
    await batcher.start()
    try:
        async def fail(_batch):
            raise ValueError("boom")

        batcher.set_processor(fail)
        with pytest.raises(ValueError, match="boom"):
            await batcher.submit("failed")
        assert batcher.get_pending_count() == 0
        assert not getattr(batcher, "_results", {})

        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def block(_batch):
            started.set()
            await release.wait()
            finished.set()
            return [{"response": "ok"}]

        batcher.set_processor(block)
        timed_out = await batcher.submit("timed out", timeout=0.001)
        assert timed_out["error"] == "timeout"
        assert batcher.get_pending_count() == 0
        await started.wait()
        release.set()
        await finished.wait()
        assert not getattr(batcher, "_results", {})

        started.clear()
        release.clear()
        finished.clear()
        cancelled = asyncio.create_task(batcher.submit("cancelled"))
        await started.wait()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert batcher.get_pending_count() == 0
        release.set()
        await finished.wait()
        assert not getattr(batcher, "_results", {})
    finally:
        await batcher.stop()


@pytest.mark.asyncio
async def test_batcher_stop_cancels_pending_and_drains_queued_requests():
    batcher = DynamicBatcher(max_batch_size=1, max_wait_time=0.001, timeout=10.0)
    started = asyncio.Event()

    async def block(_batch):
        started.set()
        await asyncio.Future()

    batcher.set_processor(block)
    await batcher.start()
    first = asyncio.create_task(batcher.submit("running"))
    second = None
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        second = asyncio.create_task(batcher.submit("queued"))
        for _ in range(100):
            if batcher.get_queue_size() == 1:
                break
            await asyncio.sleep(0.001)
        assert batcher.get_queue_size() == 1

        await batcher.stop()

        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(asyncio.CancelledError):
            await second
        assert batcher.get_queue_size() == 0
        assert batcher.get_pending_count() == 0
    finally:
        if second is not None and not second.done():
            second.cancel()
        if not first.done():
            first.cancel()
        if batcher.get_stats()["is_running"]:
            await batcher.stop()
