"""Atomic, exclusive cross-process GPU admission for train and inference.

The lease path is a SQLite database for new state.  Legacy JSON lease files
are migrated in place before admission starts, so deleting the configured
lease path remains an explicit administrative reset.  A single SQLite
``BEGIN IMMEDIATE`` transaction owns every claim, renewal, and release
decision; the JSON read-check-write race is therefore not part of admission.

The coordinator remains deliberately exclusive.  Device and memory fields
are admission facts for diagnostics and future scheduling work; they never
turn a local CUDA observation into a global free-VRAM decision.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

TRAINING_HOLDER = "training"
INFERENCE_HOLDER = "inference"
_DEFAULT_LEASE_NAME = "gpu0"
_LEASE_SCHEMA_VERSION = 1
_MIGRATION_WAIT_SECONDS = 15.0
_SQLITE_HEADER = b"SQLite format 3\x00"
_T = TypeVar("_T")
_PROCESS_OWNER_TOKEN = uuid.uuid4().hex

_LEASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS gpu_leases (
    lease_name TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    holder TEXT,
    owner TEXT,
    device_id TEXT,
    acquired_at REAL,
    expires_at REAL,
    requested_bytes INTEGER,
    reserved_bytes INTEGER,
    total_bytes INTEGER
);
"""


def gpu_owner_identity(holder: str) -> str:
    """Return a stable, process-scoped owner token for a GPU holder.

    The token deliberately contains no model, workspace, or host path.  The
    PID distinguishes forked workers that inherited this module's state, while
    the random process token avoids relying on PID uniqueness over time.
    """

    return f"{holder}:process:{os.getpid()}:{_PROCESS_OWNER_TOKEN}"


class GpuCoordinationError(RuntimeError):
    """Raised when GPU work is refused or the local lease store is unsafe."""

    def __init__(self, message: str, *, code: str = "gpu_busy"):
        super().__init__(message)
        self.code = code


@dataclass
class GpuLeaseState:
    holder: str | None
    owner: str | None
    acquired_at: float | None
    expires_at: float | None
    schema_version: int = _LEASE_SCHEMA_VERSION
    device_id: str | None = None
    requested_bytes: int | None = None
    reserved_bytes: int | None = None
    total_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "holder": self.holder,
            "owner": self.owner,
            "device_id": self.device_id,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "requested_bytes": self.requested_bytes,
            "reserved_bytes": self.reserved_bytes,
            "total_bytes": self.total_bytes,
        }


def _empty_state() -> GpuLeaseState:
    return GpuLeaseState(None, None, None, None)


def _local_gpu_admission_facts() -> tuple[str | None, int | None]:
    """Return device identity and physical capacity, never process free VRAM."""
    try:
        import torch

        if not torch.cuda.is_available():
            return None, None
        device_index = int(torch.cuda.current_device())
        properties = torch.cuda.get_device_properties(device_index)
        return f"cuda:{device_index}", int(properties.total_memory)
    except Exception:
        logger.debug("local GPU admission facts unavailable", exc_info=True)
        return None, None


def _optional_bytes(value: int | None, field_name: str) -> int | None:
    if value is None:
        return None
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise GpuCoordinationError(
            f"GPU admission field {field_name} is invalid; retry with a numeric value.",
            code="gpu_invalid_admission",
        ) from exc
    if normalized < 0:
        raise GpuCoordinationError(
            f"GPU admission field {field_name} cannot be negative.",
            code="gpu_invalid_admission",
        )
    return normalized


