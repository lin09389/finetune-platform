"""Persistence boundary for cloud provider credentials and metadata."""

from __future__ import annotations

import base64
import hashlib
import logging
from datetime import datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

# 静态加密密文前缀：带前缀视为 v1 密文，否则按 legacy 明文懒兼容读取。
ENCRYPTED_PREFIX = "enc:v1:"

_fernet_cache: tuple[str, Fernet] | None = None


def _resolve_encryption_secret() -> str:
    """Resolve the persistent secret used to derive the Fernet key.

    优先使用专用 ENCRYPTION_KEY；缺省回退 JWT_SECRET_KEY（项目 fail-closed
    必填配置，保证任何可启动环境下静态密文均可解密且跨重启稳定）。
    """
    from core.config import settings

    secret = str(getattr(settings, "encryption_key", None) or "").strip()
    if secret:
        return secret
    jwt_secret = str(getattr(settings, "jwt_secret_key", None) or "").strip()
    if jwt_secret:
        return jwt_secret
    raise ValueError("ENCRYPTION_KEY 或 JWT_SECRET_KEY 必须配置，才能加密云端 API Key（fail-closed）")


def _fernet() -> Fernet:
    global _fernet_cache
    secret = _resolve_encryption_secret()
    if _fernet_cache is not None and _fernet_cache[0] == secret:
        return _fernet_cache[1]
    derived = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    cipher = Fernet(derived)
    _fernet_cache = (secret, cipher)
    return cipher


def encrypt_api_key(plaintext: str) -> str:
    """Encrypt a cloud provider API key into a ``enc:v1:`` ciphertext."""
    if not plaintext or plaintext.startswith(ENCRYPTED_PREFIX):
        return plaintext
    return ENCRYPTED_PREFIX + _fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_api_key(value: str) -> str:
    """Decrypt an API key; legacy plaintext values are returned as-is."""
    if not value.startswith(ENCRYPTED_PREFIX):
        return value
    token = value.removeprefix(ENCRYPTED_PREFIX)
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("无法解密云端 API Key（加密密钥可能已变更），请重新保存该供应商的 API Key") from exc


class CloudProviderRepository:
    """Owns the secure-storage representation of a cloud provider.

    The payload shape deliberately remains compatible with legacy
    ``cloud_<provider>_key`` records while preventing callers from duplicating
    custom-provider index management. ``api_key`` is encrypted at rest
    (``enc:v1:`` prefix) on every write and decrypted on every read, so all
    consumers transparently observe plaintext while persisted records never
    contain it.
    """

    INDEX_KEY = "cloud_custom_provider_index"

    def __init__(self, storage: Any) -> None:
        self._storage = storage

    @staticmethod
    def _key(provider_id: str) -> str:
        provider_id = provider_id.strip()
        if not provider_id:
            raise ValueError("provider id is required")
        return f"cloud_{provider_id}_key"

    @staticmethod
    def _with_encrypted_api_key(record: dict[str, Any]) -> dict[str, Any]:
        payload = dict(record)
        api_key = payload.get("api_key")
        if isinstance(api_key, str) and api_key:
            payload["api_key"] = encrypt_api_key(api_key)
        return payload

    def get(self, provider_id: str) -> dict[str, Any]:
        value = self._storage.get(self._key(provider_id)) or {}
        if not isinstance(value, dict):
            return {}
        record = dict(value)
        api_key = record.get("api_key")
        if isinstance(api_key, str) and api_key:
            record["api_key"] = decrypt_api_key(api_key)
        return record

    def custom_provider_ids(self) -> list[str]:
        index = self._storage.get(self.INDEX_KEY) or {}
        values = index.get("providers", []) if isinstance(index, dict) else []
        return sorted({str(value).strip() for value in values if str(value).strip()})

    def configured_provider_ids(self) -> list[str]:
        """Return providers with persisted records, including legacy built-ins."""
        list_keys = getattr(self._storage, "list_keys", None)
        if not callable(list_keys):
            return self.custom_provider_ids()
        return sorted(
            key.removeprefix("cloud_").removesuffix("_key")
            for key in list_keys()
            if isinstance(key, str) and key.startswith("cloud_") and key.endswith("_key")
        )

    def add_custom_provider_id(self, provider_id: str) -> None:
        provider_id = provider_id.strip()
        if not provider_id:
            raise ValueError("provider id is required")
        self._storage.store(self.INDEX_KEY, {"providers": sorted({*self.custom_provider_ids(), provider_id})})

    def remove_custom_provider_id(self, provider_id: str) -> None:
        self._storage.store(self.INDEX_KEY, {"providers": [item for item in self.custom_provider_ids() if item != provider_id]})

    def save(self, provider_id: str, payload: dict[str, Any], *, custom: bool) -> dict[str, Any]:
        existing = self.get(provider_id)
        api_key = str(payload.get("api_key") or "").strip() or str(existing.get("api_key") or "")
        if not api_key:
            raise ValueError("新增供应商时必须填写 API Key")
        models = [str(model).strip() for model in payload.get("models", []) if str(model).strip()]
        stored = {
            **existing,
            **payload,
            "api_key": api_key,
            "created_at": existing.get("created_at") or datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "models": models,
            "default_model": str(payload.get("default_model") or (models[0] if models else existing.get("default_model") or "")),
        }
        self._storage.store(self._key(provider_id), self._with_encrypted_api_key(stored))
        if custom:
            self.add_custom_provider_id(provider_id)
        return stored

    def update(self, provider_id: str, **changes: Any) -> dict[str, Any]:
        current = self.get(provider_id)
        if not current:
            raise ValueError(f"未配置 {provider_id} 的 API Key")
        current.update(changes)
        current["updated_at"] = datetime.now().isoformat()
        self._storage.store(self._key(provider_id), self._with_encrypted_api_key(current))
        return current

    def delete(self, provider_id: str) -> None:
        self._storage.delete(self._key(provider_id))
        self.remove_custom_provider_id(provider_id)

    def redacted(self, provider_id: str) -> dict[str, Any]:
        value = self.get(provider_id)
        if not value:
            return {}
        return {key: item for key, item in value.items() if key != "api_key"}
