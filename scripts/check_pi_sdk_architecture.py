#!/usr/bin/env python3
"""Static inventory for the Pi SDK cutover and runtime convergence boundary.

The checker deliberately inspects a small set of production entrypoints. Tests,
documentation, generated dependencies, and dormant rollback-only renderer
modules are classified outside the blocking surface.

PI009–PI011 enumerate the runtime convergence residual clusters (legacy core
turn host, model broker execution chain, incomplete session model grant
teardown).  ``EXPECTED_CONVERGENCE_FINDINGS`` records each baseline finding
individually as a multiset entry keyed by ``(rule_id, path, site)`` with an
expected count, so the standard CI run stays green while any additional
occurrence, new site, or new file blocks immediately; a baseline entry whose
findings fall short is reported as STALE.  ``--audit`` turns the expected
residuals into blocking findings for an explicit red-light audit run.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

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
AGENT_RENDERER_ROOT = "client/src/agent"
DORMANT_RENDERER_MODULES = frozenset(
    {
        "client/src/agent/transport/agentTransport.ts",
        "client/src/agent/workbench/AgentWorkbenchPage.tsx",
    }
)
PI_HOST_GLOB = "electron/pi-runtime/*.ts"
PI_HOST_EXCLUDED = frozenset(
    {"electron/pi-runtime/sdk-probe.ts", "electron/pi-runtime/ws.d.ts"}
)

# --- Phase D native tool definitions (narrow PI007 exemption) ----------------
NATIVE_TOOL_DEFINITIONS_MODULE = "electron/pi-runtime/native-tool-definitions.ts"
NATIVE_TOOL_NAMES_MODULE = "electron/pi-runtime/native-tool-names.ts"
# The only production module allowed to reference native tool factories —
# and only the six delegable ones. createGrepToolDefinition can never
# delegate its search through GrepOperations (SDK operations seam is incomplete),
# so wiring it anywhere is a finding. Grep is intentionally Python Gateway
# (see grep-python-gateway-architecture-decision.md).
ALLOWED_NATIVE_TOOL_FACTORIES = frozenset(
    {
        "createReadToolDefinition",
        "createLsToolDefinition",
        "createFindToolDefinition",
        "createWriteToolDefinition",
        "createEditToolDefinition",
        "createBashToolDefinition",
    }
)
FORBIDDEN_NATIVE_TOOL_FACTORIES = frozenset({"createGrepToolDefinition"})
# Cross-language golden: mirrors server/tests/test_pi_native_tool_name_ownership.py.
FROZEN_NATIVE_TOOL_GATEWAY_NAMES = {
    "read": "workspace.read_file",
    "ls": "workspace.ls",
    "find": "workspace.glob",
    "write": "workspace.write_file",
    "edit": "workspace.edit_file",
    "bash": "workspace.execute",
}
_NATIVE_TOOL_FACTORY_PATTERN = re.compile(
    r"\b(create(?:Read|Write|Edit|Bash|Grep|Find|Ls)ToolDefinition)\b"
)


def _scan_native_tool_factory_containment(
    root_path: Path, findings: list[Finding]
) -> None:
    """Phase D PI007 narrow exemption enforcement.

    Native tool factories may be referenced only by the adapter module, only
    by the six delegable families (never grep), and the frozen native→
    canonical mapping must stay byte-identical to the cross-language golden.
    The scan deliberately includes PI_HOST_EXCLUDED modules: sdk-probe.ts
    must not quietly gain a production factory path either.
    """
    for path in sorted(root_path.glob(PI_HOST_GLOB)):
        relative = _relative(root_path, path)
        if relative.endswith(".d.ts"):
            continue
        source = _read(path)
        for match in _NATIVE_TOOL_FACTORY_PATTERN.finditer(source):
            factory = match.group(1)
            if factory in FORBIDDEN_NATIVE_TOOL_FACTORIES:
                findings.append(
                    Finding(
                        "PI007",
                        relative,
                        _line(source, match.start()),
                        "Pi host references the blocked native grep factory "
                        "(BLOCKED BY PINNED SDK OPERATIONS SEAM)",
                    )
                )
            elif relative != NATIVE_TOOL_DEFINITIONS_MODULE:
                findings.append(
                    Finding(
                        "PI007",
                        relative,
                        _line(source, match.start()),
                        "Pi host references native tool factories outside the "
                        "native-tool-definitions adapter",
                    )
                )
            elif factory not in ALLOWED_NATIVE_TOOL_FACTORIES:
                findings.append(
                    Finding(
                        "PI007",
                        relative,
                        _line(source, match.start()),
                        "native-tool-definitions references a factory outside "
                        "the six delegable families",
                    )
                )
        if relative != NATIVE_TOOL_DEFINITIONS_MODULE:
            continue
        # The frozen mapping lives in the zero-import leaf module shared
        # with the private protocol validator.
        names_path = root_path / NATIVE_TOOL_NAMES_MODULE
        names_source = (
            names_path.read_text(encoding="utf-8") if names_path.is_file() else ""
        )
        mapping = re.search(
            r"NATIVE_TOOL_GATEWAY_NAMES[^=]*=\s*Object\.freeze\(\{(.*?)\}\)",
            names_source,
            re.DOTALL,
        )
        pairs = (
            dict(re.findall(r'(\w+)\s*:\s*"([a-z_.]+)"', mapping.group(1)))
            if mapping
            else {}
        )
        if pairs != FROZEN_NATIVE_TOOL_GATEWAY_NAMES:
            findings.append(
                Finding(
                    "PI007",
                    NATIVE_TOOL_NAMES_MODULE,
                    _line(names_source, mapping.start()) if mapping else 1,
                    "native-tool-names mapping diverges from the frozen "
                    "native→canonical golden",
                )
            )
        migrated = re.search(
            r"MIGRATED_NATIVE_FAMILIES[^=]*=\s*Object\.freeze\(\[(.*?)\]\)",
            source,
            re.DOTALL,
        )
        enabled = (
            {
                item.strip('" ')
                for item in migrated.group(1).split(",")
                if item.strip('" ')
            }
            if migrated
            else set()
        )
        if not enabled <= set(FROZEN_NATIVE_TOOL_GATEWAY_NAMES):
            findings.append(
                Finding(
                    "PI007",
                    relative,
                    _line(source, migrated.start()) if migrated else 1,
                    "MIGRATED_NATIVE_FAMILIES contains an unknown family",
                )
            )


# --- Pi runtime convergence boundaries (Phase B complete) -------------------
#
# Phase B deleted every residual the Phase A baseline recorded (B1 fixed the
# grant teardown, B2 removed the core host, B3 removed the broker chain), so
# the expected baseline is now EMPTY by design: any PI009/PI010/PI011 finding
# is a blocking regression. Never add an entry here to silence a new
# residual; reintroducing the core host, a model.sample producer/dispatcher,
# or incomplete grant teardown must fail the checker outright. PI010 matches
# direct frame production too — `type: "model.sample"` in any production
# pi-runtime host module and `ModelSampleFrame(` construction anywhere in
# the Python runtime — so a producer cannot hide in a newly added file.

CONVERGENCE_TURN_HOST = "electron/pi-runtime/turn-host.ts"
CONVERGENCE_SESSION_RUNNER = "electron/pi-runtime/session-runner.ts"
CONVERGENCE_MODEL_BROKER = "server/agent_runtime/model_broker.py"
CONVERGENCE_WORKER = "electron/pi-runtime/worker.ts"
CONVERGENCE_GRANT_TEARDOWN_METHODS = ("removeCodingHost", "closeAllCodingHosts")
_GRANT_RELEASE_RE = re.compile(r"\bmodelGrants\s*\.\s*(?:delete|clear)\s*\(")

ConvergenceSignature = tuple[str, str, str]

EXPECTED_CONVERGENCE_FINDINGS: Mapping[ConvergenceSignature, int] = MappingProxyType({})


@dataclass(frozen=True, order=True)
class Finding:
    rule_id: str
    path: str
    line: int
    reason: str
    site: str = ""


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


def _python_imports(source: str, relative: str) -> list[tuple[str, int]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    module_parts = list(Path(relative).with_suffix("").parts)
    if module_parts and module_parts[0] == "server":
        module_parts = module_parts[1:]
    package_parts = module_parts[:-1]
    imports: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                keep = max(0, len(package_parts) - node.level + 1)
                resolved_parts = package_parts[:keep]
            else:
                resolved_parts = []
            if node.module:
                resolved_parts.extend(node.module.split("."))
            resolved = ".".join(resolved_parts)
            if resolved:
                imports.append((resolved, node.lineno))
            if not node.module or resolved in {"agent_runtime", "server.agent_runtime"}:
                for alias in node.names:
                    child = ".".join(part for part in (resolved, alias.name) if part)
                    imports.append((child, node.lineno))
    return imports


def _mask_ts(source: str, *, strings: bool) -> str:
    """Mask comments and optionally strings while preserving offsets/newlines."""

    output = list(source)
    index = 0
    while index < len(source):
        if source.startswith("//", index):
            end = source.find("\n", index)
            end = len(source) if end < 0 else end
            for position in range(index, end):
                output[position] = " "
            index = end
            continue
        if source.startswith("/*", index):
            end = source.find("*/", index + 2)
            end = len(source) if end < 0 else end + 2
            for position in range(index, end):
                if output[position] != "\n":
                    output[position] = " "
            index = end
            continue
        if source[index] in {"'", '"', "`"}:
            quote = source[index]
            end = index + 1
            while end < len(source):
                if source[end] == "\\":
                    end += 2
                    continue
                if source[end] == quote:
                    end += 1
                    break
                end += 1
            if strings:
                for position in range(index, min(end, len(source))):
                    if output[position] != "\n":
                        output[position] = " "
            index = end
            continue
        index += 1
    return "".join(output)


def _strip_ts_comments(source: str) -> str:
    return _mask_ts(source, strings=False)


def _strip_ts_comments_and_strings(source: str) -> str:
    return _mask_ts(source, strings=True)


@dataclass(frozen=True)
class TsImport:
    specifier: str
    line: int
    local_names: tuple[str, ...]
    type_only: bool


_TS_IMPORT_RE = re.compile(
    r"\bimport\s+(?P<clause>.*?)\s+from\s+(?P<quote>['\"])(?P<specifier>[^'\"]+)(?P=quote)",
    re.DOTALL,
)


def _ts_imports(source: str) -> list[TsImport]:
    uncommented = _strip_ts_comments(source)
    imports: list[TsImport] = []
    for match in _TS_IMPORT_RE.finditer(uncommented):
        clause = match.group("clause").strip()
        names: list[str] = []
        named_items: list[str] = []
        default = re.match(r"(?:type\s+)?([A-Za-z_$][\w$]*)", clause)
        if default:
            names.append(default.group(1))
        named = re.search(r"\{(.*?)\}", clause, re.DOTALL)
        if named:
            for item in named.group(1).split(","):
                token = item.strip()
                if not token:
                    continue
                named_items.append(token)
                token = re.sub(r"^type\s+", "", token)
                names.append(re.split(r"\s+as\s+", token)[-1].strip())
        type_only = clause.startswith("type ") or (
            default is None
            and bool(named_items)
            and all(item.startswith("type ") for item in named_items)
        )
        imports.append(
            TsImport(
                specifier=match.group("specifier"),
                line=_line(uncommented, match.start()),
                local_names=tuple(name for name in names if name),
                type_only=type_only,
            )
        )
    return imports


def _resolve_ts_import(root: Path, source_relative: str, specifier: str) -> str | None:
    if not specifier.startswith("."):
        return None
    base = root / Path(source_relative).parent / specifier
    candidates = (
        base,
        base.with_suffix(".ts"),
        base.with_suffix(".tsx"),
        base / "index.ts",
        base / "index.tsx",
    )
    renderer_root = (root / AGENT_RENDERER_ROOT).resolve()
    for candidate in candidates:
        if not candidate.is_file():
            continue
        resolved = candidate.resolve()
        try:
            resolved.relative_to(renderer_root)
        except ValueError:
            return None
        relative = _relative(root, resolved)
        if re.search(r"(?:^|[./])(?:test|tests|__tests__)(?:[./])", relative):
            return None
        if re.search(r"\.(?:test|spec|stories|story)\.[^.]+$", relative):
            return None
        return relative
    return None


def _ts_method_body(source: str, name: str) -> tuple[str, int] | None:
    """Slice one TypeScript method body (paren/brace matched) with its line."""

    for match in re.finditer(rf"\b{re.escape(name)}\s*\(", source):
        if source[: match.start()].rstrip().endswith("."):
            continue  # a call site, not the definition
        index = match.end() - 1
        depth = 0
        while index < len(source):
            char = source[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    break
            index += 1
        brace = source.find("{", index)
        if brace < 0:
            return None
        cursor = brace
        depth = 0
        while cursor < len(source):
            char = source[cursor]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return source[brace : cursor + 1], _line(source, match.start())
            cursor += 1
        return None
    return None


def _convergence_host_modules(root: Path) -> list[tuple[str, Path]]:
    modules: list[tuple[str, Path]] = []
    for path in sorted(root.glob(PI_HOST_GLOB)):
        relative = _relative(root, path)
        if relative in PI_HOST_EXCLUDED or relative.endswith(".d.ts"):
            continue
        modules.append((relative, path))
    return modules


def _host_import_target(specifier: str, stem: str) -> bool:
    return bool(re.search(rf"(?:^|[./]){re.escape(stem)}$", specifier))


def _renderer_dependency_closure(
    root: Path,
) -> tuple[list[str], dict[str, list[tuple[TsImport, str | None]]]]:
    seeds = [PI_ROUTE, *PI_RENDERER_ENTRYPOINTS]
    pending = sorted({item for item in seeds if (root / item).is_file()})
    visited: set[str] = set()
    graph: dict[str, list[tuple[TsImport, str | None]]] = {}
    while pending:
        relative = pending.pop(0)
        if relative in visited or relative in DORMANT_RENDERER_MODULES:
            continue
        visited.add(relative)
        records: list[tuple[TsImport, str | None]] = []
        for imported in _ts_imports(_read(root / relative)):
            target = _resolve_ts_import(root, relative, imported.specifier)
            records.append((imported, target))
            if (
                target
                and not imported.type_only
                and target not in visited
                and target not in DORMANT_RENDERER_MODULES
            ):
                pending.append(target)
        graph[relative] = records
        pending.sort()
    return sorted(visited), graph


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


def _private_worker_module(module: str) -> bool:
    normalized = module.removeprefix("server.")
    return normalized in {"agent_runtime.websocket", "agent_runtime.protocol"}


def _legacy_renderer_target(target: str | None, specifier: str) -> bool:
    if target in DORMANT_RENDERER_MODULES:
        return target.endswith("agentTransport.ts")
    return bool(re.search(r"(?:agentTransport|agentSessionStream)$", specifier))


def _renderer_target_owner(target: str | None, specifier: str) -> str | None:
    if target == "client/src/agent/workbench/AgentWorkbenchPage.tsx":
        return "legacy"
    if _legacy_renderer_target(target, specifier):
        return "legacy"
    if _pi_renderer_target(target, specifier):
        return "pi"
    return None


def _pi_renderer_target(target: str | None, specifier: str) -> bool:
    value = target or specifier
    return bool(
        re.search(
            r"(?:piClientTransport|usePiWorkbench|piWorkbenchController|piWorkbenchRuntime)(?:\.[^.]+)?$",
            value,
        )
    )


def _return_expressions(source: str) -> list[tuple[str, int]]:
    code = _strip_ts_comments(source)
    return [
        (match.group(1), _line(code, match.start()))
        for match in re.finditer(r"\breturn\s+(.+?);", code, re.DOTALL)
    ]


def _split_top_level_ternary(expression: str) -> tuple[str, str] | None:
    depth = 0
    question = -1
    for index, char in enumerate(expression):
        if char in "([{":
            depth += 1
        elif char in ")]}" and depth:
            depth -= 1
        elif char == "?" and depth == 0 and question < 0:
            question = index
        elif char == ":" and depth == 0 and question >= 0:
            return expression[question + 1 : index], expression[index + 1 :]
    return None


def _mounted_components(expression: str) -> set[str]:
    return set(re.findall(r"<([A-Z][A-Za-z0-9_$]*)\b", expression))


def _renderer_owner_facts(
    root: Path,
    closure: Sequence[str],
    graph: dict[str, list[tuple[TsImport, str | None]]],
) -> tuple[dict[str, frozenset[str]], dict[str, dict[str, str]]]:
    owners: dict[str, set[str]] = {relative: set() for relative in closure}
    owners["client/src/agent/workbench/AgentWorkbenchPage.tsx"] = {"legacy"}
    owners["client/src/agent/transport/agentTransport.ts"] = {"legacy"}
    components: dict[str, dict[str, str]] = {relative: {} for relative in closure}
    for relative in closure:
        source = _read(root / relative)
        code = _strip_ts_comments_and_strings(source)
        if re.search(r"\bnew\s+PiClientTransport\s*\(", code):
            owners[relative].add("pi")
        if re.search(r"\bnew\s+EventSource\s*\(", code):
            owners[relative].add("legacy")
        for imported, target in graph.get(relative, []):
            if imported.type_only:
                continue
            target_owner = _renderer_target_owner(target, imported.specifier)
            if target_owner:
                owners[relative].add(target_owner)
            if target:
                for local_name in imported.local_names:
                    components[relative][local_name] = target

    changed = True
    while changed:
        changed = False
        for relative in closure:
            for target in components[relative].values():
                if target not in owners:
                    continue
                before = len(owners[relative])
                owners[relative].update(owners[target])
                changed = changed or len(owners[relative]) != before
    return {key: frozenset(value) for key, value in owners.items()}, components


def _branch_has_dual_mount(
    relative: str,
    expression: str,
    direct_owners: frozenset[str],
    owners: dict[str, frozenset[str]],
    components: dict[str, dict[str, str]],
) -> bool:
    if direct_owners == {"pi", "legacy"}:
        return True
    sources: list[frozenset[str]] = []
    if direct_owners:
        sources.append(direct_owners)
    for name in _mounted_components(expression):
        target = components.get(relative, {}).get(name)
        if target and owners.get(target):
            sources.append(owners[target])
    if len(sources) < 2:
        return False
    combined = frozenset().union(*sources)
    return combined == {"pi", "legacy"}


def _scan_renderer_compositions(
    root: Path,
    closure: Sequence[str],
    graph: dict[str, list[tuple[TsImport, str | None]]],
    findings: list[Finding],
) -> None:
    owners, components = _renderer_owner_facts(root, closure, graph)
    for relative in closure:
        source = _read(root / relative)
        imported_owners: set[str] = set()
        for imported, target in graph.get(relative, []):
            if imported.type_only:
                continue
            if _pi_renderer_target(target, imported.specifier):
                imported_owners.add("pi")
            if _legacy_renderer_target(target, imported.specifier):
                imported_owners.add("legacy")
        direct = frozenset(imported_owners)
        for expression, line_number in _return_expressions(source):
            ternary = _split_top_level_ternary(expression)
            branches = ternary if ternary else (expression,)
            if any(
                _branch_has_dual_mount(relative, branch, direct, owners, components)
                for branch in branches
            ):
                findings.append(
                    Finding(
                        "PI006",
                        relative,
                        line_number,
                        "one renderer composition mounts Pi and legacy event owners together",
                    )
                )
                break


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


def scan_convergence_residuals(root: str | Path) -> list[Finding]:
    """PI009–PI011: residual clusters the Phase B convergence deletes.

    Producer/dispatcher sites are flagged; the reserved private-protocol
    ``model.*`` frame decoders (protocol.py / protocol.ts / golden fixture)
    and the non-production sdk-probe harness are deliberately not flagged.
    Every finding carries a stable ``site`` so the baseline can be keyed per
    finding, not per file.
    """

    root_path = _portable_path(root).resolve()
    findings: list[Finding] = []

    if (root_path / CONVERGENCE_TURN_HOST).is_file():
        findings.append(
            Finding(
                "PI009",
                CONVERGENCE_TURN_HOST,
                1,
                "legacy core turn host module still exists",
                site="turn-host-module",
            )
        )
    if (root_path / CONVERGENCE_MODEL_BROKER).is_file():
        findings.append(
            Finding(
                "PI010",
                CONVERGENCE_MODEL_BROKER,
                1,
                "Python model broker execution module still exists",
                site="broker-module",
            )
        )
    if (root_path / CONVERGENCE_SESSION_RUNNER).is_file():
        findings.append(
            Finding(
                "PI010",
                CONVERGENCE_SESSION_RUNNER,
                1,
                "Node model.sample producer module still exists",
                site="session-runner-module",
            )
        )

    for relative, path in _convergence_host_modules(root_path):
        source = _read(path)
        for imported in _ts_imports(source):
            if imported.type_only:
                continue
            if _host_import_target(imported.specifier, "turn-host"):
                findings.append(
                    Finding(
                        "PI009",
                        relative,
                        imported.line,
                        "production Pi host imports the legacy core turn host",
                        site="turn-host-import",
                    )
                )
            if _host_import_target(imported.specifier, "session-runner"):
                findings.append(
                    Finding(
                        "PI010",
                        relative,
                        imported.line,
                        "production Pi host imports the model.sample producer",
                        site="session-runner-import",
                    )
                )
        # Direct frame production in ANY host module. The reserved protocol
        # facts never assign a `type:` key (the direction set and the v1
        # decoder hold bare "model.sample" tokens), so this token shape is
        # unambiguously a producer and cannot hide in a new file.
        host_code = _strip_ts_comments(source)
        for match in re.finditer(r"type\s*:\s*(['\"])model\.sample\1", host_code):
            findings.append(
                Finding(
                    "PI010",
                    relative,
                    _line(host_code, match.start()),
                    "production Pi host emits a model.sample frame",
                    site="model-sample-producer",
                )
            )

    runtime_glob = sorted((root_path / "server/agent_runtime").glob("*.py"))
    for path in runtime_glob:
        relative = _relative(root_path, path)
        if relative == CONVERGENCE_MODEL_BROKER:
            continue
        source = _read(path)
        for module, line_number in _python_imports(source, relative):
            if module == "model_broker" or module.endswith(".model_broker"):
                findings.append(
                    Finding(
                        "PI010",
                        relative,
                        line_number,
                        "production Pi runtime imports the model broker",
                        site="broker-import",
                    )
                )
        for pattern, site, reason in (
            (
                r"handle_model_sample\s*\(",
                "broker-dispatch",
                "model.sample broker dispatcher",
            ),
            (r"ModelBroker\s*\(", "broker-construction", "model broker construction"),
            (
                r"self\._model_broker\s*=",
                "broker-wiring",
                "injected model broker wiring",
            ),
            (
                # Frame construction anywhere in the Python runtime; the
                # `class ModelSampleFrame(...)` definition in protocol.py is
                # the reserved decoder and is excluded by the lookbehind.
                r"(?<!class )ModelSampleFrame\s*\(",
                "model-sample-producer",
                "model.sample frame construction",
            ),
        ):
            for match in re.finditer(pattern, source):
                findings.append(
                    Finding(
                        "PI010",
                        relative,
                        _line(source, match.start()),
                        f"production Pi runtime keeps the {reason}",
                        site=site,
                    )
                )

    worker = root_path / CONVERGENCE_WORKER
    if worker.is_file():
        worker_code = _strip_ts_comments(_read(worker))
        if re.search(r"\bmodelGrants\b", worker_code):
            for method in CONVERGENCE_GRANT_TEARDOWN_METHODS:
                located = _ts_method_body(worker_code, method)
                if located is None:
                    findings.append(
                        Finding(
                            "PI011",
                            CONVERGENCE_WORKER,
                            1,
                            f"coding host teardown '{method}' not found while session model grants exist",
                            site=f"grant-teardown:{method}",
                        )
                    )
                    continue
                body, line_number = located
                if not _GRANT_RELEASE_RE.search(body):
                    findings.append(
                        Finding(
                            "PI011",
                            CONVERGENCE_WORKER,
                            line_number,
                            f"coding host teardown '{method}' does not release session model grants",
                            site=f"grant-teardown:{method}",
                        )
                    )
    return findings


def _convergence_signature(item: Finding) -> ConvergenceSignature:
    return (item.rule_id, item.path, item.site)


def partition_convergence_findings(
    findings: Sequence[Finding],
) -> tuple[list[Finding], list[Finding], list[ConvergenceSignature]]:
    """Multiset split of findings into expected baseline residuals and extras.

    Findings are matched against ``EXPECTED_CONVERGENCE_FINDINGS`` by the
    stable ``(rule_id, path, site)`` signature.  Occurrences beyond the
    recorded count are blocking (an extra violation in an already-listed
    file cannot hide as "known"), and baseline signatures whose findings
    fall short of the recorded count are returned as stale so a partially
    deleted cluster cannot silently shrink the baseline.
    """

    seen: Counter[ConvergenceSignature] = Counter()
    expected: list[Finding] = []
    unexpected: list[Finding] = []
    for item in findings:
        signature = _convergence_signature(item)
        seen[signature] += 1
        if seen[signature] <= EXPECTED_CONVERGENCE_FINDINGS.get(signature, 0):
            expected.append(item)
        else:
            unexpected.append(item)
    stale = sorted(
        signature
        for signature, count in EXPECTED_CONVERGENCE_FINDINGS.items()
        if seen[signature] < count
    )
    return expected, unexpected, stale


def scan_repository(root: str | Path) -> list[Finding]:
    root_path = _portable_path(root).resolve()
    findings: list[Finding] = []

    for relative, path in _existing(root_path, PYTHON_PI_ENTRYPOINTS):
        source = _read(path)
        for module, line_number in _python_imports(source, relative):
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
        for module, line_number in _python_imports(_read(path), relative):
            if _private_worker_module(module):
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
    renderer_closure, renderer_graph = _renderer_dependency_closure(root_path)
    for relative in renderer_closure:
        path = root_path / relative
        source = _read(path)
        _add_pattern_findings(
            findings,
            rule_id="PI004",
            relative=relative,
            source=source,
            patterns=renderer_patterns,
        )
        code = _strip_ts_comments_and_strings(source)
        event_source = re.search(r"\bnew\s+EventSource\s*\(", code)
        legacy_import = next(
            (
                imported
                for imported, target in renderer_graph.get(relative, [])
                if not imported.type_only
                and _legacy_renderer_target(target, imported.specifier)
            ),
            None,
        )
        if event_source or legacy_import:
            line_number = (
                _line(code, event_source.start())
                if event_source
                else legacy_import.line
            )
            findings.append(
                Finding(
                    "PI005",
                    relative,
                    line_number,
                    "Pi renderer dependency activates or imports the legacy SSE transport",
                )
            )
    _scan_renderer_compositions(root_path, renderer_closure, renderer_graph, findings)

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
            re.compile(
                r"\.\s*(?:loadExtensions|loadPackages|loadExecutableResources)\s*\("
            ),
            "Pi host enables executable resources or provider loaders",
        ),
    )
    provider_registration_pattern = (
        re.compile(r"\.\s*registerProvider\s*\("),
        "Pi host registers model providers outside the native grant module",
    )
    grant_hygiene_patterns = (
        (
            re.compile(r"['\"]node:fs['\"]"),
            "native model grant module must not touch the filesystem",
        ),
        (
            re.compile(r"\bconsole\.(?:log|error|warn|info|debug|trace)\s*\("),
            "native model grant module must not log",
        ),
        (
            re.compile(
                r"\b(?:writeFileSync|appendFileSync|createWriteStream|writeFile)\s*\("
            ),
            "native model grant module must not persist the grant",
        ),
    )
    native_grant_module = "electron/pi-runtime/native-model-runtime.ts"
    for path in host_paths:
        relative = _relative(root_path, path)
        if relative in PI_HOST_EXCLUDED:
            continue
        source = _read(path)
        code = _strip_ts_comments_and_strings(source)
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
            source=code,
            patterns=local_authority_patterns,
        )
        if relative == native_grant_module:
            # The single sanctioned provider registration seam (Task 16F):
            # data-form registerProvider from an in-memory Python grant. The
            # module itself is under stricter grant hygiene rules instead.
            # These scan the raw source: the forbidden tokens are imports and
            # log calls, which comment/string stripping would hide.
            _add_pattern_findings(
                findings,
                rule_id="PI007",
                relative=relative,
                source=source,
                patterns=grant_hygiene_patterns,
                stripped=False,
            )
        else:
            _add_pattern_findings(
                findings,
                rule_id="PI007",
                relative=relative,
                source=code,
                patterns=(provider_registration_pattern,),
            )
        for read_call in re.finditer(r"\breadFileSync\s*\(", code):
            argument = source[read_call.end() : read_call.end() + 300]
            literal = re.match(r"\s*(['\"])([^'\"]+)\1", argument)
            if literal and re.search(
                r"(?:^|[/\\])(?:auth|models)\.json$", literal.group(2)
            ):
                findings.append(
                    Finding(
                        "PI007",
                        relative,
                        _line(code, read_call.start()),
                        "Pi host reads Pi auth/model authority files",
                    )
                )
                break

    _scan_native_tool_factory_containment(root_path, findings)
    _scan_runtime_dependencies(root_path, findings)
    # Legacy rules keep exact-duplicate collapsing, but convergence findings
    # must preserve per-occurrence multiplicity: two violations of the same
    # site on the same line are two findings, otherwise they would collapse
    # into one and bypass the EXPECTED_CONVERGENCE_FINDINGS counts.
    merged = sorted(set(findings))
    merged.extend(scan_convergence_residuals(root_path))
    return sorted(merged)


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
            "Agent SSE removed; historical/rollback code is not a Pi production owner",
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


def _print_report(
    root: Path,
    *,
    expected: Sequence[Finding],
    unexpected: Sequence[Finding],
    stale: Sequence[ConvergenceSignature],
    blocking: Sequence[Finding],
) -> None:
    print(f"Pi SDK architecture inventory: {root}")
    for category, path, reason in architecture_inventory(root):
        print(f"INVENTORY {category}: {path} - {reason}")
    # Marks are per occurrence, not per signature: when a duplicate site
    # exceeds its baseline count, only the covered occurrence is labelled
    # expected and the extra one is visibly blocking.
    for item in expected:
        print(
            f"[{item.rule_id}] {item.path}:{item.line} - {item.reason}"
            " [expected Phase A residual - Phase B deletion candidate]"
        )
    for item in unexpected:
        print(
            f"[{item.rule_id}] {item.path}:{item.line} - {item.reason}"
            " [blocking: beyond the Phase A baseline]"
        )
    for rule_id, path, site in stale:
        print(
            f"STALE {rule_id} {path} ({site}) - expected residual no longer reproduces; "
            "prune EXPECTED_CONVERGENCE_FINDINGS"
        )
    if blocking:
        print(f"RESULT blocked: {len(blocking)} blocking finding(s)")
    else:
        print(
            f"RESULT pass: 0 blocking findings ({len(expected)} expected Phase A residual(s))"
        )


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
    parser.add_argument(
        "--audit",
        action="store_true",
        help=(
            "treat the expected Phase A convergence residuals as blocking findings "
            "(explicit red-light audit; the standard CI run stays green)"
        ),
    )
    args = parser.parse_args(argv)
    try:
        root = find_repository_root(args.root or Path(__file__))
    except FileNotFoundError as exc:
        print(f"[PI000] <root>:1 - {exc}", file=sys.stderr)
        return 2
    findings = scan_repository(root)
    expected, unexpected, stale = partition_convergence_findings(findings)
    blocking = list(unexpected)
    if args.audit:
        blocking = blocking + expected
    _print_report(
        root,
        expected=expected,
        unexpected=unexpected,
        stale=stale,
        blocking=blocking,
    )
    return 0 if args.report_only or not blocking else 1


if __name__ == "__main__":
    raise SystemExit(main())
