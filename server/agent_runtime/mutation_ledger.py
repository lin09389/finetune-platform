"""Durable write-ahead mutation ledger for the Pi Build runtime.

The ledger is not a diff viewer and never infers permission.  It records a
recoverable pre-image before a mutating tool may dispatch, proves the resulting
post-image, and restores only after explicit approval and a current-hash check.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from core.db_manager import get_db_pool

from .repository import AgentRuntimeRepository

MutationKind = Literal["write", "edit", "delete"]
_SENSITIVE_NAMES = frozenset({".env", ".git", "id_rsa", "id_ed25519"})


class MutationLedgerError(RuntimeError):
    pass


class MutationPathError(MutationLedgerError):
    pass


class MutationTooLarge(MutationLedgerError):
    pass


class MutationBinaryRefused(MutationLedgerError):
    pass


class MutationNotFound(MutationLedgerError):
    pass


class MutationSessionMismatch(MutationLedgerError):
    pass


class MutationRestoreApprovalRequired(MutationLedgerError):
    pass


class MutationConcurrentChange(MutationLedgerError):
    pass


class MutationIntegrityError(MutationLedgerError):
    pass


@dataclass(frozen=True, slots=True)
class MutationRecord:
    ledger_sequence: int
    mutation_id: str
    session_id: str
    operation_id: str
    invocation_id: str
    workspace_id: str
    relative_path: str
    mutation_kind: str
    status: str
    before_existed: bool
    before_sha256: str | None
    backup_ref: str | None
    after_existed: bool | None
    after_sha256: str | None
    reason_code: str | None
    created_at: str
    updated_at: str
    applied_at: str | None
    restored_at: str | None


def _record(row: object) -> MutationRecord:
    if row is None:
        raise MutationNotFound("mutation record was not found")
    data = dict(row)  # type: ignore[arg-type]
    return MutationRecord(
        ledger_sequence=int(data["ledger_sequence"]),
        mutation_id=str(data["mutation_id"]),
        session_id=str(data["session_id"]),
        operation_id=str(data["operation_id"]),
        invocation_id=str(data["invocation_id"]),
        workspace_id=str(data["workspace_id"]),
        relative_path=str(data["relative_path"]),
        mutation_kind=str(data["mutation_kind"]),
        status=str(data["status"]),
        before_existed=bool(data["before_existed"]),
        before_sha256=str(data["before_sha256"]) if data.get("before_sha256") else None,
        backup_ref=str(data["backup_ref"]) if data.get("backup_ref") else None,
        after_existed=bool(data["after_existed"]) if data.get("after_existed") is not None else None,
        after_sha256=str(data["after_sha256"]) if data.get("after_sha256") else None,
        reason_code=str(data["reason_code"]) if data.get("reason_code") else None,
        created_at=str(data["created_at"]),
        updated_at=str(data["updated_at"]),
        applied_at=str(data["applied_at"]) if data.get("applied_at") else None,
        restored_at=str(data["restored_at"]) if data.get("restored_at") else None,
    )


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class MutationLedger:
    def __init__(
        self,
        repository: AgentRuntimeRepository,
        *,
        workspace_root: str | Path,
        workspace_id: str,
        backup_root: str | Path | None = None,
        max_backup_bytes: int = 1_000_000,
    ) -> None:
        self.repository = repository
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.workspace_id = str(workspace_id or "").strip()
        self.backup_root = (
            Path(backup_root).expanduser().resolve()
            if backup_root is not None
            else Path(repository.db_path).expanduser().resolve().parent / "agent_mutation_backups"
        )
        self.max_backup_bytes = int(max_backup_bytes)
        if not self.workspace_id:
            raise ValueError("mutation ledger requires a workspace id")
        if self.max_backup_bytes <= 0:
            raise ValueError("mutation backup limit must be positive")

    def begin_intent(
        self,
        *,
        session_id: str,
        operation_id: str,
        invocation_id: str,
        path: str,
        mutation_kind: MutationKind,
    ) -> MutationRecord:
        session_id = self._identity(session_id, "session")
        operation_id = self._identity(operation_id, "operation")
        invocation_id = self._identity(invocation_id, "invocation")
        if mutation_kind not in {"write", "edit", "delete"}:
            raise ValueError("unsupported mutation kind")
        relative_path, target = self._target(path)
        existed, before_content = self._preimage(target)
        if mutation_kind in {"edit", "delete"} and not existed:
            raise MutationPathError("mutation target does not exist")
        before_sha256 = _sha256(before_content) if existed else None
        identity = f"{session_id}\0{invocation_id}\0{relative_path}".encode()
        suffix = hashlib.sha256(identity).hexdigest()
        mutation_id = f"mut_{suffix}"
        backup_ref = f"bak_{suffix}" if existed else None
        if backup_ref is not None:
            self._write_backup(backup_ref, before_content, before_sha256 or "")
        try:
            with self.repository.unit_of_work() as uow:
                row = uow.record_mutation_intent(
                    mutation_id=mutation_id,
                    session_id=session_id,
                    operation_id=operation_id,
                    invocation_id=invocation_id,
                    workspace_id=self.workspace_id,
                    relative_path=relative_path,
                    mutation_kind=mutation_kind,
                    before_existed=existed,
                    before_sha256=before_sha256,
                    backup_ref=backup_ref,
                )
        except BaseException:
            if backup_ref is not None and not self._backup_is_referenced(backup_ref):
                with suppress(OSError):
                    self._backup_path(backup_ref).unlink(missing_ok=True)
            raise
        return _record(row)

    def assert_precondition(self, mutation_id: str, *, session_id: str) -> MutationRecord:
        record = self._owned(mutation_id, session_id=session_id)
        if record.status != "intent":
            raise MutationLedgerError("mutation intent is not dispatchable")
        existed, digest = self._current_state(record.relative_path)
        if existed != record.before_existed or digest != record.before_sha256:
            return self._manual_review_and_raise(record, existed, digest, "preimage_changed")
        return record

    def complete(self, mutation_id: str, *, session_id: str) -> MutationRecord:
        record = self._owned(mutation_id, session_id=session_id)
        if record.status != "intent":
            raise MutationLedgerError("only a pending mutation intent can complete")
        existed, digest = self._current_state(record.relative_path)
        status = "no_change" if existed == record.before_existed and digest == record.before_sha256 else "applied"
        reason = "mutation_produced_no_change" if status == "no_change" else None
        return self._transition(record, status=status, after_existed=existed, after_sha256=digest, reason_code=reason)

    def recover_pending(self, session_id: str) -> tuple[MutationRecord, ...]:
        recovered: list[MutationRecord] = []
        for record in self.list_mutations(session_id, statuses=frozenset({"intent"})):
            existed, digest = self._current_state(record.relative_path)
            if existed == record.before_existed and digest == record.before_sha256:
                recovered.append(
                    self._transition(
                        record,
                        status="no_change",
                        after_existed=existed,
                        after_sha256=digest,
                        reason_code="intent_not_applied",
                    )
                )
            else:
                recovered.append(
                    self._transition(
                        record,
                        status="manual_review",
                        after_existed=existed,
                        after_sha256=digest,
                        reason_code="unknown_mutation_outcome",
                    )
                )
        return tuple(recovered)

    def restore(self, mutation_id: str, *, session_id: str, approved: bool) -> MutationRecord:
        if not approved:
            raise MutationRestoreApprovalRequired("mutation restoration requires explicit approval")
        record = self._owned(mutation_id, session_id=session_id)
        if record.status == "restored":
            return record
        if record.status not in {"applied", "manual_review"}:
            raise MutationLedgerError("mutation is not restorable")
        current_existed, current_sha256 = self._current_state(record.relative_path)
        if current_existed != record.after_existed or current_sha256 != record.after_sha256:
            self._transition(
                record,
                status="manual_review",
                after_existed=current_existed,
                after_sha256=current_sha256,
                reason_code="concurrent_change_before_restore",
            )
            raise MutationConcurrentChange("workspace changed after the recorded mutation")
        target = self._target_from_relative(record.relative_path)
        if record.before_existed:
            if not record.backup_ref or not record.before_sha256:
                raise MutationIntegrityError("mutation backup identity is missing")
            content = self._read_backup(record.backup_ref, record.before_sha256)
            self._atomic_write(target, content)
        elif target.exists():
            if target.is_dir():
                raise MutationIntegrityError("mutation target is not a file")
            target.unlink()
        restored_existed, restored_sha256 = self._current_state(record.relative_path)
        if restored_existed != record.before_existed or restored_sha256 != record.before_sha256:
            raise MutationIntegrityError("mutation restoration verification failed")
        return self._transition(
            record,
            status="restored",
            after_existed=record.after_existed,
            after_sha256=record.after_sha256,
            reason_code="approved_restore",
        )

    def restore_session(self, session_id: str, *, approved: bool) -> tuple[MutationRecord, ...]:
        records = self.list_mutations(
            session_id,
            # Unknown/concurrent outcomes require an individual review.  A
            # bulk restore must never overwrite a user's external edit merely
            # because the session-level action was approved.
            statuses=frozenset({"applied"}),
            descending=True,
        )
        return tuple(self.restore(item.mutation_id, session_id=session_id, approved=approved) for item in records)

    def cleanup_orphan_backups(self) -> int:
        """Remove opaque backup files that no longer have a ledger owner."""

        if not self.backup_root.is_dir():
            return 0
        with get_db_pool(self.repository.db_path).get_readonly_connection() as conn:
            referenced = {
                str(row[0])
                for row in conn.execute(
                    "SELECT backup_ref FROM agent_runtime_mutations WHERE backup_ref IS NOT NULL"
                ).fetchall()
            }
        removed = 0
        for path in self.backup_root.glob("bak_*.bin"):
            backup_ref = path.stem
            if backup_ref in referenced:
                continue
            with suppress(OSError):
                path.unlink()
                removed += 1
        return removed

    def get(self, mutation_id: str) -> MutationRecord:
        with get_db_pool(self.repository.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runtime_mutations WHERE mutation_id = ?",
                (mutation_id,),
            ).fetchone()
        return _record(row)

    def list_mutations(
        self,
        session_id: str,
        *,
        statuses: frozenset[str] | None = None,
        descending: bool = False,
    ) -> tuple[MutationRecord, ...]:
        session_id = self._identity(session_id, "session")
        order = "DESC" if descending else "ASC"
        query = f"SELECT * FROM agent_runtime_mutations WHERE session_id = ? ORDER BY ledger_sequence {order}"
        with get_db_pool(self.repository.db_path).get_readonly_connection() as conn:
            rows = conn.execute(query, (session_id,)).fetchall()
        records = tuple(_record(row) for row in rows)
        if statuses is None:
            return records
        return tuple(item for item in records if item.status in statuses)

    def _transition(
        self,
        record: MutationRecord,
        *,
        status: str,
        after_existed: bool,
        after_sha256: str | None,
        reason_code: str | None,
    ) -> MutationRecord:
        with self.repository.unit_of_work() as uow:
            row = uow.transition_mutation(
                mutation_id=record.mutation_id,
                session_id=record.session_id,
                status=status,
                after_existed=after_existed,
                after_sha256=after_sha256,
                reason_code=reason_code,
            )
        return _record(row)

    def _manual_review_and_raise(
        self,
        record: MutationRecord,
        existed: bool,
        digest: str | None,
        reason: str,
    ) -> MutationRecord:
        self._transition(
            record,
            status="manual_review",
            after_existed=existed,
            after_sha256=digest,
            reason_code=reason,
        )
        raise MutationConcurrentChange("workspace changed after mutation intent")

    def _owned(self, mutation_id: str, *, session_id: str) -> MutationRecord:
        record = self.get(mutation_id)
        if record.session_id != self._identity(session_id, "session") or record.workspace_id != self.workspace_id:
            raise MutationSessionMismatch("mutation is not owned by this session and workspace")
        return record

    def _target(self, path: str) -> tuple[str, Path]:
        raw = str(path or "").strip().replace("\\", "/")
        if raw.startswith("/workspace/"):
            raw = raw.removeprefix("/workspace/")
        if not raw or raw.startswith("/") or PureWindowsPath(raw).drive:
            raise MutationPathError("mutation path must be workspace-relative")
        parts = PurePosixPath(raw).parts
        if any(part in {"", ".", "..", "/"} for part in parts):
            raise MutationPathError("mutation path contains traversal")
        if any(part.lower() in _SENSITIVE_NAMES for part in parts):
            raise MutationPathError("mutation path is protected")
        relative = "/".join(parts)
        return relative, self._target_from_relative(relative)

    def _target_from_relative(self, relative_path: str) -> Path:
        candidate = (self.workspace_root / Path(relative_path)).resolve()
        try:
            candidate.relative_to(self.workspace_root)
        except ValueError as exc:
            raise MutationPathError("mutation path escapes the workspace") from exc
        return candidate

    def _preimage(self, target: Path) -> tuple[bool, bytes]:
        if not target.exists():
            return False, b""
        if not target.is_file():
            raise MutationPathError("mutation target is not a file")
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise MutationIntegrityError("mutation pre-image cannot be inspected") from exc
        if size > self.max_backup_bytes:
            raise MutationTooLarge("mutation pre-image exceeds the backup byte limit")
        try:
            content = target.read_bytes()
        except OSError as exc:
            raise MutationIntegrityError("mutation pre-image cannot be read") from exc
        if b"\x00" in content:
            raise MutationBinaryRefused("binary mutation pre-images are not supported")
        try:
            content.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise MutationBinaryRefused("non-UTF-8 mutation pre-images are not supported") from exc
        return True, content

    def _current_state(self, relative_path: str) -> tuple[bool, str | None]:
        target = self._target_from_relative(relative_path)
        if not target.exists():
            return False, None
        if not target.is_file():
            raise MutationIntegrityError("mutation target is not a file")
        digest = hashlib.sha256()
        try:
            with target.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
        except OSError as exc:
            raise MutationIntegrityError("mutation target cannot be inspected") from exc
        return True, digest.hexdigest()

    def _write_backup(self, backup_ref: str, content: bytes, digest: str) -> None:
        self.backup_root.mkdir(parents=True, exist_ok=True)
        target = self._backup_path(backup_ref)
        if target.exists():
            if _sha256(target.read_bytes()) != digest:
                raise MutationIntegrityError("mutation backup identity conflict")
            return
        temporary = target.with_suffix(".tmp")
        try:
            temporary.write_bytes(content)
            with suppress(OSError):
                os.chmod(temporary, 0o600)
            os.replace(temporary, target)
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)

    def _read_backup(self, backup_ref: str, expected_digest: str) -> bytes:
        path = self._backup_path(backup_ref)
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise MutationIntegrityError("mutation backup was not found") from exc
        if len(content) > self.max_backup_bytes or _sha256(content) != expected_digest:
            raise MutationIntegrityError("mutation backup integrity check failed")
        return content

    def _backup_path(self, backup_ref: str) -> Path:
        if not backup_ref.startswith("bak_") or len(backup_ref) != 68:
            raise MutationIntegrityError("mutation backup identity is invalid")
        return self.backup_root / f"{backup_ref}.bin"

    def _backup_is_referenced(self, backup_ref: str) -> bool:
        with get_db_pool(self.repository.db_path).get_readonly_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM agent_runtime_mutations WHERE backup_ref = ? LIMIT 1",
                (backup_ref,),
            ).fetchone()
        return row is not None

    @staticmethod
    def _atomic_write(target: Path, content: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.mutation-restore.tmp")
        try:
            temporary.write_bytes(content)
            os.replace(temporary, target)
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _identity(value: str, label: str) -> str:
        text = str(value or "").strip()
        if not text or len(text) > 300:
            raise ValueError(f"mutation {label} identity is invalid")
        return text


__all__ = [
    "MutationBinaryRefused",
    "MutationConcurrentChange",
    "MutationIntegrityError",
    "MutationLedger",
    "MutationLedgerError",
    "MutationNotFound",
    "MutationPathError",
    "MutationRecord",
    "MutationRestoreApprovalRequired",
    "MutationSessionMismatch",
    "MutationTooLarge",
]
