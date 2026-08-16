"""Fail-closed backup, clear, verify, and restore for the Task 17 cutover.

The command is deliberately independent from application startup.  It never
initializes a database, never copies a live ``-wal``/``-shm`` pair, and never
serializes row payloads into its manifest.  A caller must provide the exact
database path and an exact confirmation path for destructive operations.

The public helpers are also used by the Task 16E disposable-database tests:
``dry_run`` is read-only, ``backup_database`` uses SQLite's backup API,
``apply_clear`` performs a scoped transactional clear, and
``restore_database`` restores only the recorded Agent/checkpoint tables.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_NAME = "manifest.json"
OPERATION = "task17-backup-restore-v1"

# These names are derived from the current Agent/session/runtime migrations and
# repositories.  Do not infer a destructive table from a prefix: an unknown
# Agent-like table must remain outside this allow-list until it is explicitly
# reviewed and added.
AGENT_CLEAR_TABLES: tuple[str, ...] = (
    "agent_frontend_diagnostics",
    "agent_parts",
    "agent_events",
    "agent_subtask_events",
    "agent_subtasks",
    "agent_training_links",
    "agent_runtime_approvals",
    "agent_runtime_bindings",
    "agent_runtime_invocations",
    "agent_runtime_journal",
    "agent_runtime_model_requests",
    "agent_runtime_mutations",
    "agent_runtime_operations",
    "agent_runtime_public_outbox",
    "agent_runtime_queue",
    "agent_runtime_snapshots",
    "agent_runtime_workbench_projection",
    "agent_prompt_leases",
    "agent_client_commands",
    "agent_client_tickets",
    "agent_sessions",
    "chat_agent_run_messages",
    "chat_agent_runs",
)
CHECKPOINT_CLEAR_TABLES: tuple[str, ...] = ("checkpoints", "checkpoint_writes")

ACTIVE_STATUSES: dict[str, tuple[str, str]] = {
    "agent_sessions": ("status", "running,verifying,repairing,waiting_approval,waiting_permission"),
    "chat_agent_runs": ("status", "created,running,waiting,waiting_approval"),
    "agent_runtime_operations": ("status", "accepted"),
    "agent_runtime_model_requests": ("status", "requested"),
    "agent_runtime_queue": ("state", "accepted"),
    "agent_runtime_invocations": ("status", "requested,pending_approval,running"),
    "agent_runtime_approvals": ("decision", "pending"),
    "agent_runtime_public_outbox": ("status", "leased"),
    "agent_prompt_leases": ("state", "active"),
    "agent_client_commands": ("state", "begun"),
}

_TOP_LEVEL_KEYS = {"manifest_version", "operation", "created_at", "git_revision", "databases", "post_clear"}
_DATABASE_KEYS = {"role", "source", "backup", "schema", "clear_scope", "preserve_scope"}
_SOURCE_KEYS = {"canonical_path", "identity", "content_digest"}
_IDENTITY_KEYS = {"device", "inode"}
_BACKUP_KEYS = {"relative_path", "canonical_path", "sha256", "size_bytes", "content_digest"}
_SCHEMA_KEYS = {"schema_digest", "migrations"}
_SUMMARY_KEYS = {"row_count", "digest"}


class BackupRestoreError(RuntimeError):
    """Base error for a refused or failed backup/restore operation."""


class QuiescenceError(BackupRestoreError):
    """Raised when authoritative active Agent facts are still present."""


class ManifestError(BackupRestoreError):
    """Raised when a manifest is missing, altered, or structurally unknown."""


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical(path: str | os.PathLike[str]) -> Path:
    raw = str(path or "").strip()
    if not raw or raw in {".", "..", "~", "\\", "/"}:
        raise BackupRestoreError("an explicit non-root path is required")
    return Path(raw).expanduser().resolve(strict=False)


def _reject_broad_path(path: Path) -> None:
    broad = {Path.home().resolve(), REPO_ROOT.resolve(), Path.cwd().resolve()}
    with suppress(AttributeError, OSError):
        broad.add(Path(path.anchor).resolve())
    if path in broad:
        raise BackupRestoreError("broad home/repository/root paths are not valid targets")


def _existing_database(path: str | os.PathLike[str]) -> Path:
    resolved = _canonical(path)
    _reject_broad_path(resolved)
    if not resolved.is_file():
        raise BackupRestoreError(f"database path is not an existing regular file: {resolved}")
    return resolved


def _artifact_directory(path: str | os.PathLike[str], *, create: bool) -> Path:
    resolved = _canonical(path)
    _reject_broad_path(resolved)
    if resolved.exists() and not resolved.is_dir():
        raise BackupRestoreError(f"artifact path is not a directory: {resolved}")
    if create:
        if (resolved / MANIFEST_NAME).exists():
            raise BackupRestoreError("refusing to overwrite an existing manifest")
        resolved.mkdir(parents=True, exist_ok=True)
    elif not resolved.is_dir():
        raise BackupRestoreError(f"artifact directory does not exist: {resolved}")
    return resolved


def _confirm_target(db_path: Path, confirm_path: str | os.PathLike[str] | None) -> None:
    if confirm_path is None:
        raise BackupRestoreError("destructive operation requires --confirm-path")
    confirmed = _canonical(confirm_path)
    if os.path.normcase(str(confirmed)) != os.path.normcase(str(db_path)):
        raise BackupRestoreError("--confirm-path must exactly match --db")


def _readonly(path: Path) -> sqlite3.Connection:
    uri_path = quote(path.as_posix(), safe="/:\\")
    conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _writable(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _quote(identifier: str) -> str:
    if not identifier or not identifier.replace("_", "a").isalnum() or identifier[0].isdigit():
        raise BackupRestoreError(f"unsafe SQLite identifier: {identifier!r}")
    return f'"{identifier}"'


def _table_names(conn: sqlite3.Connection, schema: str = "main") -> set[str]:
    if schema not in {"main", "temp", "checkpoint"}:
        raise BackupRestoreError("unsafe SQLite schema")
    rows = conn.execute(
        f"SELECT name FROM {_quote(schema)}.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _has_table(conn: sqlite3.Connection, table: str, schema: str = "main") -> bool:
    return table in _table_names(conn, schema)


def _require_tables(conn: sqlite3.Connection, tables: Iterable[str], *, schema: str = "main") -> None:
    missing = sorted(set(tables) - _table_names(conn, schema))
    if missing:
        raise BackupRestoreError(f"required schema tables are missing: {', '.join(missing)}")


def _columns(conn: sqlite3.Connection, table: str, schema: str = "main") -> list[str]:
    rows = conn.execute(f"PRAGMA {_quote(schema)}.table_info({_quote(table)})").fetchall()
    if not rows:
        raise BackupRestoreError(f"table has no readable schema: {schema}.{table}")
    return [str(row[1]) for row in rows]


def _safe_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__bytes_sha256__": hashlib.sha256(value).hexdigest(), "__bytes_length__": len(value)}
    if isinstance(value, str | int | float | None | bool):
        return value
    return {"__type__": type(value).__name__, "__repr_sha256__": hashlib.sha256(repr(value).encode()).hexdigest()}


def _table_digest(conn: sqlite3.Connection, table: str, schema: str = "main") -> dict[str, Any]:
    columns = _columns(conn, table, schema)
    rows = conn.execute(f"SELECT * FROM {_quote(schema)}.{_quote(table)}").fetchall()
    encoded = [[_safe_value(value) for value in row] for row in rows]
    encoded.sort(key=lambda row: json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    payload = json.dumps({"columns": columns, "rows": encoded}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {"row_count": len(encoded), "digest": hashlib.sha256(payload.encode("utf-8")).hexdigest()}


def _schema_digest(conn: sqlite3.Connection, schema: str = "main") -> str:
    rows = conn.execute(
        f"""SELECT type, name, tbl_name, COALESCE(sql, '') AS sql
            FROM {_quote(schema)}.sqlite_master
            WHERE type IN ('table', 'index', 'trigger', 'view') AND name NOT LIKE 'sqlite_%'
            ORDER BY type, name"""
    ).fetchall()
    payload = json.dumps([list(row) for row in rows], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _migration_facts(conn: sqlite3.Connection, schema: str = "main") -> list[dict[str, Any]]:
    if not _has_table(conn, "migration_runs", schema):
        return []
    rows = conn.execute(
        f"SELECT version, name, checksum, status FROM {_quote(schema)}.migration_runs ORDER BY version, id"
    ).fetchall()
    return [
        {"version": str(row[0]), "name": str(row[1] or ""), "checksum": str(row[2] or ""), "status": str(row[3])}
        for row in rows
    ]


def _identity(path: Path) -> dict[str, int]:
    stat = path.stat()
    return {"device": int(getattr(stat, "st_dev", 0)), "inode": int(getattr(stat, "st_ino", 0))}


def _snapshot(conn: sqlite3.Connection, clear_tables: Iterable[str], schema: str = "main") -> dict[str, Any]:
    tables = _table_names(conn, schema)
    _require_tables(conn, clear_tables, schema=schema)
    clear = {table: _table_digest(conn, table, schema) for table in sorted(clear_tables)}
    preserve = {
        table: _table_digest(conn, table, schema)
        for table in sorted(tables - set(clear_tables))
    }
    schema_digest = _schema_digest(conn, schema)
    content_payload = json.dumps(
        {"schema_digest": schema_digest, "clear": clear, "preserve": preserve},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return {
        "schema_digest": schema_digest,
        "migrations": _migration_facts(conn, schema),
        "clear_scope": clear,
        "preserve_scope": preserve,
        "content_digest": hashlib.sha256(content_payload.encode("utf-8")).hexdigest(),
    }


def _active_blockers(conn: sqlite3.Connection, *, role: str) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    tables = _table_names(conn)
    for table, (column, values_text) in ACTIVE_STATUSES.items():
        if table not in tables:
            continue
        values = values_text.split(",")
        placeholders = ", ".join("?" for _ in values)
        row = conn.execute(
            f"SELECT COUNT(*) FROM {_quote(table)} WHERE {_quote(column)} IN ({placeholders})",
            values,
        ).fetchone()
        count = int(row[0] if row else 0)
        if count:
            blockers.append(
                {
                    "role": role,
                    "table": table,
                    "predicate": f"{column} IN ({','.join(values)})",
                    "row_count": count,
                }
            )
    # A persisted runtime binding is the only authoritative fact available in
    # the database for a live Worker/runtime connection.  Treat every row as
    # active: guessing that a process has stopped would make cutover unsafe.
    if "agent_runtime_bindings" in tables:
        row = conn.execute("SELECT COUNT(*) FROM agent_runtime_bindings").fetchone()
        count = int(row[0] if row else 0)
        if count:
            blockers.append(
                {
                    "role": role,
                    "table": "agent_runtime_bindings",
                    "predicate": "any persisted runtime binding",
                    "row_count": count,
                }
            )
    return blockers


def _inspect(path: Path, *, role: str, clear_tables: tuple[str, ...]) -> dict[str, Any]:
    try:
        with _readonly(path) as conn:
            snapshot = _snapshot(conn, clear_tables)
            blockers = _active_blockers(conn, role=role)
    except sqlite3.Error as exc:
        raise BackupRestoreError(f"could not inspect {role} database: {exc}") from exc
    return {
        "role": role,
        "path": str(path),
        "identity": _identity(path),
        "snapshot": snapshot,
        "blockers": blockers,
    }


def _database_paths(db_path: str | os.PathLike[str], checkpoint_db_path: str | os.PathLike[str] | None) -> list[tuple[str, Path, tuple[str, ...]]]:
    paths = [("app", _existing_database(db_path), AGENT_CLEAR_TABLES)]
    if checkpoint_db_path is not None:
        paths.append(("checkpoint", _existing_database(checkpoint_db_path), CHECKPOINT_CLEAR_TABLES))
    return paths


def dry_run(
    db_path: str | os.PathLike[str],
    *,
    checkpoint_db_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Return a complete scoped plan without writing a database or artifact."""

    inspected = [_inspect(path, role=role, clear_tables=tables) for role, path, tables in _database_paths(db_path, checkpoint_db_path)]
    blockers = [item for result in inspected for item in result["blockers"]]
    app = next(item for item in inspected if item["role"] == "app")
    checkpoint = next((item for item in inspected if item["role"] == "checkpoint"), None)
    result: dict[str, Any] = {
        "db_path": app["path"],
        "checkpoint_db_path": checkpoint["path"] if checkpoint else None,
        "clear_scope": app["snapshot"]["clear_scope"],
        "preserve_scope": app["snapshot"]["preserve_scope"],
        "blockers": blockers,
        "can_apply": not blockers,
    }
    if checkpoint:
        result["checkpoint_clear_scope"] = checkpoint["snapshot"]["clear_scope"]
        result["checkpoint_preserve_scope"] = checkpoint["snapshot"]["preserve_scope"]
    return result


