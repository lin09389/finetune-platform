#!/usr/bin/env python3
"""Non-blocking-ready static inventory for the Pi SDK cutover boundary.

The checker deliberately inspects a small set of production entrypoints. Tests,
documentation, generated dependencies, and the dormant legacy transports are
classified outside the blocking surface. CI wiring is intentionally deferred.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

PINNED_PI_VERSION = "0.83.0"
PI_PACKAGES = (
    "@earendil-works/pi-agent-core",
    "@earendil-works/pi-ai",
    "@earendil-works/pi-coding-agent",
)

PYTHON_PI_ENTRYPOINTS = (
    "server/agent_runtime/pi_provider.py",
    "server/agent_runtime/websocket.py",
)
PUBLIC_CLIENT_PYTHON = (
    "server/api/agent_client.py",
    "server/agent_runtime/client_gateway.py",
    "server/agent_runtime/client_protocol.py",
)
PI_RENDERER_ENTRYPOINTS = (
    "client/src/agent/transport/piClientTransport.ts",
    "client/src/agent/runtime/piWorkbenchController.ts",
    "client/src/agent/runtime/piWorkbenchRuntime.ts",
    "client/src/agent/runtime/usePiWorkbench.ts",
    "client/src/agent/workbench/AgentWorkbenchRoute.tsx",
)
PI_ROUTE = "client/src/agent/workbench/AgentWorkbenchRoute.tsx"
PI_HOST_GLOB = "electron/pi-runtime/*.ts"
PI_HOST_EXCLUDED = frozenset(
    {"electron/pi-runtime/sdk-probe.ts", "electron/pi-runtime/ws.d.ts"}
)


@dataclass(frozen=True, order=True)
class Finding:
    rule_id: str
    path: str
    line: int
    reason: str


def _portable_path(value: str | Path) -> Path:
    text = str(value)
    if "\\" in text:
        text = text.replace("\\", "/")
    return Path(text)


def find_repository_root(start: str | Path | None = None) -> Path:
    """Find the nearest root with the two authoritative Node manifests."""

    candidate = _portable_path(start or Path(__file__)).resolve()
    if candidate.is_file():
        candidate = candidate.parent
    for current in (candidate, *candidate.parents):
        if (current / "package.json").is_file() and (
            current / "package-lock.json"
        ).is_file():
            return current
    raise FileNotFoundError(f"repository root not found from {candidate}")


def _relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _line(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _existing(root: Path, relatives: Iterable[str]) -> Iterable[tuple[str, Path]]:
    for relative in relatives:
        path = root / relative
        if path.is_file():
            yield relative, path


def _python_imports(source: str) -> list[tuple[str, int]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    imports: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append((node.module, node.lineno))
    return imports


def _strip_ts_comments_and_strings(source: str) -> str:
    pattern = re.compile(
        r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`",
        re.DOTALL,
    )
    return pattern.sub(lambda match: "\n" * match.group(0).count("\n"), source)


def _add_pattern_findings(
    findings: list[Finding],
    *,
    rule_id: str,
    relative: str,
    source: str,
    patterns: Sequence[tuple[re.Pattern[str], str]],
    stripped: bool = True,
) -> None:
    haystack = _strip_ts_comments_and_strings(source) if stripped else source
    for pattern, reason in patterns:
        match = pattern.search(haystack)
        if match:
            findings.append(
                Finding(rule_id, relative, _line(haystack, match.start()), reason)
            )
            return


def _scan_runtime_dependencies(root: Path, findings: list[Finding]) -> None:
    manifests: dict[str, object] = {}
    for name in ("package.json", "package-lock.json"):
        path = root / name
        try:
            manifests[name] = json.loads(_read(path))
        except (OSError, json.JSONDecodeError) as exc:
            findings.append(
                Finding(
                    "PI008", name, 1, f"cannot verify pinned Pi SDK versions: {exc}"
                )
            )
            return

    package = manifests["package.json"]
    lock = manifests["package-lock.json"]
    dependencies = package.get("dependencies", {}) if isinstance(package, dict) else {}
    packages = lock.get("packages", {}) if isinstance(lock, dict) else {}
    root_lock = packages.get("", {}) if isinstance(packages, dict) else {}
    lock_dependencies = (
        root_lock.get("dependencies", {}) if isinstance(root_lock, dict) else {}
    )
    mismatches: list[str] = []
    for dependency in PI_PACKAGES:
        values = (
            dependencies.get(dependency) if isinstance(dependencies, dict) else None,
            lock_dependencies.get(dependency)
            if isinstance(lock_dependencies, dict)
            else None,
            packages.get(f"node_modules/{dependency}", {}).get("version")
            if isinstance(packages, dict)
            and isinstance(packages.get(f"node_modules/{dependency}"), dict)
            else None,
        )
        if any(value != PINNED_PI_VERSION for value in values):
            mismatches.append(f"{dependency}={values!r}")
    if mismatches:
        findings.append(
            Finding(
                "PI008",
                "package.json",
                1,
                f"Pi packages must be exactly and consistently pinned to {PINNED_PI_VERSION}: "
                + "; ".join(mismatches),
            )
        )


def scan_repository(root: str | Path) -> list[Finding]:
    root_path = _portable_path(root).resolve()
    findings: list[Finding] = []

    for relative, path in _existing(root_path, PYTHON_PI_ENTRYPOINTS):
        source = _read(path)
        for module, line_number in _python_imports(source):
            if (
                module == "langgraph"
                or module.startswith("langgraph.")
                or "deepagents" in module.lower()
            ):
                findings.append(
                    Finding(
                        "PI001",
                        relative,
                        line_number,
                        f"production Pi entrypoint imports legacy runtime {module}",
                    )
                )
            if module.startswith(
                (
                    "agent_session.goal_planner",
                    "agent_session.phase_controller",
                    "agent_session.phase_tool_router",
                    "agent_session.subagent_orchestrator",
                    "agent_session.async_subagents",
                    "agent_session.work_unit",
                )
            ):
                findings.append(
                    Finding(
                        "PI002",
                        relative,
                        line_number,
                        f"production Pi entrypoint imports legacy control plane {module}",
                    )
                )

    for relative, path in _existing(root_path, PUBLIC_CLIENT_PYTHON):
        for module, line_number in _python_imports(_read(path)):
            if module in {"agent_runtime.websocket", "agent_runtime.protocol"}:
                findings.append(
                    Finding(
                        "PI003",
                        relative,
                        line_number,
                        f"public client imports private Worker boundary {module}",
                    )
                )

    renderer_patterns = (
        (
            re.compile(r"\b(?:runtimeToken|runtime_token)\b"),
            "renderer handles a private Runtime Token",
        ),
        (
            re.compile(r"\b(?:ticketDigest|ticket_digest)\b"),
            "renderer handles a stored ticket digest",
        ),
        (
            re.compile(r"\b(?:providerSecret|provider_secret)\b"),
            "renderer handles a provider secret",
        ),
    )
    fallback_patterns = (
        (
            re.compile(r"\bnew\s+EventSource\s*\("),
            "Pi WebSocket path constructs an EventSource fallback",
        ),
        (
            re.compile(r"from\s+[^\n]*(?:agentTransport|agentSessionStream)"),
            "Pi WebSocket path imports legacy SSE transport",
        ),
    )
    for relative, path in _existing(root_path, PI_RENDERER_ENTRYPOINTS):
        source = _read(path)
        _add_pattern_findings(
            findings,
            rule_id="PI004",
            relative=relative,
            source=source,
            patterns=renderer_patterns,
        )
        _add_pattern_findings(
            findings,
            rule_id="PI005",
            relative=relative,
            source=source,
            patterns=fallback_patterns,
        )

    route = root_path / PI_ROUTE
    if route.is_file():
        source = _read(route)
        has_pi = bool(
            re.search(r"(?:usePiWorkbench|PiWorkbench|piClientTransport)", source)
        )
        has_legacy = bool(
            re.search(
                r"(?:AgentWorkbenchPage|AgentTransport|connectAgentSessionStream|agentTransport)",
                source,
            )
        )
        if has_pi and has_legacy:
            findings.append(
                Finding(
                    "PI006",
                    PI_ROUTE,
                    1,
                    "Pi Build route composes both public WebSocket and legacy SSE paths",
                )
            )

    host_paths = sorted(root_path.glob(PI_HOST_GLOB))
    legacy_control_patterns = (
        (
            re.compile(
                r"\b(?:GoalPlanner|PhaseController|WorkUnitOrchestrator|activateWorkUnit)\s*\("
            ),
            "Pi host activates Goal/Phase/WorkUnit control",
        ),
        (
            re.compile(r"\b(?:startAsyncSubagent|delegateTask|delegate_task)\s*\("),
            "Pi host activates legacy subagent control",
        ),
    )
    local_authority_patterns = (
        (
            re.compile(r"\bcreateLocal(?:Bash|File|Read|Write|Edit)Operations\s*\("),
            "Pi host enables direct local operations",
        ),
        (
            re.compile(r"\bSessionManager\.(?:create|open)\s*\("),
            "Pi host enables Pi JSONL session authority",
        ),
        (
            re.compile(r"\b(?:AuthStorage|ModelRegistry|CredentialStore)\s*\("),
            "Pi host enables Pi credential/model authority",
        ),
        (
            re.compile(
                r"\.\s*(?:loadExtensions|loadPackages|registerProvider|loadExecutableResources)\s*\("
            ),
            "Pi host enables executable resources or provider registration",
        ),
        (
            re.compile(r"\breadFileSync\s*\(\s*['\"][^'\"]*(?:auth|models)\.json['\"]"),
            "Pi host reads Pi auth/model authority files",
        ),
    )
    for path in host_paths:
        relative = _relative(root_path, path)
        if relative in PI_HOST_EXCLUDED:
            continue
        source = _read(path)
        _add_pattern_findings(
            findings,
            rule_id="PI002",
            relative=relative,
            source=source,
            patterns=legacy_control_patterns,
        )
        _add_pattern_findings(
            findings,
            rule_id="PI007",
            relative=relative,
            source=source,
            patterns=local_authority_patterns,
            stripped=False,
        )

    _scan_runtime_dependencies(root_path, findings)
    return sorted(set(findings))


def architecture_inventory(root: str | Path) -> list[tuple[str, str, str]]:
    root_path = _portable_path(root).resolve()
    rows = [
        (
            "public client",
            "server/api/agent_client.py",
            "REST one-time ticket plus agent.client.v2 WebSocket",
        ),
        (
            "private worker",
            "server/agent_runtime/websocket.py",
            "loopback agent.pi.runtime.v1 Runtime Token boundary",
        ),
        (
            "Pi SDK host",
            "electron/pi-runtime/coding-agent-host.ts",
            "one published AgentSession per active Pi Build session",
        ),
        (
            "legacy rollback",
            "server/api/agent_sessions.py",
            "Agent SSE remains available before Task 17",
        ),
        (
            "renderer route",
            PI_ROUTE,
            "production route owner; determines whether Pi Workbench is active",
        ),
        (
            "Electron IPC",
            "electron/preload.js",
            "narrow renderer bridge; must not expose private authority",
        ),
    ]
    return [row for row in rows if (root_path / row[1]).is_file()]


def _print_report(root: Path, findings: Sequence[Finding]) -> None:
    print(f"Pi SDK architecture inventory: {root}")
    for category, path, reason in architecture_inventory(root):
        print(f"INVENTORY {category}: {path} - {reason}")
    if findings:
        for item in findings:
            print(f"[{item.rule_id}] {item.path}:{item.line} - {item.reason}")
        print(f"RESULT blocked: {len(findings)} finding(s)")
    else:
        print("RESULT pass: 0 blocking findings")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=str, help="repository root (auto-discovered by default)"
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="print real findings but return success for inventory collection",
    )
    args = parser.parse_args(argv)
    try:
        root = find_repository_root(args.root or Path(__file__))
    except FileNotFoundError as exc:
        print(f"[PI000] <root>:1 - {exc}", file=sys.stderr)
        return 2
    findings = scan_repository(root)
    _print_report(root, findings)
    return 0 if args.report_only or not findings else 1


if __name__ == "__main__":
    raise SystemExit(main())
