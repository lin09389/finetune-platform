"""Security regression tests for the user-code execution surface."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import code_executor
from api.code_executor import execute_python_code
from security.auth_middleware import get_current_user, get_current_user_optional
from security.jwt_auth import Role, TokenPayload


@pytest.mark.asyncio
async def test_python_user_code_cannot_read_service_environment(monkeypatch) -> None:
    monkeypatch.setenv("JWT_SECRET_KEY", "do-not-leak-jwt")
    monkeypatch.setenv("INFERENCE_INTERNAL_API_KEY", "do-not-leak-inference")
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-leak-provider")

    result = await execute_python_code(
        """
import os
print(os.getenv("JWT_SECRET_KEY", "missing"))
print(os.getenv("INFERENCE_INTERNAL_API_KEY", "missing"))
print(os.getenv("OPENAI_API_KEY", "missing"))
""",
        timeout=5,
        memory_limit_mb=64,
    )

    assert result.success is True
    assert result.stdout.splitlines() == ["missing", "missing", "missing"]


def test_code_execute_rejects_non_admin_user(monkeypatch) -> None:
    from core import config as config_mod

    monkeypatch.setattr(config_mod.settings, "enable_auth", True)
    user = TokenPayload(user_id="user-1", username="student", role=Role.USER)
    app = FastAPI()
    app.include_router(code_executor.router, prefix="/code")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_user_optional] = lambda: user

    response = TestClient(app).post(
        "/code/execute",
        json={"language": "python", "code": "print('should-not-run')"},
    )

    assert response.status_code == 403


def test_code_execute_requires_authentication_when_enabled(monkeypatch) -> None:
    from core import config as config_mod

    monkeypatch.setattr(config_mod.settings, "enable_auth", True)
    app = FastAPI()
    app.include_router(code_executor.router, prefix="/code")
    app.dependency_overrides[get_current_user_optional] = lambda: None

    response = TestClient(app).post(
        "/code/execute",
        json={"language": "python", "code": "print('should-not-run')"},
    )

    assert response.status_code == 401


def test_code_execute_allows_admin_user(monkeypatch) -> None:
    from core import config as config_mod

    monkeypatch.setattr(config_mod.settings, "enable_auth", True)
    admin = TokenPayload(user_id="admin-1", username="admin", role=Role.ADMIN)
    app = FastAPI()
    app.include_router(code_executor.router, prefix="/code")
    app.dependency_overrides[get_current_user_optional] = lambda: admin

    response = TestClient(app).post(
        "/code/execute",
        json={"language": "python", "code": "print('admin-ok')"},
    )

    assert response.status_code == 200
    assert response.json()["stdout"].strip() == "admin-ok"


def test_code_execute_fails_closed_in_production_even_for_admin(monkeypatch) -> None:
    from core import config as config_mod

    monkeypatch.setattr(config_mod.settings, "enable_auth", True)
    monkeypatch.setattr(config_mod.settings, "environment", "production")
    admin = TokenPayload(user_id="admin-1", username="admin", role=Role.ADMIN)
    app = FastAPI()
    app.include_router(code_executor.router, prefix="/code")
    app.dependency_overrides[get_current_user_optional] = lambda: admin

    response = TestClient(app).post(
        "/code/execute",
        json={"language": "python", "code": "print('should-not-run')"},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "host_code_execution_disabled"