def _assert_quiescent(paths: list[tuple[str, Path, tuple[str, ...]]]) -> list[dict[str, Any]]:
    inspected = [_inspect(path, role=role, clear_tables=tables) for role, path, tables in paths]
    blockers = [item for result in inspected for item in result["blockers"]]
    if blockers:
        detail = "; ".join(f"{item['role']}.{item['table']}={item['row_count']}" for item in blockers)
        raise QuiescenceError(f"Agent writers/listeners are not quiescent: {detail}")
    return inspected


def _git_revision(git_root: Path | None = None) -> str:
    root = git_root or REPO_ROOT
    try:
        value = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise BackupRestoreError("could not determine the current Git revision") from exc
    revision = value.strip()
    if not revision:
        raise BackupRestoreError("current Git revision is empty")
    return revision


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _readonly(source) as source_conn, sqlite3.connect(str(destination), timeout=30.0) as destination_conn:
            source_conn.backup(destination_conn)
    except sqlite3.Error as exc:
        raise BackupRestoreError(f"SQLite backup failed for {source.name}: {exc}") from exc


def _build_database_manifest(
    inspected: dict[str, Any],
    backup_path: Path,
    backup_inspection: dict[str, Any],
) -> dict[str, Any]:
    snapshot = inspected["snapshot"]
    backup_snapshot = backup_inspection["snapshot"]
    if snapshot["schema_digest"] != backup_snapshot["schema_digest"] or snapshot["content_digest"] != backup_snapshot["content_digest"]:
        raise ManifestError(f"SQLite backup did not match the quiescent {inspected['role']} snapshot")
    return {
        "role": inspected["role"],
        "source": {
            "canonical_path": inspected["path"],
            "identity": inspected["identity"],
            "content_digest": snapshot["content_digest"],
        },
        "backup": {
            "relative_path": backup_path.name,
            "canonical_path": str(backup_path),
            "sha256": _sha256_file(backup_path),
            "size_bytes": backup_path.stat().st_size,
            "content_digest": backup_snapshot["content_digest"],
        },
        "schema": {
            "schema_digest": snapshot["schema_digest"],
            "migrations": snapshot["migrations"],
        },
        "clear_scope": snapshot["clear_scope"],
        "preserve_scope": snapshot["preserve_scope"],
    }


