"""5xx 错误详情脱敏（Task 3）与生产环境文档门控（Task 4）。

脱敏契约：
- HTTPException(status>=500) 的自由文本 detail 在非 DEBUG 下替换为通用消息，
  原始 detail 只进服务端日志；
- status<500（404/400 等）与结构化 ``{"error": {...}}`` 契约体原样保留；
- DEBUG=true 时 5xx detail 透传（请求时读取环境变量）。

文档门控契约：production/staging 下 /docs、/redoc、/openapi.json 全部 404。
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from apps.factory import http_exception_handler, sanitized_http_exception_handler

_SECRET_DETAIL = "secret: C:\\internal\\path"


def _client_with_factory_handlers() -> TestClient:
    """最小 FastAPI 应用，注册与 factory 相同的两个 HTTP 异常处理器。"""
    app = FastAPI()
    app.add_exception_handler(HTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, sanitized_http_exception_handler)  # type: ignore[arg-type]

    @app.get("/boom")
    async def boom():
        raise HTTPException(status_code=500, detail=_SECRET_DETAIL)

    @app.get("/not-found-raise")
    async def not_found_raise():
        raise HTTPException(status_code=404, detail="resource gone")

    @app.get("/bad-request")
    async def bad_request():
        raise HTTPException(status_code=400, detail="invalid input")

    return TestClient(app, raise_server_exceptions=False)


def test_5xx_detail_sanitized_when_not_debug(monkeypatch):
    monkeypatch.delenv("DEBUG", raising=False)
    client = _client_with_factory_handlers()

    resp = client.get("/boom")

    assert resp.status_code == 500
    body = resp.json()
    assert body["error"] == "Internal server error"
    assert body["detail"] == "Internal server error"
    assert "secret" not in resp.text
    assert "internal" not in resp.text.lower().replace("internal server error", "")


def test_5xx_detail_preserved_when_debug(monkeypatch):
    # DEBUG 判断在请求时读取环境变量
    monkeypatch.setenv("DEBUG", "true")
    client = _client_with_factory_handlers()

    resp = client.get("/boom")

    assert resp.status_code == 500
    # DEBUG 下走原有透传格式（detail 保留在 message 字段）
    assert resp.json()["error"]["message"] == _SECRET_DETAIL


def test_4xx_detail_preserved(monkeypatch):
    monkeypatch.delenv("DEBUG", raising=False)
    client = _client_with_factory_handlers()

    raised404 = client.get("/not-found-raise")
    assert raised404.status_code == 404
    assert "resource gone" in raised404.text

    bad_request = client.get("/bad-request")
    assert bad_request.status_code == 400
    assert "invalid input" in bad_request.text

    # 框架级 404（未注册路由，starlette 抛出）走 sanitized handler 默认透传
    framework404 = client.get("/no-such-route")
    assert framework404.status_code == 404
    assert "Not Found" in framework404.text


def test_structured_error_contract_detail_not_sanitized(monkeypatch):
    """OpenAI 兼容等结构化 ``{"error": {...}}`` 契约体 5xx 原样透传。"""
    monkeypatch.delenv("DEBUG", raising=False)
    app = FastAPI()
    app.add_exception_handler(HTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, sanitized_http_exception_handler)  # type: ignore[arg-type]

    @app.get("/contract-error")
    async def contract_error():
        raise HTTPException(
            status_code=502,
            detail={
                "error": {
                    "message": "local inference failed",
                    "type": "server_error",
                    "param": None,
                    "code": "inference_error",
                }
            },
        )

    resp = TestClient(app, raise_server_exceptions=False).get("/contract-error")

    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "inference_error"
    assert resp.json()["error"]["message"] == "local inference failed"


# ---------------------------------------------------------------------------
# 生产环境文档门控（Task 4）
# ---------------------------------------------------------------------------


def test_production_environment_disables_docs_and_openapi(monkeypatch):
    from apps.factory import create_application
    from core.config import settings

    monkeypatch.setattr(settings, "environment", "production")
    app_prod = create_application("combined")
    client_prod = TestClient(app_prod)

    assert client_prod.get("/docs").status_code == 404
    assert client_prod.get("/redoc").status_code == 404
    assert client_prod.get("/openapi.json").status_code == 404

    # 恢复 development 后文档恢复可用
    monkeypatch.setattr(settings, "environment", "development")
    app_dev = create_application("combined")
    client_dev = TestClient(app_dev)

    assert client_dev.get("/docs").status_code == 200
    assert client_dev.get("/redoc").status_code == 200
    assert client_dev.get("/openapi.json").status_code == 200


def test_staging_environment_disables_docs_and_openapi(monkeypatch):
    from apps.factory import create_application
    from core.config import settings

    monkeypatch.setattr(settings, "environment", "staging")
    app_staging = create_application("combined")
    client_staging = TestClient(app_staging)

    assert client_staging.get("/docs").status_code == 404
    assert client_staging.get("/openapi.json").status_code == 404
