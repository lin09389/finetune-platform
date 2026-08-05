"""Bounded host-command execution for approved canonical Pi invocations."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from tool_platform.builtins.execute import ExecuteOutput

from .contracts import CanonicalToolInvocation
from .repository import AgentRuntimeRepository

_DEFAULT_TIMEOUT_SECONDS: Final[int] = 300
_MAX_TIMEOUT_SECONDS: Final[int] = 3600
_MAX_OUTPUT_BYTES: Final[int] = 500_000
_ENV_ALLOWLIST: Final[frozenset[str]] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
    }
)


class CommandBoundaryUnavailable(RuntimeError):
    """The host cannot provide the required process-tree boundary."""


@dataclass(frozen=True, slots=True)
class CommandBoundaryFacts:
    shell: str
    process_tree_termination: bool
    tree_killer: str | None = None


class ManagedCommandBoundary:
    """Run one approved command after a durable dispatch fact exists.

    This is deliberately not advertised as a filesystem sandbox.  It is a
    local, approval-gated process boundary with a minimal environment, bounded
    output/time, and process-tree termination.  A crash after the dispatch fact
    is never automatically replayed by the runtime recovery policy.
    """

    def __init__(
        self,
        repository: AgentRuntimeRepository,
        *,
        workspace_root: str | Path,
        max_output_bytes: int = _MAX_OUTPUT_BYTES,
    ) -> None:
        self.repository = repository
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        if not self.workspace_root.is_dir():
            raise CommandBoundaryUnavailable("authorized workspace is unavailable")
        if max_output_bytes < 1:
            raise ValueError("max_output_bytes must be positive")
        self.max_output_bytes = max_output_bytes
        self.facts = self._detect_boundary()

    @staticmethod
    def _detect_boundary() -> CommandBoundaryFacts:
        if sys.platform == "win32":
            system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
            if not system_root:
                raise CommandBoundaryUnavailable("Windows process-tree controls are unavailable")
            system32 = Path(system_root).resolve() / "System32"
            shell = system32 / "cmd.exe"
            taskkill = system32 / "taskkill.exe"
            if not shell.is_file() or not taskkill.is_file():
                raise CommandBoundaryUnavailable("Windows process-tree controls are unavailable")
            return CommandBoundaryFacts(
                shell=str(shell),
                process_tree_termination=True,
                tree_killer=str(taskkill),
            )
        shell = "/bin/sh"
        if not Path(shell).is_file() or not hasattr(os, "killpg"):
            raise CommandBoundaryUnavailable("POSIX process-tree controls are unavailable")
        return CommandBoundaryFacts(shell=shell, process_tree_termination=True)

    async def run(
        self,
        command: str,
        timeout: int | None,
        *,
        invocation: CanonicalToolInvocation,
    ) -> ExecuteOutput:
        if not command.strip():
            return ExecuteOutput(output="Error: command is empty", exit_code=2)
        invocation_row = self.repository.get_invocation(invocation.invocation_id)
        if invocation_row is None or invocation_row.get("status") != "running":
            raise RuntimeError("command invocation is not durably approved")
        if invocation_row.get("session_id") != invocation.session_id:
            raise RuntimeError("command invocation ownership mismatch")

        # This committed fact is the replay boundary.  Once it exists, a crash
        # is an unknown mutating outcome and must not cause a second spawn.
        self.repository.append_runtime_event(
            session_id=invocation.session_id,
            frame_id=f"pi-command-dispatch-{invocation.invocation_id}",
            operation_id=invocation.operation_id,
            event_type="invocation.dispatched",
            payload={
                "invocation_id": invocation.invocation_id,
                "tool_call_id": invocation.tool_call_id,
                "canonical_tool_name": invocation.canonical_tool_name,
                "boundary": "approved_local_process_v1",
                "workspace": "/workspace",
            },
            public_event={
                "event_type": "tool.dispatch_started",
                "message": "Approved Pi command started",
                "payload": {
                    "invocation_id": invocation.invocation_id,
                    "tool_call_id": invocation.tool_call_id,
                    "canonical_tool_name": invocation.canonical_tool_name,
                    "workspace": "/workspace",
                },
            },
        )

        effective_timeout = timeout if timeout is not None else _DEFAULT_TIMEOUT_SECONDS
        effective_timeout = max(1, min(int(effective_timeout), _MAX_TIMEOUT_SECONDS))
        env = {name: value for name in _ENV_ALLOWLIST if (value := os.environ.get(name))}
        kwargs: dict[str, object] = {
            "cwd": str(self.workspace_root),
            "env": env,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True

        proc = await asyncio.create_subprocess_shell(
            command,
            executable=self.facts.shell,
            **kwargs,
        )
        reader = asyncio.create_task(self._read_bounded(proc))
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout=effective_timeout)
        except TimeoutError:
            timed_out = True
            await self._terminate_tree(proc)
        except asyncio.CancelledError:
            await self._terminate_tree(proc)
            await reader
            raise
        output, truncated = await reader
        if timed_out:
            suffix = f"\n\nError: command timed out after {effective_timeout}s"
            return ExecuteOutput(output=(output + suffix).strip(), exit_code=124, truncated=truncated)
        exit_code = proc.returncode if proc.returncode is not None else 1
        if exit_code != 0:
            output = f"{output.rstrip()}\n\nExit code: {exit_code}".strip()
        return ExecuteOutput(output=output or "<no output>", exit_code=exit_code, truncated=truncated)

    async def _read_bounded(self, proc: asyncio.subprocess.Process) -> tuple[str, bool]:
        stream = proc.stdout
        if stream is None:
            return "", False
        chunks: list[bytes] = []
        kept = 0
        truncated = False
        root = str(self.workspace_root)
        patterns = tuple(
            value.encode("utf-8")
            for value in {root, root.replace("\\", "/"), root.replace("/", "\\")}
            if value
        )
        retained = b""
        overlap = max((len(value) for value in patterns), default=1) - 1

        def append_output(value: bytes) -> None:
            nonlocal kept, truncated
            remaining = max(0, self.max_output_bytes - kept)
            if remaining:
                taken = value[:remaining]
                chunks.append(taken)
                kept += len(taken)
            if len(value) > remaining:
                truncated = True

        def flush_safe_prefix(*, final: bool = False) -> None:
            nonlocal retained
            if final:
                for pattern in patterns:
                    retained = retained.replace(pattern, b"/workspace")
                append_output(retained)
                retained = b""
                return
            while len(retained) > overlap:
                safe_limit = len(retained) - overlap
                matches = [
                    (index, pattern)
                    for pattern in patterns
                    if (index := retained.find(pattern)) >= 0
                    and index < safe_limit
                ]
                if not matches:
                    append_output(retained[:safe_limit])
                    retained = retained[safe_limit:]
                    continue
                index, pattern = min(matches, key=lambda item: item[0])
                append_output(retained[:index])
                append_output(b"/workspace")
                retained = retained[index + len(pattern) :]

        while True:
            chunk = await stream.read(64 * 1024)
            if not chunk:
                break
            retained += chunk
            flush_safe_prefix()
        flush_safe_prefix(final=True)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        if truncated:
            text += f"\n\n... Output truncated at {self.max_output_bytes} bytes."
        return text, truncated

    async def _terminate_tree(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        if sys.platform == "win32":
            taskkill = self.facts.tree_killer
            if taskkill:
                killer = await asyncio.create_subprocess_exec(
                    taskkill,
                    "/PID",
                    str(proc.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            if proc.returncode is None:
                proc.kill()
        else:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()


__all__ = [
    "CommandBoundaryFacts",
    "CommandBoundaryUnavailable",
    "ManagedCommandBoundary",
]