def _write_manifest(artifact_dir: Path, manifest: dict[str, Any]) -> None:
    path = artifact_dir / MANIFEST_NAME
    temporary = artifact_dir / f".{MANIFEST_NAME}.tmp"
    temporary.write_text(json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _load_manifest(artifact_dir: Path) -> dict[str, Any]:
    path = artifact_dir / MANIFEST_NAME
    if not path.is_file():
        raise ManifestError(f"manifest is missing: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError("manifest is not valid UTF-8 JSON") from exc
    if not isinstance(data, dict) or set(data) != _TOP_LEVEL_KEYS:
        raise ManifestError("manifest has unknown or missing top-level fields")
    if data.get("manifest_version") != 1 or data.get("operation") != OPERATION:
        raise ManifestError("manifest version or operation is unsupported")
    if not isinstance(data.get("created_at"), str) or not isinstance(data.get("git_revision"), str) or not data["git_revision"]:
        raise ManifestError("manifest timestamp or Git revision is invalid")
    if not isinstance(data.get("databases"), list) or not data["databases"]:
        raise ManifestError("manifest databases must be a non-empty list")
    for database in data["databases"]:
        _validate_database_manifest(database)
    post_clear = data.get("post_clear")
    if post_clear is not None:
        if not isinstance(post_clear, dict) or any(not isinstance(v, dict) for v in post_clear.values()):
            raise ManifestError("manifest post_clear is malformed")
        for role, value in post_clear.items():
            if role not in {"app", "checkpoint"} or set(value) != {"content_digest", "identity"}:
                raise ManifestError("manifest post_clear has unknown fields")
            if not isinstance(value["content_digest"], str) or len(value["content_digest"]) != 64:
                raise ManifestError("manifest post_clear digest is invalid")
            if not isinstance(value["identity"], dict) or set(value["identity"]) != _IDENTITY_KEYS:
                raise ManifestError("manifest post_clear identity is invalid")
    return data


def _validate_summary(summary: Any) -> None:
    if not isinstance(summary, dict):
        raise ManifestError("manifest table summary is malformed")
    for table, value in summary.items():
        if not isinstance(table, str) or not isinstance(value, dict) or set(value) != _SUMMARY_KEYS:
            raise ManifestError("manifest table summary contains unknown fields")
        if not isinstance(value["row_count"], int) or value["row_count"] < 0 or not isinstance(value["digest"], str) or len(value["digest"]) != 64:
            raise ManifestError("manifest table summary has invalid values")


def _validate_database_manifest(database: Any) -> None:
    if not isinstance(database, dict) or set(database) != _DATABASE_KEYS:
        raise ManifestError("manifest database record has unknown or missing fields")
    if database.get("role") not in {"app", "checkpoint"}:
        raise ManifestError("manifest database role is invalid")
    source = database["source"]
    if not isinstance(source, dict) or set(source) != _SOURCE_KEYS:
        raise ManifestError("manifest source record is invalid")
    identity = source["identity"]
    if not isinstance(identity, dict) or set(identity) != _IDENTITY_KEYS:
        raise ManifestError("manifest source identity is invalid")
    if any(not isinstance(identity[key], int) or identity[key] < 0 for key in _IDENTITY_KEYS):
        raise ManifestError("manifest source identity values are invalid")
    if not isinstance(source["canonical_path"], str) or not source["canonical_path"]:
        raise ManifestError("manifest source path is invalid")
    if not isinstance(source["content_digest"], str) or len(source["content_digest"]) != 64:
        raise ManifestError("manifest source content digest is invalid")
    backup = database["backup"]
    if not isinstance(backup, dict) or set(backup) != _BACKUP_KEYS:
        raise ManifestError("manifest backup record is invalid")
    if not isinstance(backup["relative_path"], str) or Path(backup["relative_path"]).name != backup["relative_path"]:
        raise ManifestError("manifest backup path must be a basename")
    if not isinstance(backup["canonical_path"], str) or not backup["canonical_path"] or not isinstance(backup["sha256"], str) or len(backup["sha256"]) != 64:
        raise ManifestError("manifest backup identity is invalid")
    if not isinstance(backup["size_bytes"], int) or backup["size_bytes"] <= 0 or not isinstance(backup["content_digest"], str) or len(backup["content_digest"]) != 64:
        raise ManifestError("manifest backup size or digest is invalid")
    schema = database["schema"]
    if not isinstance(schema, dict) or set(schema) != _SCHEMA_KEYS or not isinstance(schema["schema_digest"], str) or len(schema["schema_digest"]) != 64:
        raise ManifestError("manifest schema record is invalid")
    if not isinstance(schema["migrations"], list):
        raise ManifestError("manifest migrations are invalid")
    _validate_summary(database["clear_scope"])
    _validate_summary(database["preserve_scope"])


def _manifest_database(manifest: dict[str, Any], role: str) -> dict[str, Any]:
    matches = [database for database in manifest["databases"] if database.get("role") == role]
    if len(matches) != 1:
        raise ManifestError(f"manifest must contain exactly one {role} database")
    return matches[0]


def _verify_sqlite_backup(path: Path, expected: dict[str, Any], clear_tables: tuple[str, ...]) -> dict[str, Any]:
    try:
        with _readonly(path) as conn:
            integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
            quick = [str(row[0]) for row in conn.execute("PRAGMA quick_check").fetchall()]
            foreign_keys = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
            snapshot = _snapshot(conn, clear_tables)
    except sqlite3.Error as exc:
        raise ManifestError(f"read-only SQLite verification failed: {exc}") from exc
    if integrity != ["ok"] or quick != ["ok"] or foreign_keys:
        raise ManifestError("SQLite integrity/foreign-key verification failed")
    if snapshot["schema_digest"] != expected["schema"]["schema_digest"]:
        raise ManifestError("backup schema digest does not match manifest")
    if snapshot["content_digest"] != expected["backup"]["content_digest"]:
        raise ManifestError("backup content digest does not match manifest")
    if snapshot["clear_scope"] != expected["clear_scope"] or snapshot["preserve_scope"] != expected["preserve_scope"]:
        raise ManifestError("backup row scope does not match manifest")
    return snapshot


def verify_artifact(
    artifact_dir: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    checkpoint_db_path: str | os.PathLike[str] | None = None,
    expected_git_revision: str | None = None,
    git_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Verify the manifest and backup files through read-only SQLite handles."""

    artifact = _artifact_directory(artifact_dir, create=False)
    manifest = _load_manifest(artifact)
    current_git = expected_git_revision or _git_revision(_canonical(git_root) if git_root else None)
    if manifest["git_revision"] != current_git:
        raise ManifestError("manifest Git revision does not match the current checkout")
    paths = {role: path for role, path, _ in _database_paths(db_path, checkpoint_db_path)}
    for role in ("app", "checkpoint"):
        try:
            database = _manifest_database(manifest, role)
        except ManifestError:
            if role == "checkpoint" and "checkpoint" not in paths:
                continue
            raise
        if role not in paths:
            raise ManifestError("manifest contains a checkpoint backup but no checkpoint target was supplied")
        source = database["source"]
        current = paths[role]
        if os.path.normcase(str(current)) != os.path.normcase(str(source["canonical_path"])):
            raise ManifestError(f"{role} source path does not match manifest")
        if _identity(current) != source["identity"]:
            raise ManifestError(f"{role} source file identity does not match manifest")
        backup = artifact / database["backup"]["relative_path"]
        if os.path.normcase(str(backup.resolve())) != os.path.normcase(str(database["backup"]["canonical_path"])):
            raise ManifestError(f"{role} backup path was replaced")
        if not backup.is_file() or backup.stat().st_size != database["backup"]["size_bytes"]:
            raise ManifestError(f"{role} backup file is missing or has changed size")
        if _sha256_file(backup) != database["backup"]["sha256"]:
            raise ManifestError(f"{role} backup hash does not match manifest")
        clear_tables = AGENT_CLEAR_TABLES if role == "app" else CHECKPOINT_CLEAR_TABLES
        _verify_sqlite_backup(backup, database, clear_tables)
    return {"verified": True, "manifest": manifest, "artifact_dir": str(artifact)}


def backup_database(
    db_path: str | os.PathLike[str],
    artifact_dir: str | os.PathLike[str],
    *,
    checkpoint_db_path: str | os.PathLike[str] | None = None,
    git_root: str | os.PathLike[str] | None = None,
    expected_git_revision: str | None = None,
) -> dict[str, Any]:
    """Create and verify a timestamped, SQLite-API backup while quiescent."""

    paths = _database_paths(db_path, checkpoint_db_path)
    inspected = _assert_quiescent(paths)
    artifact = _artifact_directory(artifact_dir, create=True)
    if any(item.name != MANIFEST_NAME for item in artifact.iterdir()):
        raise BackupRestoreError("refusing to use a non-empty artifact directory")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    databases: list[dict[str, Any]] = []
    for inspection, (role, source, _tables) in zip(inspected, paths, strict=True):
        destination = artifact / f"{role}-{stamp}.db"
        _sqlite_backup(source, destination)
        backup_inspection = _inspect(destination, role=role, clear_tables=AGENT_CLEAR_TABLES if role == "app" else CHECKPOINT_CLEAR_TABLES)
        databases.append(_build_database_manifest(inspection, destination, backup_inspection))
    manifest = {
        "manifest_version": 1,
        "operation": OPERATION,
        "created_at": _utc_now(),
        "git_revision": expected_git_revision or _git_revision(_canonical(git_root) if git_root else None),
        "databases": databases,
        "post_clear": None,
    }
    _write_manifest(artifact, manifest)
    verified = verify_artifact(
        artifact,
        db_path,
        checkpoint_db_path=checkpoint_db_path,
        expected_git_revision=manifest["git_revision"],
        git_root=git_root,
    )
    return {"verified": bool(verified["verified"]), "artifact_dir": str(artifact), "manifest": manifest}


def _fk_dependencies(conn: sqlite3.Connection, tables: set[str], schema: str = "main") -> dict[str, set[str]]:
    dependencies = {table: set() for table in tables}
    for child in tables:
        for row in conn.execute(f"PRAGMA {_quote(schema)}.foreign_key_list({_quote(child)})").fetchall():
            parent = str(row[2])
            if parent in tables:
                dependencies[child].add(parent)
    return dependencies


def _topological_tables(conn: sqlite3.Connection, tables: tuple[str, ...], schema: str = "main") -> list[str]:
    remaining = _fk_dependencies(conn, set(tables), schema)
    result: list[str] = []
    while remaining:
        ready = sorted(table for table, deps in remaining.items() if not deps)
        if not ready:
            # There should be no cycles in the reviewed Agent schema.  Keep
            # this deterministic fallback so deferred foreign keys can still
            # make an explicit failure visible rather than guessing an order.
            ready = [sorted(remaining)[0]]
        for table in ready:
            remaining.pop(table, None)
        for deps in remaining.values():
            deps.difference_update(ready)
        result.extend(ready)
    return result


def _delete_tables(conn: sqlite3.Connection, tables: tuple[str, ...], *, schema: str = "main") -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in reversed(_topological_tables(conn, tables, schema)):
        cursor = conn.execute(f"DELETE FROM {_quote(schema)}.{_quote(table)}")
        counts[table] = max(int(cursor.rowcount), 0)
    return counts


def _read_table_rows(path: Path, table: str, schema: str = "main") -> tuple[list[str], list[tuple[Any, ...]]]:
    with _readonly(path) as conn:
        columns = _columns(conn, table, schema)
        rows = [tuple(row) for row in conn.execute(f"SELECT * FROM {_quote(schema)}.{_quote(table)}").fetchall()]
    return columns, rows


def _insert_tables(
    conn: sqlite3.Connection,
    source_path: Path,
    tables: tuple[str, ...],
    *,
    schema: str = "main",
    source_schema: str = "main",
    inject_failure_after: int | None = None,
    operation_count: list[int] | None = None,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    sequence = operation_count if operation_count is not None else [0]
    order = _topological_tables(conn, tables, schema)
    for table in order:
        source_columns, rows = _read_table_rows(source_path, table, source_schema)
        target_columns = _columns(conn, table, schema)
        if source_columns != target_columns:
            raise BackupRestoreError(f"schema columns changed for {schema}.{table}")
        if rows:
            columns_sql = ", ".join(_quote(column) for column in target_columns)
            placeholders = ", ".join("?" for _ in target_columns)
            conn.executemany(
                f"INSERT INTO {_quote(schema)}.{_quote(table)} ({columns_sql}) VALUES ({placeholders})",
                rows,
            )
        counts[table] = len(rows)
        sequence[0] += 1
        if inject_failure_after is not None and sequence[0] >= inject_failure_after:
            raise BackupRestoreError("injected restore failure for rollback rehearsal")
    return counts


def _attach_checkpoint(conn: sqlite3.Connection, checkpoint_path: Path | None) -> None:
    if checkpoint_path is not None:
        conn.execute("ATTACH DATABASE ? AS checkpoint", (str(checkpoint_path),))


def _detach_checkpoint(conn: sqlite3.Connection, checkpoint_path: Path | None) -> None:
    if checkpoint_path is not None:
        with suppress(sqlite3.Error):
            conn.execute("DETACH DATABASE checkpoint")


def _post_clear_manifest(manifest: dict[str, Any], db_path: Path, checkpoint_path: Path | None) -> dict[str, Any]:
    post_clear: dict[str, Any] = {}
    for role, path, tables in _database_paths(db_path, checkpoint_path):
        with _readonly(path) as conn:
            post_clear[role] = {
                "content_digest": _snapshot(conn, tables)["content_digest"],
                "identity": _identity(path),
            }
    return post_clear


def _manifest_target_paths(
    manifest: dict[str, Any],
    db_path: str | os.PathLike[str],
    checkpoint_db_path: str | os.PathLike[str] | None,
) -> tuple[Path, Path | None]:
    app_path = _existing_database(db_path)
    has_checkpoint = any(database.get("role") == "checkpoint" for database in manifest["databases"])
    if has_checkpoint and checkpoint_db_path is None:
        raise ManifestError("checkpoint target is required by the manifest")
    checkpoint_path = _existing_database(checkpoint_db_path) if checkpoint_db_path is not None else None
    return app_path, checkpoint_path


def apply_clear(
    db_path: str | os.PathLike[str],
    artifact_dir: str | os.PathLike[str],
    *,
    checkpoint_db_path: str | os.PathLike[str] | None = None,
    confirm_path: str | os.PathLike[str] | None = None,
    git_root: str | os.PathLike[str] | None = None,
    expected_git_revision: str | None = None,
    inject_failure_after: int | None = None,
) -> dict[str, Any]:
    """Backup, verify, and transactionally clear only the allow-listed scope."""

    app_path = _existing_database(db_path)
    _confirm_target(app_path, confirm_path)
    artifact = _artifact_directory(artifact_dir, create=False) if Path(str(artifact_dir)).exists() else _artifact_directory(artifact_dir, create=True)
    if artifact.exists() and any(artifact.iterdir()):
        raise BackupRestoreError("apply requires a fresh artifact directory")
    preflight = dry_run(app_path, checkpoint_db_path=checkpoint_db_path)
    if not preflight["can_apply"]:
        detail = "; ".join(f"{item['role']}.{item['table']}={item['row_count']}" for item in preflight["blockers"])
        raise QuiescenceError(f"dry-run preflight is blocked: {detail}")
    backup_database(
        app_path,
        artifact,
        checkpoint_db_path=checkpoint_db_path,
        git_root=git_root,
        expected_git_revision=expected_git_revision,
    )
    manifest = _load_manifest(artifact)
    verify_artifact(
        artifact,
        app_path,
        checkpoint_db_path=checkpoint_db_path,
        expected_git_revision=manifest["git_revision"],
        git_root=git_root,
    )
    checkpoint_path = _existing_database(checkpoint_db_path) if checkpoint_db_path is not None else None
    conn = _writable(app_path)
    operation_count = [0]
    try:
        _attach_checkpoint(conn, checkpoint_path)
        conn.execute("BEGIN IMMEDIATE")
        blockers = _active_blockers(conn, role="app")
        if blockers:
            raise QuiescenceError("active Agent facts appeared after backup; refusing clear")
        current_app = _snapshot(conn, AGENT_CLEAR_TABLES)
        expected_app = _manifest_database(manifest, "app")["source"]["content_digest"]
        if current_app["content_digest"] != expected_app:
            raise BackupRestoreError("application database changed after backup; refusing clear")
        if checkpoint_path is not None:
            current_checkpoint = _snapshot(conn, CHECKPOINT_CLEAR_TABLES, schema="checkpoint")
            expected_checkpoint = _manifest_database(manifest, "checkpoint")["source"]["content_digest"]
            if current_checkpoint["content_digest"] != expected_checkpoint:
                raise BackupRestoreError("checkpoint database changed after backup; refusing clear")
        _delete_tables(conn, AGENT_CLEAR_TABLES)
        if checkpoint_path is not None:
            _require_tables(conn, CHECKPOINT_CLEAR_TABLES, schema="checkpoint")
            _delete_tables(conn, CHECKPOINT_CLEAR_TABLES, schema="checkpoint")
        if inject_failure_after is not None:
            operation_count[0] += 1
            if operation_count[0] >= inject_failure_after:
                raise BackupRestoreError("injected clear failure for rollback rehearsal")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _detach_checkpoint(conn, checkpoint_path)
        conn.close()
    manifest["post_clear"] = _post_clear_manifest(manifest, app_path, checkpoint_path)
    _write_manifest(artifact, manifest)
    return {"cleared": True, "artifact_dir": str(artifact), "dry_run": preflight, "manifest": manifest}


def restore_database(
    db_path: str | os.PathLike[str],
    artifact_dir: str | os.PathLike[str],
    *,
    checkpoint_db_path: str | os.PathLike[str] | None = None,
    confirm_path: str | os.PathLike[str] | None = None,
    git_root: str | os.PathLike[str] | None = None,
    expected_git_revision: str | None = None,
    inject_failure_after: int | None = None,
) -> dict[str, Any]:
    """Restore only the verified Agent/checkpoint scope from an applied backup."""

    artifact = _artifact_directory(artifact_dir, create=False)
    manifest = _load_manifest(artifact)
    app_path, checkpoint_path = _manifest_target_paths(manifest, db_path, checkpoint_db_path)
    _confirm_target(app_path, confirm_path)
    verify_artifact(
        artifact,
        app_path,
        checkpoint_db_path=checkpoint_path,
        expected_git_revision=expected_git_revision,
        git_root=git_root,
    )
    if not isinstance(manifest["post_clear"], dict):
        raise ManifestError("restore requires a manifest produced by a completed apply clear")
    current_post = _post_clear_manifest(manifest, app_path, checkpoint_path)
    for role, expected in manifest["post_clear"].items():
        if role not in current_post or current_post[role]["content_digest"] != expected["content_digest"]:
            raise BackupRestoreError("target changed after clear; refusing restore")
    paths = _database_paths(app_path, checkpoint_path)
    _assert_quiescent(paths)

    app_backup = artifact / _manifest_database(manifest, "app")["backup"]["relative_path"]
    checkpoint_backup = None
    if checkpoint_path is not None:
        checkpoint_backup = artifact / _manifest_database(manifest, "checkpoint")["backup"]["relative_path"]
    conn = _writable(app_path)
    operation_count = [0]
    try:
        _attach_checkpoint(conn, checkpoint_path)
        conn.execute("BEGIN IMMEDIATE")
        blockers = _active_blockers(conn, role="app")
        if blockers:
            raise QuiescenceError("active Agent facts appeared before restore; refusing restore")
        conn.execute("PRAGMA defer_foreign_keys = ON")
        _delete_tables(conn, AGENT_CLEAR_TABLES)
        if checkpoint_path is not None:
            _delete_tables(conn, CHECKPOINT_CLEAR_TABLES, schema="checkpoint")
        _insert_tables(
            conn,
            app_backup,
            AGENT_CLEAR_TABLES,
            inject_failure_after=inject_failure_after,
            operation_count=operation_count,
        )
        if checkpoint_path is not None and checkpoint_backup is not None:
            _insert_tables(
                conn,
                checkpoint_backup,
                CHECKPOINT_CLEAR_TABLES,
                schema="checkpoint",
                inject_failure_after=inject_failure_after,
                operation_count=operation_count,
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _detach_checkpoint(conn, checkpoint_path)
        conn.close()

    restored = _post_clear_manifest(manifest, app_path, checkpoint_path)
    for role in restored:
        expected_source = _manifest_database(manifest, role)["source"]["content_digest"]
        if restored[role]["content_digest"] != expected_source:
            raise BackupRestoreError("restored Agent scope does not match the verified backup")
    return {"restored": True, "artifact_dir": str(artifact), "manifest": manifest}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Task 16E fail-closed Agent backup/clear/restore rehearsal")
    parser.add_argument("--mode", choices=("dry-run", "backup", "verify", "apply", "restore"), required=True)
    parser.add_argument("--db", required=True, help="Exact SQLite application database path")
    parser.add_argument("--checkpoint-db", help="Exact optional LangGraph checkpoint SQLite path")
    parser.add_argument("--artifact-dir", help="Artifact directory containing manifest and backup files")
    parser.add_argument("--confirm-path", help="Exact repeat of --db required for apply/restore")
    parser.add_argument("--git-root", help="Checkout used to resolve HEAD (defaults to this repository)")
    parser.add_argument("--expected-git-revision")
    parser.add_argument("--inject-failure-after", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        common = {
            "checkpoint_db_path": args.checkpoint_db,
            "git_root": args.git_root,
            "expected_git_revision": args.expected_git_revision,
        }
        if args.mode == "dry-run":
            result = dry_run(args.db, checkpoint_db_path=args.checkpoint_db)
        elif args.mode == "backup":
            if not args.artifact_dir:
                raise BackupRestoreError("--artifact-dir is required for backup")
            result = backup_database(args.db, args.artifact_dir, **common)
        elif args.mode == "verify":
            if not args.artifact_dir:
                raise BackupRestoreError("--artifact-dir is required for verify")
            result = verify_artifact(args.artifact_dir, args.db, **common)
        elif args.mode == "apply":
            if not args.artifact_dir:
                raise BackupRestoreError("--artifact-dir is required for apply")
            result = apply_clear(args.db, args.artifact_dir, confirm_path=args.confirm_path, inject_failure_after=args.inject_failure_after, **common)
        else:
            if not args.artifact_dir:
                raise BackupRestoreError("--artifact-dir is required for restore")
            result = restore_database(args.db, args.artifact_dir, confirm_path=args.confirm_path, inject_failure_after=args.inject_failure_after, **common)
        print(json.dumps(result, sort_keys=True, indent=2, ensure_ascii=False))
        return 0
    except BackupRestoreError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover - exercised by the CLI smoke
    raise SystemExit(main())
