"""Read-only, low-trust Pi memory selection and private admitted snapshots.

Never initialize the general memory service: its compatibility reads create
default files. Reuse its store and lexical scorer without that side effect.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from memory.memory_service import (
    MemoryFileStore,
    MemorySearchService,
    get_memory_read_store,
)

SCHEMA = "platform.memory-context.v1"
MAX_ENTRIES = 4
MAX_ENTRY_BYTES = 1024
MAX_TOTAL_BYTES = 4096
MAX_SOURCE_BYTES = 65536
_OWNER = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}\Z")
_SENSITIVE = re.compile(
    r"(?i)(?:api[_ -]?key|password|secret|authorization|access[_-]?token|"
    r"runtime[_-]?token)[`\"']?\s*[=:]|\bbearer\s+\S+|\bsk-[\w-]{12,}|"
    r"-----BEGIN [^-]*PRIVATE KEY-----|[A-Za-z]:[\\/]|(?:^|\s)/(?:home|Users|etc|tmp|var)/"
)


class MemoryContextError(ValueError):
    """A bounded public-safe error; never include source content or paths."""


def _canonical(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def memory_digest(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        _canonical({k: v for k, v in value.items() if k != "digest"}).encode()
    ).hexdigest()


def memory_scope(session: Mapping[str, Any]) -> tuple[str, str, str]:
    metadata = session.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        raise MemoryContextError("memory_scope_invalid")
    owner = metadata.get("user_id")
    workspace = metadata.get("workspace") or {}
    workspace_id = workspace.get("id") if isinstance(workspace, Mapping) else None
    return (
        str(session.get("id") or ""),
        owner if isinstance(owner, str) else "",
        workspace_id if isinstance(workspace_id, str) else "",
    )


def memory_summary(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA,
        "digest": snapshot["digest"],
        "entryCount": len(snapshot["entries"]),
        "totalBytes": snapshot["totalBytes"],
        "status": snapshot["status"],
    }


def validate_memory_snapshot(value: Any) -> dict[str, Any]:
    keys = {
        "schemaVersion",
        "trust",
        "sessionId",
        "turnId",
        "ownerId",
        "workspaceId",
        "entries",
        "totalBytes",
        "status",
        "digest",
    }
    if not isinstance(value, dict) or set(value) != keys:
        raise MemoryContextError("memory_snapshot_invalid")
    if value["schemaVersion"] != SCHEMA or value["trust"] != "untrusted":
        raise MemoryContextError("memory_snapshot_invalid")
    if any(
        not isinstance(value[k], str) or len(value[k]) > 256
        for k in ("sessionId", "turnId", "ownerId", "workspaceId")
    ):
        raise MemoryContextError("memory_snapshot_invalid")
    if value["status"] not in {"ready", "empty", "unavailable", "unscoped"}:
        raise MemoryContextError("memory_snapshot_invalid")
    entries = value["entries"]
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise MemoryContextError("memory_snapshot_invalid")
    total = 0
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"text"}
            or not isinstance(entry["text"], str)
        ):
            raise MemoryContextError("memory_snapshot_invalid")
        size = len(entry["text"].encode("utf-8"))
        if not 0 < size <= MAX_ENTRY_BYTES or _SENSITIVE.search(entry["text"]):
            raise MemoryContextError("memory_snapshot_invalid")
        total += size
    if (
        not isinstance(value["totalBytes"], int)
        or isinstance(value["totalBytes"], bool)
        or total != value["totalBytes"]
        or total > MAX_TOTAL_BYTES
    ):
        raise MemoryContextError("memory_snapshot_invalid")
    if bool(entries) != (value["status"] == "ready") or value[
        "digest"
    ] != memory_digest(value):
        raise MemoryContextError("memory_snapshot_invalid")
    return value


def _safe_read(path: Path, limit: int) -> str:
    # Reject links in every ancestor as well as the file itself. Do not resolve
    # first: that would hide the junction/symlink from the containment check.
    for part in (path, *path.parents):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise MemoryContextError("memory_source_unsafe")
    if not path.is_file() or path.stat().st_size > limit:
        raise MemoryContextError("memory_source_unsafe")
    info = path.lstat()
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino) != (
            info.st_dev,
            info.st_ino,
        ) or not stat.S_ISREG(opened.st_mode):
            raise MemoryContextError("memory_source_unsafe")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise MemoryContextError("memory_source_unsafe")
    return raw.decode("utf-8", errors="strict")


def select_memory_snapshot(
    session: Mapping[str, Any],
    query: str,
    *,
    turn_id: str,
    store: MemoryFileStore | None = None,
    context_window: int = 32768,
    max_output_tokens: int = 4096,
) -> dict[str, Any]:
    session_id, owner, workspace = memory_scope(session)
    result: dict[str, Any] = {
        "schemaVersion": SCHEMA,
        "trust": "untrusted",
        "sessionId": session_id,
        "turnId": turn_id,
        "ownerId": owner,
        "workspaceId": workspace,
        "entries": [],
        "totalBytes": 0,
        "status": "empty",
    }
    # Reject lossy namespace aliases, Windows reserved names and case aliases.
    canonical_owner = bool(_OWNER.fullmatch(owner)) and not owner.endswith((".", " "))
    canonical_owner = canonical_owner and owner.split(".")[0] not in {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(10)),
        *(f"lpt{i}" for i in range(10)),
    }
    if not canonical_owner or not workspace or not session_id:
        result["status"] = "unscoped"
    elif query.strip():
        try:
            selected_store = store if store is not None else get_memory_read_store()
            directory = selected_store.resolver.files_dir_for("user", owner).absolute()
            scorer = MemorySearchService(selected_store)
            candidates = []
            # A fixed existing memory family bounds disk work independently of
            # caller input and prevents hidden/credential files being explored.
            for name in (
                "preferences.md",
                "user.md",
                "facts.md",
                "project.md",
                "projects.md",
            ):
                path = directory / name
                try:
                    content = _safe_read(path, MAX_SOURCE_BYTES)
                    if _SENSITIVE.search(content):
                        continue
                    meta_path = path.with_name(name + ".meta.json")
                    try:
                        meta = json.loads(_safe_read(meta_path, 8192))
                    except FileNotFoundError:
                        meta = {}
                    if not isinstance(meta, dict) or not isinstance(
                        meta.get("metadata", {}), dict
                    ):
                        continue
                    source_workspace = meta.get("metadata", {}).get("workspace_id")
                    if source_workspace is not None and source_workspace != workspace:
                        continue
                    if (
                        name not in {"preferences.md", "user.md"}
                        and source_workspace != workspace
                    ):
                        continue
                    score, snippet = scorer._score_file(query[:2048], content)
                    snippet = (
                        snippet.encode("utf-8")[:MAX_ENTRY_BYTES]
                        .decode("utf-8", errors="ignore")
                        .strip()
                    )
                    if score > 0 and snippet:
                        candidates.append((-score, name, snippet))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    result["status"] = "unavailable"
            budget = min(
                MAX_TOTAL_BYTES, max(0, (context_window - max_output_tokens) // 8)
            )
            for _, _, snippet in sorted(candidates):
                size = len(snippet.encode("utf-8"))
                if (
                    len(result["entries"]) < MAX_ENTRIES
                    and result["totalBytes"] + size <= budget
                ):
                    result["entries"].append({"text": snippet})
                    result["totalBytes"] += size
            if result["entries"]:
                result["status"] = "ready"
        except (OSError, ValueError):
            result["status"] = "unavailable"
    result["digest"] = memory_digest(result)
    return validate_memory_snapshot(result)
