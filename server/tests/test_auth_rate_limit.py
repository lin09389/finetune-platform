"""认证端点专用限流（Task 2）。

核心契约：
- /auth/login 与 /auth/register 有独立的每 IP 滑动窗口限流；
- 该限流只受 settings.auth_rate_limit_enabled 控制，绝不读取
  ENABLE_RATE_LIMIT——全局限流关闭时认证端点防护依然生效；
- 超限返回 429 JSONResponse（含 Retry-After 头与通用错误信息）。
"""

from __future__ import annotations

import main
from fastapi.testclient import TestClient

import apps.factory as factory

_LOGIN_PAYLOAD = {"username": "auth-rate-limit-user", "password": "wrong-password"}
_REGISTER_PAYLOAD = {"username": "auth-rate-limit-user", "password": "wrong-password"}


def _client_with_auth_limits(
    monkeypatch,
    *,
    login_limit: int = 2,
    register_limit: int = 2,
    enabled: bool = True,
) -> TestClient:
    """以低阈值重建认证限流器并挂回 factory 模块（测试后自动恢复）。"""
    monkeypatch.setattr(factory.settings, "auth_rate_limit_enabled", enabled)
    monkeypatch.setattr(factory.settings, "auth_login_rate_limit", login_limit)
    monkeypatch.setattr(factory.settings, "auth_register_rate_limit", register_limit)
    monkeypatch.setattr(factory.settings, "auth_rate_limit_window", 60)
    monkeypatch.setattr(factory, "_auth_rate_limiter", factory.build_auth_rate_limiter())
    return TestClient(main.app)


def test_login_rate_limit_returns_429_with_retry_after(monkeypatch):
    monkeypatch.delenv("ENABLE_RATE_LIMIT", raising=False)
    client = _client_with_auth_limits(monkeypatch, login_limit=2)

    # 前两次请求未超限：限流放行到路由（无效凭据 → 401，与限流无关）
    for _ in range(2):
        resp = client.post("/auth/login", json=_LOGIN_PAYLOAD)
        assert resp.status_code != 429

    # 第 3 次超过每 IP 上限 → 429，先于路由执行
    blocked = client.post("/auth/login", json=_LOGIN_PAYLOAD)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers
    assert int(blocked.headers["Retry-After"]) >= 1
    body = blocked.json()
    assert body["error"] == "auth_rate_limit_exceeded"
    assert "Too many authentication attempts" in body["detail"]


def test_auth_rate_limit_independent_of_global_rate_limit_switch(monkeypatch):
    # 全局限流显式关闭……
    monkeypatch.setenv("ENABLE_RATE_LIMIT", "false")
    client = _client_with_auth_limits(monkeypatch, login_limit=2)

    # ……认证端点限流依然生效（本需求核心：绝不读取 ENABLE_RATE_LIMIT）
    for _ in range(2):
        resp = client.post("/auth/login", json=_LOGIN_PAYLOAD)
        assert resp.status_code != 429
    blocked = client.post("/auth/login", json=_LOGIN_PAYLOAD)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers

    # 全局限流关闭对非认证路径生效（/health 不受认证限流影响）
    assert client.get("/health").status_code == 200


def test_register_rate_limit_returns_429(monkeypatch):
    monkeypatch.delenv("ENABLE_RATE_LIMIT", raising=False)
    client = _client_with_auth_limits(monkeypatch, register_limit=2)

    for _ in range(2):
        resp = client.post("/auth/register", json=_REGISTER_PAYLOAD)
        assert resp.status_code != 429

    blocked = client.post("/auth/register", json=_REGISTER_PAYLOAD)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_auth_rate_limit_disabled_lets_requests_through(monkeypatch):
    monkeypatch.delenv("ENABLE_RATE_LIMIT", raising=False)
    client = _client_with_auth_limits(monkeypatch, login_limit=2, enabled=False)

    for _ in range(5):
        resp = client.post("/auth/login", json=_LOGIN_PAYLOAD)
        assert resp.status_code != 429
