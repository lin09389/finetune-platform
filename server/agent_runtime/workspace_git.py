"""Bounded, Workspace-scoped Git authority for the Coding Workbench."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Final

_MAX_OUTPUT_BYTES: Final = 524_288
_MAX_FILES: Final = 500
_MAX_COMMITS: Final = 50
_MAX_RECOVERY_FILE_BYTES: Final = 1_048_576
_MAX_RECOVERY_TOTAL_BYTES: Final = 10_485_760
_DRIVE_PATH: Final = re.compile(r"^[A-Za-z]:")


class WorkspaceGitError(RuntimeError):
    """A safe, non-path-bearing Workspace Git boundary error."""


class WorkspaceGitApprovalRequired(WorkspaceGitError):
    """A typed destructive action has not crossed an approval boundary."""


class WorkspaceGitService:
    def __init__(
        self,
        workspace_root: str | os.PathLike[str],
        *,
        recovery_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self.root = Path(workspace_root).expanduser().resolve()
        if not self.root.is_dir():
            raise WorkspaceGitError("Workspace root is unavailable")
        top = self._run("rev-parse", "--show-toplevel").strip()
        try:
            if Path(top).resolve() != self.root:
                raise WorkspaceGitError("Workspace root is not the repository root")
        except OSError as exc:
            raise WorkspaceGitError("Git repository identity is invalid") from exc
        self.recovery_root = Path(recovery_root).expanduser().resolve() if recovery_root else None
        if self.recovery_root is not None and self.recovery_root.is_relative_to(self.root):
            raise WorkspaceGitError("Git recovery storage must be outside the Workspace")

    def _run(self, *args: str, timeout: float = 8.0, allow_failure: bool = False) -> str:
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "Never",
            "LC_ALL": "C.UTF-8",
        }
        try:
            completed = subprocess.run(
                ["git", "--no-pager", *args],
                cwd=self.root,
                env=env,
                check=False,
                capture_output=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkspaceGitError("Git operation is unavailable") from exc
        if completed.returncode != 0 and not allow_failure:
            raise WorkspaceGitError("Git operation failed")
        raw = completed.stdout[: _MAX_OUTPUT_BYTES + 1]
        if len(raw) > _MAX_OUTPUT_BYTES:
            raw = raw[:_MAX_OUTPUT_BYTES]
        return raw.decode("utf-8", errors="replace")

    def normalize_paths(self, paths: list[str] | tuple[str, ...]) -> tuple[str, ...]:
        if not paths or len(paths) > _MAX_FILES:
            raise WorkspaceGitError("Git path scope is invalid")
        normalized: list[str] = []
        for raw in paths:
            value = str(raw).strip().replace("\\", "/")
            path = PurePosixPath(value)
            if (
                not value
                or value.startswith("/")
                or _DRIVE_PATH.match(value)
                or ".." in path.parts
                or ".git" in path.parts
            ):
                raise WorkspaceGitError("Git path scope is invalid")
            candidate = (self.root / Path(*path.parts)).resolve()
            if not candidate.is_relative_to(self.root):
                raise WorkspaceGitError("Git path scope escapes the Workspace")
            normalized.append(path.as_posix())
        return tuple(dict.fromkeys(normalized))

    def _status(self) -> tuple[list[dict[str, Any]], str, bool]:
        raw = self._run("status", "--porcelain=v1", "--branch", "-z")
        records = raw.split("\0")
        header = records.pop(0) if records and records[0].startswith("## ") else ""
        branch = header[3:].split("...", 1)[0].strip() if header else self._run("branch", "--show-current").strip()
        files: list[dict[str, Any]] = []
        index = 0
        while index < len(records) and len(files) < _MAX_FILES:
            record = records[index]
            index += 1
            if not record or len(record) < 4:
                continue
            index_status, worktree_status = record[0], record[1]
            path = record[3:]
            if index_status in {"R", "C"} and index < len(records):
                path = records[index]
                index += 1
            safe_path = self.normalize_paths([path])[0]
            files.append(
                {
                    "path": safe_path,
                    "index_status": index_status,
                    "worktree_status": worktree_status,
                }
            )
        return files, branch or "detached", bool(files)

    def _numstat(self) -> dict[str, tuple[int, int]]:
        totals: dict[str, tuple[int, int]] = {}
        for args in (("diff", "--numstat"), ("diff", "--cached", "--numstat")):
            for line in self._run(*args).splitlines():
                fields = line.split("\t", 2)
                if len(fields) != 3:
                    continue
                added = int(fields[0]) if fields[0].isdigit() else 0
                deleted = int(fields[1]) if fields[1].isdigit() else 0
                path = fields[2].split(" => ")[-1].strip("{}")
                with_current = totals.get(path, (0, 0))
                totals[path] = (with_current[0] + added, with_current[1] + deleted)
        return totals

    def _ahead_behind(self) -> tuple[int, int]:
        raw = self._run("rev-list", "--left-right", "--count", "@{upstream}...HEAD", allow_failure=True).strip()
        try:
            behind, ahead = (int(value) for value in raw.split())
            return ahead, behind
        except (TypeError, ValueError):
            return 0, 0

    def _commits(self, limit: int = 20) -> list[dict[str, str]]:
        count = max(1, min(int(limit), _MAX_COMMITS))
        raw = self._run(
            "log",
            f"-{count}",
            "--pretty=format:%H%x1f%h%x1f%an%x1f%aI%x1f%s%x1e",
            allow_failure=True,
        )
        commits: list[dict[str, str]] = []
        for record in raw.split("\x1e"):
            fields = record.strip().split("\x1f")
            if len(fields) != 5:
                continue
            commits.append(
                {
                    "id": fields[0],
                    "short_id": fields[1],
                    "author": fields[2],
                    "authored_at": fields[3],
                    "subject": fields[4],
                }
            )
        return commits

    def snapshot(self, *, diff_path: str | None = None, commit_limit: int = 20) -> dict[str, Any]:
        files, branch, dirty = self._status()
        numstat = self._numstat()
        for item in files:
            additions, deletions = numstat.get(item["path"], (0, 0))
            item["additions"] = additions
            item["deletions"] = deletions
        args = ["diff", "--no-ext-diff", "--unified=3"]
        if diff_path is not None:
            args.extend(["--", self.normalize_paths([diff_path])[0]])
        diff = self._run(*args)
        staged_args = ["diff", "--cached", "--no-ext-diff", "--unified=3"]
        if diff_path is not None:
            staged_args.extend(["--", self.normalize_paths([diff_path])[0]])
        staged_diff = self._run(*staged_args)
        ahead, behind = self._ahead_behind()
        head = self._run("rev-parse", "HEAD", allow_failure=True).strip() or None
        index_fingerprint = hashlib.sha256(
            self._run("ls-files", "--stage").encode("utf-8")
        ).hexdigest()
        content_fingerprint = hashlib.sha256(
            (staged_diff + "\0" + diff).encode("utf-8")
        ).hexdigest()
        fingerprint = hashlib.sha256(
            f"{head}\0{branch}\0{index_fingerprint}\0{content_fingerprint}\0{ahead}\0{behind}\0{files!r}".encode()
        ).hexdigest()
        return {
            "head": head,
            "branch": branch,
            "ahead": ahead,
            "behind": behind,
            "dirty": dirty,
            "files": files,
            "diff": diff,
            "diff_truncated": len(diff.encode("utf-8")) >= _MAX_OUTPUT_BYTES,
            "staged_diff": staged_diff,
            "staged_diff_truncated": len(staged_diff.encode("utf-8")) >= _MAX_OUTPUT_BYTES,
            "commits": self._commits(commit_limit),
            "branches": self.list_branches(),
            "index_fingerprint": index_fingerprint,
            "content_fingerprint": content_fingerprint,
            "fingerprint": fingerprint,
        }

    def stage(self, paths: list[str]) -> dict[str, Any]:
        scoped = self.normalize_paths(paths)
        self._run("add", "--", *scoped)
        return self.snapshot()

    def unstage(self, paths: list[str]) -> dict[str, Any]:
        scoped = self.normalize_paths(paths)
        self._run("restore", "--staged", "--", *scoped)
        return self.snapshot()

    def create_branch(self, branch: str) -> dict[str, Any]:
        name = str(branch).strip()
        if not name or len(name) > 200 or self._run("check-ref-format", "--branch", name, allow_failure=True).strip() != name:
            raise WorkspaceGitError("Git branch name is invalid")
        self._run("switch", "-c", name)
        return self.snapshot()

    def switch_branch(self, branch: str, *, approved: bool = False) -> dict[str, Any]:
        dirty = self._status()[2]
        if dirty and not approved:
            raise WorkspaceGitApprovalRequired("Dirty branch switching requires approval")
        name = str(branch).strip()
        if not name or len(name) > 200:
            raise WorkspaceGitError("Git branch name is invalid")
        recovery_id = None
        if dirty:
            paths = tuple(item["path"] for item in self._status()[0])
            recovery_id = self._write_recovery(
                "branch_switch",
                paths=paths,
                branch=self._status()[1],
                oid=self._run("rev-parse", "HEAD", allow_failure=True).strip() or None,
            )
        self._run("switch", name)
        snapshot = self.snapshot()
        if recovery_id is not None:
            snapshot["recovery_id"] = recovery_id
        return snapshot

    def list_branches(self) -> list[str]:
        raw = self._run("for-each-ref", "--format=%(refname:short)", "refs/heads")
        return [line.strip() for line in raw.splitlines() if line.strip()][:_MAX_FILES]

    def commit(self, message: str, *, approved: bool = False) -> dict[str, Any]:
        if not approved:
            raise WorkspaceGitApprovalRequired("Git commit requires approval")
        value = str(message).strip()
        if not value or len(value.encode("utf-8")) > 500:
            raise WorkspaceGitError("Git commit message is invalid")
        if not self._run("diff", "--cached", "--name-only").strip():
            raise WorkspaceGitError("Git commit requires staged changes")
        self._run("commit", "-m", value, timeout=30.0)
        return self.snapshot()

    def _validate_branch(self, branch: str) -> str:
        name = str(branch).strip()
        if not name or len(name) > 200 or self._run("check-ref-format", "--branch", name, allow_failure=True).strip() != name:
            raise WorkspaceGitError("Git branch name is invalid")
        return name

    def _read_git_object(self, spec: str) -> bytes | None:
        try:
            completed = subprocess.run(
                ["git", "--no-pager", "show", spec],
                cwd=self.root,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
                check=False,
                capture_output=True,
                timeout=8.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkspaceGitError("Git recovery capture is unavailable") from exc
        if completed.returncode != 0:
            return None
        if len(completed.stdout) > _MAX_RECOVERY_FILE_BYTES:
            raise WorkspaceGitError("Git recovery file exceeds its byte limit")
        return completed.stdout

    def _capture_paths(self, paths: tuple[str, ...]) -> list[dict[str, Any]]:
        captured: list[dict[str, Any]] = []
        total = 0
        for path in paths:
            target = self.root / Path(*PurePosixPath(path).parts)
            if target.is_symlink() or target.is_dir():
                raise WorkspaceGitError("Git recovery accepts regular files only")
            worktree_data = target.read_bytes() if target.exists() else None
            if worktree_data is not None and len(worktree_data) > _MAX_RECOVERY_FILE_BYTES:
                raise WorkspaceGitError("Git recovery file exceeds its byte limit")
            index_data = self._read_git_object(f":{path}")
            head_data = self._read_git_object(f"HEAD:{path}")
            total += sum(len(value) for value in (worktree_data, index_data) if value is not None)
            if total > _MAX_RECOVERY_TOTAL_BYTES:
                raise WorkspaceGitError("Git recovery scope exceeds its byte limit")
            captured.append(
                {
                    "path": path,
                    "worktree_exists": worktree_data is not None,
                    "worktree_sha256": hashlib.sha256(worktree_data).hexdigest() if worktree_data is not None else None,
                    "worktree_base64": base64.b64encode(worktree_data).decode("ascii") if worktree_data is not None else None,
                    "index_exists": index_data is not None,
                    "index_sha256": hashlib.sha256(index_data).hexdigest() if index_data is not None else None,
                    "index_base64": base64.b64encode(index_data).decode("ascii") if index_data is not None else None,
                    "head_exists": head_data is not None,
                }
            )
        return captured

    def _write_recovery(
        self,
        operation: str,
        *,
        paths: tuple[str, ...] = (),
        branch: str | None = None,
        oid: str | None = None,
    ) -> str:
        if self.recovery_root is None:
            raise WorkspaceGitError("Git recovery storage is unavailable")
        recovery_id = f"gitrec_{uuid.uuid4().hex}"
        manifest = {
            "schema_version": "workspace.git.recovery.v1",
            "recovery_id": recovery_id,
            "operation": operation,
            "workspace_fingerprint": hashlib.sha256(str(self.root).encode("utf-8")).hexdigest(),
            "head": self._run("rev-parse", "HEAD", allow_failure=True).strip() or None,
            "branch": branch,
            "oid": oid,
            "files": self._capture_paths(paths),
        }
        self.recovery_root.mkdir(parents=True, exist_ok=True)
        target = self.recovery_root / f"{recovery_id}.json"
        temporary = self.recovery_root / f".{recovery_id}.{uuid.uuid4().hex}.tmp"
        temporary.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, target)
        return recovery_id

    def _load_recovery(self, recovery_id: str) -> dict[str, Any]:
        if self.recovery_root is None or not re.fullmatch(r"gitrec_[0-9a-f]{32}", str(recovery_id)):
            raise WorkspaceGitError("Git recovery identity is invalid")
        target = (self.recovery_root / f"{recovery_id}.json").resolve()
        if not target.is_relative_to(self.recovery_root) or not target.is_file() or target.is_symlink():
            raise WorkspaceGitError("Git recovery point is unavailable")
        try:
            value = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise WorkspaceGitError("Git recovery point is invalid") from exc
        expected = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()
        if not isinstance(value, dict) or value.get("workspace_fingerprint") != expected:
            raise WorkspaceGitError("Git recovery Workspace mismatch")
        return value

    def discard(self, paths: list[str], *, approved: bool = False) -> dict[str, Any]:
        if not approved:
            raise WorkspaceGitApprovalRequired("Discarding Git changes requires approval")
        scoped = self.normalize_paths(paths)
        recovery_id = self._write_recovery("discard", paths=scoped)
        self._discard_paths(scoped)
        return {"recovery_id": recovery_id, "snapshot": self.snapshot()}

    def _discard_paths(self, scoped: tuple[str, ...]) -> None:
        for path in scoped:
            if self._read_git_object(f"HEAD:{path}") is not None:
                self._run("restore", "--source=HEAD", "--staged", "--worktree", "--", path)
                continue
            self._run("rm", "--cached", "-f", "--ignore-unmatch", "--", path, allow_failure=True)
            target = self.root / Path(*PurePosixPath(path).parts)
            if target.exists():
                if target.is_symlink() or not target.is_file():
                    raise WorkspaceGitError("Git discard accepts regular files only")
                target.unlink()

    def delete_branch(self, branch: str, *, approved: bool = False) -> dict[str, Any]:
        if not approved:
            raise WorkspaceGitApprovalRequired("Deleting a Git branch requires approval")
        name = self._validate_branch(branch)
        if name == self._status()[1]:
            raise WorkspaceGitError("The current Git branch cannot be deleted")
        oid = self._run("rev-parse", "--verify", f"refs/heads/{name}", allow_failure=True).strip()
        if not oid:
            raise WorkspaceGitError("Git branch is unavailable")
        recovery_id = self._write_recovery("branch_delete", branch=name, oid=oid)
        self._run("branch", "-D", name)
        return {"recovery_id": recovery_id, "snapshot": self.snapshot()}

    @staticmethod
    def _decoded_file(entry: dict[str, Any], prefix: str) -> bytes | None:
        if not entry.get(f"{prefix}_exists"):
            return None
        try:
            data = base64.b64decode(str(entry[f"{prefix}_base64"]), validate=True)
        except (KeyError, ValueError) as exc:
            raise WorkspaceGitError("Git recovery file is invalid") from exc
        if hashlib.sha256(data).hexdigest() != entry.get(f"{prefix}_sha256"):
            raise WorkspaceGitError("Git recovery checksum mismatch")
        return data

    def restore_recovery(self, recovery_id: str, *, approved: bool = False) -> dict[str, Any]:
        if not approved:
            raise WorkspaceGitApprovalRequired("Restoring Git state requires approval")
        manifest = self._load_recovery(recovery_id)
        operation = manifest.get("operation")
        if operation == "branch_delete":
            branch = self._validate_branch(str(manifest.get("branch") or ""))
            oid = str(manifest.get("oid") or "")
            if not re.fullmatch(r"[0-9a-f]{40,64}", oid):
                raise WorkspaceGitError("Git recovery branch object is invalid")
            reverse_id = self._write_recovery("branch_restore", branch=branch, oid=oid)
            self._run("branch", branch, oid)
            return {"reverse_recovery_id": reverse_id, "snapshot": self.snapshot()}
        if operation == "branch_restore":
            branch = self._validate_branch(str(manifest.get("branch") or ""))
            oid = str(manifest.get("oid") or "")
            current_oid = self._run("rev-parse", "--verify", f"refs/heads/{branch}", allow_failure=True).strip()
            if not current_oid or current_oid != oid or branch == self._status()[1]:
                raise WorkspaceGitError("Git recovery branch changed")
            reverse_id = self._write_recovery("branch_delete", branch=branch, oid=oid)
            self._run("branch", "-D", branch)
            return {"reverse_recovery_id": reverse_id, "snapshot": self.snapshot()}
        raw_files = manifest.get("files")
        if not isinstance(raw_files, list):
            raise WorkspaceGitError("Git recovery files are invalid")
        scoped = self.normalize_paths([str(item.get("path") or "") for item in raw_files if isinstance(item, dict)])
        if len(scoped) != len(raw_files):
            raise WorkspaceGitError("Git recovery scope is invalid")
        if operation == "branch_switch":
            current_branch = self._status()[1]
            current_oid = self._run("rev-parse", "HEAD", allow_failure=True).strip() or None
            reverse_id = self._write_recovery(
                "branch_switch", paths=scoped, branch=current_branch, oid=current_oid
            )
            target_branch = self._validate_branch(str(manifest.get("branch") or ""))
            self._discard_paths(scoped)
            self._run("switch", target_branch)
        else:
            reverse_id = self._write_recovery("recovery_restore", paths=scoped)
        for path, entry in zip(scoped, raw_files, strict=True):
            if not isinstance(entry, dict):
                raise WorkspaceGitError("Git recovery file is invalid")
            target = self.root / Path(*PurePosixPath(path).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry.get("head_exists"):
                self._run("restore", "--source=HEAD", "--staged", "--worktree", "--", path)
            else:
                self._run("rm", "--cached", "-f", "--ignore-unmatch", "--", path, allow_failure=True)
                if target.exists():
                    if target.is_symlink() or not target.is_file():
                        raise WorkspaceGitError("Git recovery accepts regular files only")
                    target.unlink()
            index_data = self._decoded_file(entry, "index")
            if index_data is not None:
                target.write_bytes(index_data)
                self._run("add", "--", path)
            worktree_data = self._decoded_file(entry, "worktree")
            if worktree_data is None:
                if target.exists():
                    target.unlink()
            else:
                target.write_bytes(worktree_data)
        return {"reverse_recovery_id": reverse_id, "snapshot": self.snapshot()}


__all__ = ["WorkspaceGitApprovalRequired", "WorkspaceGitError", "WorkspaceGitService"]
