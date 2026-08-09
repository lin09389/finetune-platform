"""Focused regressions for non-blocking password work at the auth boundary."""

from __future__ import annotations

import asyncio
import threading

import pytest
from fastapi import HTTPException

from api import auth as auth_api
from security import jwt_auth as jwt_auth_module
from security.jwt_auth import JWTAuth

VALID_PASSWORD = "ValidPassword123"
JWT_SECRET = "auth-async-test-secret-32-bytes!!"


@pytest.fixture()
def jwt_auth(tmp_path) -> JWTAuth:
    return JWTAuth(secret_key=JWT_SECRET, db_path=str(tmp_path / "auth.db"))


@pytest.fixture()
def route_auth(jwt_auth: JWTAuth, monkeypatch) -> JWTAuth:
    monkeypatch.setattr(jwt_auth_module, "get_jwt_auth", lambda: jwt_auth)
    return jwt_auth


def _record_bcrypt_threads(monkeypatch, operation: str) -> list[int]:
    calls: list[int] = []
    original = getattr(jwt_auth_module.bcrypt, operation)

    def record(*args, **kwargs):
        calls.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(jwt_auth_module.bcrypt, operation, record)
    return calls


@pytest.mark.asyncio
async def test_register_offloads_hash_and_keeps_event_loop_schedulable(
    route_auth: JWTAuth, monkeypatch
):
    loop_thread = threading.get_ident()
    hash_threads = _record_bcrypt_threads(monkeypatch, "hashpw")
    loop_checkpoint = asyncio.Event()
    asyncio.get_running_loop().call_soon(loop_checkpoint.set)

    response = await auth_api.register(
        auth_api.RegisterRequest(username="async_register_user", password=VALID_PASSWORD)
    )

    assert response.token_type == "Bearer"
    assert response.expires_in > 0
    assert hash_threads
    assert all(thread_id != loop_thread for thread_id in hash_threads)
    assert loop_checkpoint.is_set()


@pytest.mark.asyncio
async def test_login_offloads_check_and_preserves_success_and_401(
    route_auth: JWTAuth, monkeypatch
):
    await auth_api.register(
        auth_api.RegisterRequest(username="async_login_user", password=VALID_PASSWORD)
    )
    check_threads = _record_bcrypt_threads(monkeypatch, "checkpw")
    loop_thread = threading.get_ident()

    response = await auth_api.login(
        auth_api.LoginRequest(username="async_login_user", password=VALID_PASSWORD)
    )
    assert response.token_type == "Bearer"
    assert response.expires_in > 0

    with pytest.raises(HTTPException) as exc_info:
        await auth_api.login(
            auth_api.LoginRequest(username="async_login_user", password="WrongPassword123")
        )

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "用户名或密码错误"
    assert len(check_threads) == 2
    assert all(thread_id != loop_thread for thread_id in check_threads)


@pytest.mark.asyncio
async def test_async_registration_rechecks_duplicate_after_concurrent_hashes(
    jwt_auth: JWTAuth, monkeypatch
):
    monkeypatch.setattr(jwt_auth, "_hash_password", lambda _password: "synthetic-hash")

    results = await asyncio.gather(
        *(
            jwt_auth.register_user_async("same_async_user", VALID_PASSWORD)
            for _ in range(8)
        )
    )

    assert sum(result is not None for result in results) == 1
    assert sum(result is None for result in results) == 7


@pytest.mark.asyncio
async def test_async_auth_propagates_hash_and_check_worker_exceptions(
    jwt_auth: JWTAuth, monkeypatch
):
    hash_error = RuntimeError("hash worker failure")

    def fail_hash(_password):
        raise hash_error

    monkeypatch.setattr(jwt_auth, "_hash_password", fail_hash)
    with pytest.raises(RuntimeError) as hash_exc_info:
        await jwt_auth.register_user_async("hash_error_user", VALID_PASSWORD)
    assert hash_exc_info.value is hash_error

    monkeypatch.setattr(jwt_auth, "_hash_password", lambda _password: "synthetic-hash")
    user_id = jwt_auth.register_user("check_error_user", VALID_PASSWORD)
    assert user_id

    check_error = RuntimeError("check worker failure")

    def fail_check(_password, _password_hash):
        raise check_error

    monkeypatch.setattr(jwt_auth, "_verify_password", fail_check)
    with pytest.raises(RuntimeError) as check_exc_info:
        await jwt_auth.authenticate_async("check_error_user", VALID_PASSWORD)
    assert check_exc_info.value is check_error


@pytest.mark.asyncio
async def test_register_duplicate_keeps_409_semantics(route_auth: JWTAuth):
    request = auth_api.RegisterRequest(username="duplicate_async_user", password=VALID_PASSWORD)
    await auth_api.register(request)

    with pytest.raises(HTTPException) as exc_info:
        await auth_api.register(request)

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "用户名已存在"


@pytest.mark.asyncio
async def test_register_weak_password_keeps_400_semantics(route_auth: JWTAuth):
    with pytest.raises(HTTPException) as exc_info:
        await auth_api.register(
            auth_api.RegisterRequest(username="weak_async_user", password="lowercase123")
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "密码需包含至少一个大写字母"


def test_sync_auth_methods_remain_compatible(jwt_auth: JWTAuth):
    user_id = jwt_auth.register_user("sync_compat_user", VALID_PASSWORD)

    assert user_id
    assert jwt_auth.authenticate("sync_compat_user", VALID_PASSWORD) == user_id
    assert jwt_auth.authenticate("sync_compat_user", "WrongPassword123") is None
