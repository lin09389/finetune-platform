"""
数据集 API 测试
"""
import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api import datasets as datasets_module
from main import app

client = TestClient(app)


async def _assert_dataset_route_heartbeat_progress(coro_factory):
    ready = asyncio.Event()
    finished = False
    heartbeat_count = 0

    async def heartbeat():
        nonlocal heartbeat_count
        ready.set()
        await asyncio.sleep(0)
        while not finished:
            heartbeat_count += 1
            await asyncio.sleep(0.001)

    heartbeat_task = asyncio.create_task(heartbeat())
    await ready.wait()
    try:
        result = await coro_factory()
    finally:
        finished = True
        await heartbeat_task

    assert heartbeat_count > 0
    return result


class TestDatasetAPI:
    """数据集 API 测试"""

    def test_list_datasets(self):
        """测试列出数据集"""
        response = client.get("/datasets/list")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)

    def test_upload_validation(self):
        """测试上传参数验证"""
        # 测试空请求
        response = client.post("/datasets/upload")
        assert response.status_code == 422

    def test_get_statistics_not_found(self):
        """测试获取不存在的数据集统计"""
        response = client.get("/datasets/nonexistent/statistics")
        assert response.status_code == 404

    def test_delete_not_found(self):
        """测试删除不存在的数据集"""
        response = client.delete("/datasets/nonexistent")
        assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("route_name", ["list_datasets", "list_datasets_compat"])
async def test_dataset_list_routes_do_not_block_event_loop_on_slow_enumeration(monkeypatch, route_name):
    def slow_enumeration():
        time.sleep(0.05)
        return []

    monkeypatch.setattr(datasets_module, "get_datasets_list", slow_enumeration)
    route = getattr(datasets_module, route_name)

    assert await _assert_dataset_route_heartbeat_progress(route) == []


def test_dataset_listing_caches_recursive_size_until_info_changes(monkeypatch, tmp_path: Path):
    dataset_path = tmp_path / "demo"
    dataset_path.mkdir()
    info_path = dataset_path / "info.json"
    info_path.write_text(
        '{"name":"demo","format":"jsonl","samples":1}',
        encoding="utf-8",
    )
    (dataset_path / "data.jsonl").write_text('{"text":"hello"}\n', encoding="utf-8")
    monkeypatch.setattr(datasets_module, "get_datasets_dir", lambda: tmp_path)

    original_rglob = Path.rglob
    rglob_calls = 0

    def counting_rglob(path, pattern):
        nonlocal rglob_calls
        if path == dataset_path:
            rglob_calls += 1
        return original_rglob(path, pattern)

    monkeypatch.setattr(Path, "rglob", counting_rglob)

    first = datasets_module.get_datasets_list()
    second = datasets_module.get_datasets_list()
    assert first == second
    assert rglob_calls == 1

    info_path.write_text(
        '{"name":"demo","format":"jsonl","samples":2}',
        encoding="utf-8",
    )
    datasets_module.get_datasets_list()
    assert rglob_calls == 2