def _state_from_mapping(data: dict[str, Any]) -> GpuLeaseState:
    try:
        schema_version = int(data.get("schema_version", _LEASE_SCHEMA_VERSION))
    except (TypeError, ValueError) as exc:
        raise GpuCoordinationError(
            "GPU lease state has an invalid schema version; repair or remove the lease state before retrying.",
            code="gpu_lease_corrupt",
        ) from exc
    if schema_version > _LEASE_SCHEMA_VERSION or schema_version < 1:
        raise GpuCoordinationError(
            "GPU lease state uses an unsupported schema; upgrade the runtime or repair the lease state before retrying.",
            code="gpu_lease_schema_unsupported",
        )

    def optional_float(value: Any) -> float | None:
        if value is None:
            return None
        return float(value)

    try:
        return GpuLeaseState(
            holder=data.get("holder"),
            owner=data.get("owner"),
            acquired_at=optional_float(data.get("acquired_at")),
            expires_at=optional_float(data.get("expires_at")),
            schema_version=_LEASE_SCHEMA_VERSION,
            device_id=data.get("device_id"),
            requested_bytes=_optional_bytes(data.get("requested_bytes"), "requested_bytes"),
            reserved_bytes=_optional_bytes(data.get("reserved_bytes"), "reserved_bytes"),
            total_bytes=_optional_bytes(data.get("total_bytes"), "total_bytes"),
        )
    except GpuCoordinationError:
        raise
    except (TypeError, ValueError) as exc:
        raise GpuCoordinationError(
            "GPU lease state is invalid; repair or remove the lease state before retrying.",
            code="gpu_lease_corrupt",
        ) from exc


