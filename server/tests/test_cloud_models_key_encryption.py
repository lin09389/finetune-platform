"""At-rest encryption tests for cloud provider API keys (``enc:v1:`` scheme).

Repository-level cases mirror ``test_cloud_models_repository.py`` (MemoryStorage),
API-level cases mirror ``test_cloud_ai.py`` (direct coroutine calls against the
real ``secure_storage`` singleton with unique provider ids).
"""
from __future__ import annotations

import asyncio
import uuid

import pytest
from cloud_models.repository import ENCRYPTED_PREFIX, CloudProviderRepository


class MemoryStorage:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    def get(self, key: str):
        return self.values.get(key)

    def store(self, key: str, value: object) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)

    def list_keys(self) -> list[str]:
        return list(self.values)


def _persisted(storage: MemoryStorage, provider_id: str) -> dict:
    value = storage.values[f"cloud_{provider_id}_key"]
    assert isinstance(value, dict)
    return value


def test_save_persists_encrypted_api_key_at_rest():
    storage = MemoryStorage()
    repository = CloudProviderRepository(storage)

    repository.save("custom", {"api_key": "plain-secret-value", "models": ["m1"]}, custom=True)

    persisted_api_key = _persisted(storage, "custom")["api_key"]
    assert isinstance(persisted_api_key, str)
    assert persisted_api_key.startswith(ENCRYPTED_PREFIX)
    assert "plain-secret-value" not in persisted_api_key


def test_save_returns_plaintext_view_and_get_roundtrips():
    storage = MemoryStorage()
    repository = CloudProviderRepository(storage)

    saved = repository.save("custom", {"api_key": "plain-secret-value"}, custom=True)

    assert saved["api_key"] == "plain-secret-value"
    assert repository.get("custom")["api_key"] == "plain-secret-value"


def test_legacy_plaintext_record_reads_back_as_is():
    storage = MemoryStorage()
    repository = CloudProviderRepository(storage)
    storage.store("cloud_legacy_key", {"api_key": "legacy-plain-key", "name": "Legacy"})

    record = repository.get("legacy")

    assert record["api_key"] == "legacy-plain-key"
    assert record["name"] == "Legacy"


def test_legacy_plaintext_is_reencrypted_on_next_save():
    storage = MemoryStorage()
    repository = CloudProviderRepository(storage)
    storage.store("cloud_legacy_key", {"api_key": "legacy-plain-key"})

    repository.save("legacy", {"api_key": "legacy-plain-key", "models": ["m1"]}, custom=False)

    persisted_api_key = _persisted(storage, "legacy")["api_key"]
    assert isinstance(persisted_api_key, str)
    assert persisted_api_key.startswith(ENCRYPTED_PREFIX)
    assert "legacy-plain-key" not in persisted_api_key


def test_update_keeps_ciphertext_at_rest_and_roundtrips():
    storage = MemoryStorage()
    repository = CloudProviderRepository(storage)
    repository.save("custom", {"api_key": "plain-secret-value"}, custom=True)

    repository.update("custom", streaming_status="supported", streaming_supported=True)

    persisted_api_key = _persisted(storage, "custom")["api_key"]
    assert isinstance(persisted_api_key, str)
    assert persisted_api_key.startswith(ENCRYPTED_PREFIX)
    record = repository.get("custom")
    assert record["api_key"] == "plain-secret-value"
    assert record["streaming_status"] == "supported"


def test_get_fails_closed_when_encryption_key_rotated(monkeypatch):
    from core.config import settings

    storage = MemoryStorage()
    repository = CloudProviderRepository(storage)
    repository.save("custom", {"api_key": "plain-secret-value"}, custom=True)

    monkeypatch.setattr(settings, "encryption_key", "rotated-encryption-key-32-bytes-xxxx")

    with pytest.raises(ValueError, match="无法解密云端 API Key"):
        repository.get("custom")


def test_api_key_endpoints_mask_decrypted_value_only():
    import importlib

    cloud_chat = importlib.import_module("api.cloud_chat")
    from security.encryption import secure_storage

    provider_id = f"mask-{uuid.uuid4().hex[:8]}"
    plaintext = "abcd1234efgh5678wxyz"
    request = cloud_chat.APIKeyRequest(provider=provider_id, api_key=plaintext, name="Mock", models=["mock-model"])

    try:
        asyncio.run(cloud_chat.set_api_key(request, http_request=None, current_user=None))

        at_rest = secure_storage.get(f"cloud_{provider_id}_key") or {}
        assert str(at_rest.get("api_key", "")).startswith(ENCRYPTED_PREFIX)
        assert plaintext not in str(at_rest.get("api_key", ""))

        status = asyncio.run(cloud_chat.get_api_key_status(provider_id))
        assert status.has_key is True
        assert status.masked_key == "abcd...wxyz"
        assert plaintext not in (status.masked_key or "")
        assert ENCRYPTED_PREFIX not in (status.masked_key or "")

        listing = asyncio.run(cloud_chat.list_api_keys())
        entry = next(item for item in listing["keys"] if item["id"] == provider_id)
        assert entry["masked_key"] == "abcd...wxyz"
        assert plaintext not in str(entry)
        assert ENCRYPTED_PREFIX not in str(entry)

        detail = asyncio.run(cloud_chat.get_api_key_data(provider_id))
        assert "api_key" not in detail
    finally:
        secure_storage.delete(f"cloud_{provider_id}_key")
        cloud_chat._delete_custom_provider_id(provider_id)
