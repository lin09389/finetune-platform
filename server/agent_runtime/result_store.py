"""Session-scoped, opaque storage for oversized Agent runtime results.

The store deliberately exposes no filesystem path.  Payloads are sanitized
before persistence, bounded on write and read, and authorized against both the
session and workspace that created the reference.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .contracts import ResultArtifactKind, ResultRef
from .repository import sanitize_public_payload

_REF_ID_RE = re.compile(r"^res_[A-Za-z0-9_-]{32,64}$")
_METADATA_SUFFIX = ".json"
_CONTENT_SUFFIX = ".txt"


class ManagedResultError(RuntimeError):
    """Base class for safe, path-free managed-result errors."""


class ManagedResultNotFound(ManagedResultError):
    pass


class ManagedResultOwnershipError(ManagedResultError):
    pass


class ManagedResultExpired(ManagedResultError):
    pass


class ManagedResultTooLarge(ManagedResultError):
    pass


class ManagedResultRangeError(ManagedResultError):
    pass


class ManagedResultIntegrityError(ManagedResultError):
    pass


@dataclass(frozen=True, slots=True)
class ManagedResultSlice:
    content: str
    offset: int
    next_offset: int
    total_bytes: int
    eof: bool


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("managed result timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_utc(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise ManagedResultIntegrityError("managed result metadata is invalid")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as exc:
        raise ManagedResultIntegrityError("managed result metadata is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ManagedResultIntegrityError("managed result metadata is invalid")
    return parsed.astimezone(UTC)


def _sanitize_text(text: str) -> str:
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        safe = sanitize_public_payload(text)
        return safe if isinstance(safe, str) else str(safe)
    safe = sanitize_public_payload(decoded)
    return json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class ManagedResultStore:
    """Filesystem-backed text artifact store with opaque authorization keys."""

    def __init__(
        self,
        root: str | Path,
        *,
        max_artifact_bytes: int,
        max_read_bytes: int,
        default_ttl: timedelta,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if max_artifact_bytes <= 0 or max_read_bytes <= 0:
            raise ValueError("managed result limits must be positive")
        if default_ttl <= timedelta(0):
            raise ValueError("managed result TTL must be positive")
        self.root = Path(root).expanduser().resolve()
        self.max_artifact_bytes = int(max_artifact_bytes)
        self.max_read_bytes = int(max_read_bytes)
        self.default_ttl = default_ttl
        self.clock = clock

    def _now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("managed result clock must return a timezone-aware timestamp")
        return value.astimezone(UTC)

    def put_text(
        self,
        *,
        session_id: str,
        workspace_id: str,
        text: str,
        artifact_kind: ResultArtifactKind = ResultArtifactKind.TOOL_OUTPUT,
        content_type: str = "text/plain; charset=utf-8",
        ttl: timedelta | None = None,
    ) -> ResultRef:
        session_id = self._owner_id(session_id, "session")
        workspace_id = self._owner_id(workspace_id, "workspace")
        if not isinstance(text, str):
            raise TypeError("managed results only accept text")
        lifetime = self.default_ttl if ttl is None else ttl
        if lifetime <= timedelta(0):
            raise ValueError("managed result TTL must be positive")
        safe_text = _sanitize_text(text)
        content = safe_text.encode("utf-8")
        if len(content) > self.max_artifact_bytes:
            raise ManagedResultTooLarge("managed result exceeds the artifact byte limit")

        now = self._now()
        ref_id = f"res_{secrets.token_urlsafe(24)}"
        digest = hashlib.sha256(content).hexdigest()
        result_ref = ResultRef(
            ref_id=ref_id,
            artifact_kind=artifact_kind,
            byte_length=len(content),
            content_type=str(content_type),
            digest_sha256=digest,
        )
        metadata = {
            "schema_version": 1,
            "ref_id": ref_id,
            "session_id": session_id,
            "workspace_id": workspace_id,
            "artifact_kind": artifact_kind.value,
            "content_type": str(content_type),
            "byte_length": len(content),
            "digest_sha256": digest,
            "created_at": _iso(now),
            "expires_at": _iso(now + lifetime),
        }
        self.root.mkdir(parents=True, exist_ok=True)
        content_path, metadata_path = self._paths(ref_id)
        content_tmp = content_path.with_suffix(content_path.suffix + ".tmp")
        metadata_tmp = metadata_path.with_suffix(metadata_path.suffix + ".tmp")
        try:
            content_tmp.write_bytes(content)
            metadata_tmp.write_text(
                json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(content_tmp, content_path)
            os.replace(metadata_tmp, metadata_path)
        except BaseException:
            for candidate in (content_tmp, metadata_tmp, content_path, metadata_path):
                with suppress(OSError):
                    candidate.unlink(missing_ok=True)
            raise
        return result_ref

    def read_text(
        self,
        ref_id: str,
        *,
        session_id: str,
        workspace_id: str,
        offset: int,
        limit: int,
    ) -> ManagedResultSlice:
        metadata = self._load_metadata(ref_id)
        if (
            metadata.get("session_id") != self._owner_id(session_id, "session")
            or metadata.get("workspace_id") != self._owner_id(workspace_id, "workspace")
        ):
            raise ManagedResultOwnershipError("managed result is not authorized for this session")
        if self._now() >= _parse_utc(metadata.get("expires_at")):
            raise ManagedResultExpired("managed result has expired")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ManagedResultRangeError("managed result offset is invalid")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0 or limit > self.max_read_bytes:
            raise ManagedResultRangeError("managed result range exceeds the read byte limit")

        content_path, _ = self._paths(ref_id)
        try:
            content = content_path.read_bytes()
        except OSError as exc:
            raise ManagedResultNotFound("managed result was not found") from exc
        expected_length = metadata.get("byte_length")
        expected_digest = metadata.get("digest_sha256")
        if (
            isinstance(expected_length, bool)
            or not isinstance(expected_length, int)
            or expected_length != len(content)
            or not isinstance(expected_digest, str)
            or hashlib.sha256(content).hexdigest() != expected_digest
        ):
            raise ManagedResultIntegrityError("managed result integrity check failed")
        if offset > len(content):
            raise ManagedResultRangeError("managed result offset exceeds the artifact length")
        if offset < len(content) and content[offset] & 0xC0 == 0x80:
            raise ManagedResultRangeError("managed result offset must be a UTF-8 boundary")
        next_offset = min(len(content), offset + limit)
        while next_offset > offset and next_offset < len(content) and content[next_offset] & 0xC0 == 0x80:
            next_offset -= 1
        if next_offset == offset and offset < len(content):
            raise ManagedResultRangeError("managed result range is too small for the next UTF-8 character")
        try:
            chunk = content[offset:next_offset].decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ManagedResultIntegrityError("managed result text is not valid UTF-8") from exc
        return ManagedResultSlice(
            content=chunk,
            offset=offset,
            next_offset=next_offset,
            total_bytes=len(content),
            eof=next_offset >= len(content),
        )

    def cleanup_expired(self) -> int:
        if not self.root.is_dir():
            return 0
        removed = 0
        now = self._now()
        for metadata_path in self.root.glob(f"res_*{_METADATA_SUFFIX}"):
            ref_id = metadata_path.stem
            try:
                metadata = self._load_metadata(ref_id)
                expired = now >= _parse_utc(metadata.get("expires_at"))
            except ManagedResultError:
                expired = False
            if not expired:
                continue
            content_path, checked_metadata_path = self._paths(ref_id)
            content_path.unlink(missing_ok=True)
            checked_metadata_path.unlink(missing_ok=True)
            removed += 1
        return removed

    def _load_metadata(self, ref_id: str) -> dict[str, Any]:
        _, metadata_path = self._paths(ref_id)
        try:
            raw = json.loads(metadata_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ManagedResultNotFound("managed result was not found") from exc
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise ManagedResultIntegrityError("managed result metadata is invalid") from exc
        if not isinstance(raw, Mapping) or raw.get("schema_version") != 1 or raw.get("ref_id") != ref_id:
            raise ManagedResultIntegrityError("managed result metadata is invalid")
        return dict(raw)

    def _paths(self, ref_id: str) -> tuple[Path, Path]:
        if not isinstance(ref_id, str) or _REF_ID_RE.fullmatch(ref_id) is None:
            raise ManagedResultNotFound("managed result was not found")
        return self.root / f"{ref_id}{_CONTENT_SUFFIX}", self.root / f"{ref_id}{_METADATA_SUFFIX}"

    @staticmethod
    def _owner_id(value: str, label: str) -> str:
        text = str(value or "").strip()
        if not text or len(text) > 300:
            raise ValueError(f"managed result {label} id is invalid")
        return text


__all__ = [
    "ManagedResultError",
    "ManagedResultExpired",
    "ManagedResultIntegrityError",
    "ManagedResultNotFound",
    "ManagedResultOwnershipError",
    "ManagedResultRangeError",
    "ManagedResultSlice",
    "ManagedResultStore",
    "ManagedResultTooLarge",
]
