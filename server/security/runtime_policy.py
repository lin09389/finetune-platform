"""Central Phase-0 security / local-dev policy helpers.

All production vs local trade-offs should consult this module so middleware,
JWT init, agent session auth, inference internal keys, and GPU coordination
share one definition of "production-hard-closed + explicit local opt-in".
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_INFERENCE_INTERNAL_API_KEY = "finetune-local-inference-dev-key"
MIN_PRODUCTION_SECRET_BYTES = 32
# 公开示例占位密钥：长度可达标但必须拒绝上生产
BLOCKED_EXAMPLE_JWT_SECRETS = frozenset(
    {
        "dev-only-local-secret-change-me-now",
        "change-me-now",
        "your-super-secret-key-change-me",
        "changeme",
    }
)

# Agent middleware + synthetic desktop user only when explicitly opted in.
ALLOW_LOCAL_AGENT_AUTH_ENV = "ALLOW_LOCAL_AGENT_AUTH"
GPU_COORDINATION_ENV = "GPU_COORDINATION"


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _settings_obj(settings: Any | None = None) -> Any:
    if settings is not None:
        return settings
    from core.config import get_settings

    return get_settings()


def is_production_environment(settings: Any | None = None) -> bool:
    """True for production and staging (prod-equivalent hardening)."""
    env = str(getattr(_settings_obj(settings), "environment", "development") or "development")
    return env.lower() in {"production", "staging"}


def is_development_environment(settings: Any | None = None) -> bool:
    env = str(getattr(_settings_obj(settings), "environment", "development") or "development")
    return env.lower() == "development"


def allow_local_agent_auth(settings: Any | None = None) -> bool:
    """Whether anonymous/synthetic local agent auth is permitted.

    Production/staging: always False (flag cannot reopen).
    Non-production: requires explicit ALLOW_LOCAL_AGENT_AUTH=true
    (settings field or env).
    """
    cfg = _settings_obj(settings)
    if is_production_environment(cfg):
        return False
    if bool(getattr(cfg, "allow_local_agent_auth", False)):
        return True
    return _env_flag(ALLOW_LOCAL_AGENT_AUTH_ENV, default=False)


def require_configured_jwt_secret(
    secret: str | None,
    *,
    settings: Any | None = None,
    source: str = "JWTAuth",
) -> str:
    """Resolve JWT secret with fail-closed policy.

    Never auto-generates a random secret. Missing secret raises RuntimeError so
    multi-worker deployments cannot silently mint incompatible keys.
    """
    cfg = _settings_obj(settings)
    value = (secret or os.environ.get("JWT_SECRET_KEY") or "").strip()
    if not value:
        env = getattr(cfg, "environment", "development")
        enable_auth = bool(getattr(cfg, "enable_auth", True))
        raise RuntimeError(
            f"{source}: JWT secret is required (set JWT_SECRET_KEY). "
            f"environment={env!r} enable_auth={enable_auth}. "
            "Copy server/.env.example and set a stable local secret for development/tests."
        )
    if is_production_environment(cfg):
        lowered = value.lower()
        if (
            lowered in BLOCKED_EXAMPLE_JWT_SECRETS
            or "change-me" in lowered
            or "dev-only-local-secret" in lowered
        ):
            raise RuntimeError(
                f"{source}: JWT secret uses a public example/placeholder value; "
                "generate a strong random secret for production/staging"
            )
        if len(value.encode("utf-8")) < MIN_PRODUCTION_SECRET_BYTES:
            raise RuntimeError(
                f"{source}: JWT secret must be at least "
                f"{MIN_PRODUCTION_SECRET_BYTES} bytes in production/staging"
            )
    return value


def assert_credential_plaintext_fallback_allowed(
    settings: Any | None = None,
    *,
    source: str = "CredentialManager",
) -> None:
    """Reject plaintext credential persistence in production/staging.

    Development keeps the plaintext fallback (with event-tagged logging) when
    credential encryption fails to initialize; production/staging fail closed,
    matching JWT_SECRET_KEY / INFERENCE_INTERNAL_API_KEY semantics.
    """
    if not is_production_environment(settings):
        return
    raise RuntimeError(
        f"{source}: credential encryption is unavailable; refusing plaintext "
        "credential persistence in production/staging "
        "(fix EncryptionManager initialization / key storage)"
    )


def assert_inference_internal_key_safe(settings: Any | None = None) -> None:
    """Reject the hard-coded dev inference key outside development."""
    cfg = _settings_obj(settings)
    key = str(getattr(cfg, "inference_internal_api_key", "") or "").strip()
    if is_production_environment(cfg):
        if key == DEFAULT_INFERENCE_INTERNAL_API_KEY:
            raise RuntimeError(
                "Production/staging requires a non-default "
                "INFERENCE_INTERNAL_API_KEY"
            )
        if len(key.encode("utf-8")) < MIN_PRODUCTION_SECRET_BYTES:
            raise RuntimeError(
                "INFERENCE_INTERNAL_API_KEY must be at least "
                f"{MIN_PRODUCTION_SECRET_BYTES} bytes in production/staging"
            )
    if (
        not is_production_environment(cfg)
        and key == DEFAULT_INFERENCE_INTERNAL_API_KEY
    ):
        logger.warning(
            "Using default development inference internal API key; "
            "set INFERENCE_INTERNAL_API_KEY before production deployment."
        )


def gpu_coordination_enabled(settings: Any | None = None) -> bool:
    """GPU train/infer lease coordination.

    Default on. Disable only via GPU_COORDINATION=off outside production/staging
    so tests and single-workload local runs can opt out.
    """
    cfg = _settings_obj(settings)
    if is_production_environment(cfg):
        # Production always coordinates when the helper is consulted.
        return True
    raw = os.environ.get(GPU_COORDINATION_ENV)
    if raw is not None:
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(getattr(cfg, "gpu_coordination", True))