class GpuCoordinator:
    """Exclusive lease for train vs infer on one logical GPU."""

    def __init__(self, path: Path | None = None, *, lease_seconds: float = 3600.0):
        if path is None:
            from core.config import get_settings

            base = get_settings().base_dir / "data"
            base.mkdir(parents=True, exist_ok=True)
            path = base / "gpu_lease.json"
        self.path = Path(path)
        self.lease_seconds = lease_seconds
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migration_lock_path = self.path.with_name(f"{self.path.name}.migration")
        self._ensure_store()

    def _is_sqlite_file(self) -> bool:
        if not self.path.exists() or not self.path.is_file():
            return False
        try:
            with self.path.open("rb") as handle:
                return handle.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
        except OSError:
            return False

    def _connect(self) -> sqlite3.Connection:
        try:
            connection = sqlite3.connect(
                str(self.path),
                timeout=_MIGRATION_WAIT_SECONDS,
                isolation_level=None,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 15000")
            return connection
        except sqlite3.DatabaseError as exc:
            raise GpuCoordinationError(
                "GPU lease storage is unreadable; stop GPU workers and repair or remove the lease state before retrying.",
                code="gpu_lease_store_unavailable",
            ) from exc

    @staticmethod
    def _insert_or_update(connection: sqlite3.Connection, state: GpuLeaseState) -> None:
        connection.execute(
            """
            INSERT INTO gpu_leases (
                lease_name, schema_version, holder, owner, device_id,
                acquired_at, expires_at, requested_bytes, reserved_bytes, total_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(lease_name) DO UPDATE SET
                schema_version = excluded.schema_version,
                holder = excluded.holder,
                owner = excluded.owner,
                device_id = excluded.device_id,
                acquired_at = excluded.acquired_at,
                expires_at = excluded.expires_at,
                requested_bytes = excluded.requested_bytes,
                reserved_bytes = excluded.reserved_bytes,
                total_bytes = excluded.total_bytes
            """,
            (
                _DEFAULT_LEASE_NAME,
                state.schema_version,
                state.holder,
                state.owner,
                state.device_id,
                state.acquired_at,
                state.expires_at,
                state.requested_bytes,
                state.reserved_bytes,
                state.total_bytes,
            ),
        )

    @staticmethod
    def _row_to_state(row: sqlite3.Row | None) -> GpuLeaseState:
        if row is None:
            return _empty_state()
        return GpuLeaseState(
            holder=row["holder"],
            owner=row["owner"],
            acquired_at=row["acquired_at"],
            expires_at=row["expires_at"],
            schema_version=int(row["schema_version"]),
            device_id=row["device_id"],
            requested_bytes=row["requested_bytes"],
            reserved_bytes=row["reserved_bytes"],
            total_bytes=row["total_bytes"],
        )

    def _select_state(self, connection: sqlite3.Connection) -> GpuLeaseState:
        row = connection.execute(
            "SELECT * FROM gpu_leases WHERE lease_name = ?",
            (_DEFAULT_LEASE_NAME,),
        ).fetchone()
        return self._row_to_state(row)

    def _ensure_schema(self) -> None:
        connection = self._connect()
        try:
            connection.executescript(_LEASE_SCHEMA)
            connection.commit()
        except sqlite3.DatabaseError as exc:
            raise GpuCoordinationError(
                "GPU lease storage is unreadable; stop GPU workers and repair or remove the lease state before retrying.",
                code="gpu_lease_store_unavailable",
            ) from exc
        finally:
            connection.close()

    def _read_legacy_state(self) -> GpuLeaseState:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GpuCoordinationError(
                "GPU lease state is unreadable; stop GPU workers and repair or remove the lease state before retrying.",
                code="gpu_lease_corrupt",
            ) from exc
        if not isinstance(data, dict):
            raise GpuCoordinationError(
                "GPU lease state is invalid; repair or remove the lease state before retrying.",
                code="gpu_lease_corrupt",
            )
        return _state_from_mapping(data)

    def _create_migrated_database(self, target: Path, state: GpuLeaseState) -> None:
        connection = sqlite3.connect(str(target), timeout=_MIGRATION_WAIT_SECONDS, isolation_level=None)
        try:
            connection.executescript(_LEASE_SCHEMA)
            self._insert_or_update(connection, state)
            connection.commit()
        except sqlite3.DatabaseError as exc:
            raise GpuCoordinationError(
                "GPU lease migration failed; repair or remove the lease state before retrying.",
                code="gpu_lease_migration_failed",
            ) from exc
        finally:
            connection.close()

    def _ensure_store(self) -> None:
        if not self.path.exists() or self._is_sqlite_file():
            self._ensure_schema()
            return

        deadline = time.monotonic() + _MIGRATION_WAIT_SECONDS
        while True:
            if self._is_sqlite_file():
                self._ensure_schema()
                return
            try:
                self._migration_lock_path.mkdir()
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise GpuCoordinationError(
                        "GPU lease migration is incomplete or another process is still migrating it; stop GPU workers and repair the lease state before retrying.",
                        code="gpu_lease_migration_in_progress",
                    )
                time.sleep(0.01)

        temporary: Path | None = None
        try:
            if self._is_sqlite_file():
                self._ensure_schema()
                return
            legacy_state = self._read_legacy_state()
            temporary = self.path.with_name(
                f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.sqlite.tmp"
            )
            self._create_migrated_database(temporary, legacy_state)
            replace_deadline = time.monotonic() + _MIGRATION_WAIT_SECONDS
            while True:
                try:
                    os.replace(temporary, self.path)
                    break
                except PermissionError as exc:
                    if time.monotonic() >= replace_deadline:
                        raise GpuCoordinationError(
                            "GPU lease migration could not activate its SQLite state; stop GPU workers and retry.",
                            code="gpu_lease_migration_failed",
                        ) from exc
                    time.sleep(0.01)
            temporary = None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logger.debug("failed to remove temporary GPU lease migration file", exc_info=True)
            try:
                self._migration_lock_path.rmdir()
            except OSError:
                logger.debug("failed to remove GPU lease migration lock", exc_info=True)

    def _expired(self, state: GpuLeaseState, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if state.holder is None:
            return True
        if state.expires_at is None:
            return False
        return now >= float(state.expires_at)

    def get_state(self) -> GpuLeaseState:
        connection = self._connect()
        try:
            try:
                state = self._select_state(connection)
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
                connection.executescript(_LEASE_SCHEMA)
                state = self._select_state(connection)
        except sqlite3.DatabaseError as exc:
            raise GpuCoordinationError(
                "GPU lease storage is unreadable; stop GPU workers and repair or remove the lease state before retrying.",
                code="gpu_lease_store_unavailable",
            ) from exc
        finally:
            connection.close()
        if self._expired(state):
            return _empty_state()
        return state

    def _write_transaction(self, operation: Callable[[sqlite3.Connection], _T]) -> _T:
        connection = self._connect()
        try:
            connection.executescript(_LEASE_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            result = operation(connection)
            connection.commit()
            return result
        except GpuCoordinationError:
            connection.rollback()
            raise
        except sqlite3.DatabaseError as exc:
            connection.rollback()
            raise GpuCoordinationError(
                "GPU lease storage is unavailable; stop GPU workers and repair or remove the lease state before retrying.",
                code="gpu_lease_store_unavailable",
            ) from exc
        finally:
            connection.close()

    def claim(
        self,
        holder: str,
        *,
        owner: str,
        force: bool = False,
        lease_seconds: float | None = None,
        device_id: str | None = None,
        requested_bytes: int | None = None,
        reserved_bytes: int | None = None,
        total_bytes: int | None = None,
    ) -> GpuLeaseState:
        from security.runtime_policy import gpu_coordination_enabled

        requested_bytes = _optional_bytes(requested_bytes, "requested_bytes")
        reserved_bytes = _optional_bytes(reserved_bytes, "reserved_bytes")
        total_bytes = _optional_bytes(total_bytes, "total_bytes")

        if not gpu_coordination_enabled():
            return GpuLeaseState(
                holder,
                owner,
                time.time(),
                None,
                device_id=device_id,
                requested_bytes=requested_bytes,
                reserved_bytes=reserved_bytes,
                total_bytes=total_bytes,
            )

        if device_id is None or total_bytes is None:
            local_device_id, local_total_bytes = _local_gpu_admission_facts()
            device_id = device_id or local_device_id
            total_bytes = total_bytes if total_bytes is not None else local_total_bytes

        now = time.time()
        ttl = self.lease_seconds if lease_seconds is None else lease_seconds

        def transact(connection: sqlite3.Connection) -> GpuLeaseState:
            current = self._select_state(connection)
            if (
                not self._expired(current, now)
                and current.holder
                and (current.holder != holder or current.owner != owner)
            ):
                active_device = current.device_id or "unknown device"
                raise GpuCoordinationError(
                    f"GPU leased by {current.holder!r} (device={active_device!r}); "
                    f"cannot claim for {holder!r}. Stop the active workload or wait for its lease to expire.",
                    code="gpu_lease_conflict",
                )

            if (
                not self._expired(current, now)
                and current.holder == holder
                and current.owner == owner
            ):
                renewed = GpuLeaseState(
                    holder=holder,
                    owner=owner,
                    acquired_at=current.acquired_at if current.acquired_at is not None else now,
                    expires_at=now + ttl,
                    schema_version=_LEASE_SCHEMA_VERSION,
                    device_id=device_id or current.device_id,
                    requested_bytes=requested_bytes if requested_bytes is not None else current.requested_bytes,
                    reserved_bytes=reserved_bytes if reserved_bytes is not None else current.reserved_bytes,
                    total_bytes=total_bytes if total_bytes is not None else current.total_bytes,
                )
                self._insert_or_update(connection, renewed)
                return renewed

            new_state = GpuLeaseState(
                holder=holder,
                owner=owner,
                acquired_at=now,
                expires_at=now + ttl,
                schema_version=_LEASE_SCHEMA_VERSION,
                device_id=device_id,
                requested_bytes=requested_bytes,
                reserved_bytes=reserved_bytes,
                total_bytes=total_bytes,
            )
            self._insert_or_update(connection, new_state)
            return new_state

        return self._write_transaction(transact)

    def renew(
        self,
        holder: str,
        *,
        owner: str | None = None,
        lease_seconds: float | None = None,
        now: float | None = None,
        device_id: str | None = None,
        requested_bytes: int | None = None,
        reserved_bytes: int | None = None,
        total_bytes: int | None = None,
    ) -> GpuLeaseState:
        """Extend an active lease. Dead processes stop renewing and TTL expires."""
        from security.runtime_policy import gpu_coordination_enabled

        requested_bytes = _optional_bytes(requested_bytes, "requested_bytes")
        reserved_bytes = _optional_bytes(reserved_bytes, "reserved_bytes")
        total_bytes = _optional_bytes(total_bytes, "total_bytes")
        if not gpu_coordination_enabled():
            return GpuLeaseState(holder, owner, time.time(), None)

        moment = time.time() if now is None else now
        ttl = self.lease_seconds if lease_seconds is None else lease_seconds

        def transact(connection: sqlite3.Connection) -> GpuLeaseState:
            state = self._select_state(connection)
            if self._expired(state, moment) or state.holder != holder:
                raise GpuCoordinationError(
                    f"Cannot renew GPU lease for {holder!r}: not held or expired",
                    code="gpu_lease_not_held",
                )
            if owner is not None and state.owner and state.owner != owner:
                raise GpuCoordinationError(
                    f"Cannot renew GPU lease for {holder!r}: owner mismatch",
                    code="gpu_lease_owner_mismatch",
                )
            renewed = GpuLeaseState(
                holder=state.holder,
                owner=state.owner if owner is None else owner,
                acquired_at=state.acquired_at if state.acquired_at is not None else moment,
                expires_at=moment + ttl,
                schema_version=_LEASE_SCHEMA_VERSION,
                device_id=device_id or state.device_id,
                requested_bytes=requested_bytes if requested_bytes is not None else state.requested_bytes,
                reserved_bytes=reserved_bytes if reserved_bytes is not None else state.reserved_bytes,
                total_bytes=total_bytes if total_bytes is not None else state.total_bytes,
            )
            self._insert_or_update(connection, renewed)
            return renewed

        return self._write_transaction(transact)

    def release(self, holder: str, *, owner: str | None = None) -> None:
        from security.runtime_policy import gpu_coordination_enabled

        if not gpu_coordination_enabled():
            return

        def transact(connection: sqlite3.Connection) -> None:
            state = self._select_state(connection)
            if state.holder != holder:
                return
            if owner is not None and state.owner and state.owner != owner:
                return
            self._insert_or_update(connection, _empty_state())

        self._write_transaction(transact)

    def assert_inference_allowed(self) -> None:
        from security.runtime_policy import gpu_coordination_enabled

        if not gpu_coordination_enabled():
            return
        state = self.get_state()
        if state.holder == TRAINING_HOLDER:
            device = state.device_id or "unknown device"
            raise GpuCoordinationError(
                "Inference model load refused: training holds the GPU lease "
                f"(device={device!r}). Stop training or wait for the lease to expire.",
                code="gpu_training_active",
            )

    def assert_training_allowed(self) -> None:
        from security.runtime_policy import gpu_coordination_enabled

        if not gpu_coordination_enabled():
            return
        state = self.get_state()
        if state.holder == INFERENCE_HOLDER:
            device = state.device_id or "unknown device"
            raise GpuCoordinationError(
                "Training refused: inference holds the GPU lease "
                f"(device={device!r}). Unload inference models or wait for the lease to expire.",
                code="gpu_inference_active",
            )


_coordinator: GpuCoordinator | None = None


def get_gpu_coordinator() -> GpuCoordinator:
    global _coordinator
    if _coordinator is None:
        _coordinator = GpuCoordinator()
    return _coordinator


def reset_gpu_coordinator(path: Path | None = None) -> GpuCoordinator:
    global _coordinator
    _coordinator = GpuCoordinator(path=path)
    return _coordinator


def claim_training_gpu(owner: str, **kwargs: Any) -> GpuLeaseState:
    return get_gpu_coordinator().claim(TRAINING_HOLDER, owner=owner, **kwargs)


def renew_training_gpu(
    owner: str | None = None,
    *,
    lease_seconds: float | None = None,
) -> GpuLeaseState:
    return get_gpu_coordinator().renew(
        TRAINING_HOLDER,
        owner=owner,
        lease_seconds=lease_seconds,
    )


def release_training_gpu(owner: str | None = None) -> None:
    get_gpu_coordinator().release(TRAINING_HOLDER, owner=owner)


def claim_inference_gpu(owner: str, **kwargs: Any) -> GpuLeaseState:
    return get_gpu_coordinator().claim(INFERENCE_HOLDER, owner=owner, **kwargs)


def release_inference_gpu(owner: str | None = None) -> None:
    get_gpu_coordinator().release(INFERENCE_HOLDER, owner=owner)


def assert_inference_gpu_available() -> None:
    get_gpu_coordinator().assert_inference_allowed()


def assert_training_gpu_available() -> None:
    get_gpu_coordinator().assert_training_allowed()
