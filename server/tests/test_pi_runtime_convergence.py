"""Phase A red-light inventory for the Pi Agent Runtime Convergence.

Baseline: ``codex/agent-coding-workbench@5d53425`` (Task 17 / Coding Workbench
accepted).  This module freezes the runtime convergence boundaries with two
assertion families:

* Target-state assertions for the residual clusters Phase B must delete or
  repair: the legacy core turn host, the Python model-broker execution chain,
  the incomplete session model-grant teardown, and the unreachable legacy
  global-stream reducer semantics.  These intentionally FAIL on the Phase A
  baseline.  They are the executable convergence inventory — do not xfail,
  skip, weaken, or invert them just to make a branch green.
* Boundary assertions for cutover facts that already hold and must keep
  holding: no Agent SSE production path, ``agent.client.v2`` as the single
  public Agent realtime transport, Training/Evaluation SSE retained outside
  the cutover, no DeepAgents fallback behind the Pi runtime, no Node-side
  provider credentials from the environment, and the reserved private
  ``agent.pi.runtime.v1`` model.* frame decoders still recorded in the
  protocol (retained on purpose; only producers/dispatchers are residual).

All checks inspect scoped production import/call closures over an enumerated
module inventory (AST for Python imports, precise tokens for TypeScript) —
never repo-wide free-text greps.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from scripts.check_pi_sdk_architecture import find_repository_root

WORKER_MODULE = "electron/pi-runtime/worker.ts"
TURN_HOST_MODULE = "electron/pi-runtime/turn-host.ts"
CODING_HOST_MODULE = "electron/pi-runtime/coding-agent-host.ts"
SESSION_RUNNER_MODULE = "electron/pi-runtime/session-runner.ts"
PLATFORM_MODEL_RUNTIME_MODULE = "electron/pi-runtime/platform-model-runtime.ts"
SDK_PROBE_MODULE = "electron/pi-runtime/sdk-probe.ts"
PROTOCOL_TS_MODULE = "electron/pi-runtime/protocol.ts"
MODEL_BROKER_MODULE = "server/agent_runtime/model_broker.py"
WEBSOCKET_MODULE = "server/agent_runtime/websocket.py"
PI_PROVIDER_MODULE = "server/agent_runtime/pi_provider.py"
PROTOCOL_PY_MODULE = "server/agent_runtime/protocol.py"
GOLDEN_FIXTURE = "server/agent_runtime/fixtures/agent.pi.runtime.v1.golden.json"
AGENT_CLIENT_API = "server/api/agent_client.py"
AGENT_SESSIONS_API = "server/api/agent_sessions.py"
AGENT_TERMINALS_API = "server/api/agent_terminals.py"
TRAINING_API = "server/api/training.py"
EVALUATION_API = "server/api/evaluation.py"
CLIENT_SERVICES_API = "client/src/services/api.ts"
CLIENT_TRANSPORT_MODULE = "client/src/agent/transport/piClientTransport.ts"
AGENT_RUNTIME_REDUCER = "client/src/agent/runtime/agentRuntime.ts"
LEGACY_AGENT_STREAM_MODULE = "client/src/utils/agentSessionStream.ts"

# Non-production harnesses inside electron/pi-runtime: the SDK boundary probe
# is a dev/test gate (excluded from the packaged app by package.json "files").
NON_PRODUCTION_HOST_MODULES = frozenset({SDK_PROBE_MODULE})

RESERVED_MODEL_FRAME_TYPES = (
    "model.grant",
    "model.delta",
    "model.completion",
    "model.error",
    "model.sample",
)

_TS_FROM_IMPORT_RE = re.compile(
    r"\bimport\s+(?P<clause>[^;]*?)\s+from\s+['\"](?P<spec>[^'\"]+)['\"]",
    re.DOTALL,
)
_ENV_ACCESS_RE = re.compile(r"\bprocess\.env(?:\.(?P<key>[A-Za-z_][A-Za-z0-9_]*))?")
_SANCTIONED_ENV_PREFIXES = ("PI_RUNTIME_", "PI_SESSION_")


def _root() -> Path:
    return find_repository_root(Path(__file__))


def _read(root: Path, relative: str) -> str:
    return (root / relative).read_text(encoding="utf-8")


def _exists(root: Path, relative: str) -> bool:
    return (root / relative).is_file()


def _strip_ts_comments(source: str) -> str:
    def _blank(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    return re.sub(r"//[^\n]*|/\*.*?\*/", _blank, source, flags=re.DOTALL)


def _line_of(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def _clause_is_type_only(clause: str) -> bool:
    clause = clause.strip()
    if clause.startswith("type "):
        return True
    named = re.search(r"\{(.*?)\}", clause, re.DOTALL)
    if not named:
        return False
    items = [item.strip() for item in named.group(1).split(",") if item.strip()]
    return bool(items) and all(item.startswith("type ") for item in items)


def _production_host_modules(root: Path) -> list[str]:
    modules: list[str] = []
    for path in sorted((root / "electron/pi-runtime").glob("*.ts")):
        relative = path.relative_to(root).as_posix()
        if relative.endswith(".d.ts") or relative in NON_PRODUCTION_HOST_MODULES:
            continue
        modules.append(relative)
    return modules


def _value_importers(root: Path, module_stem: str) -> list[tuple[str, int]]:
    """Production pi-runtime modules with a runtime (non type-only) import."""

    spec_target = re.compile(rf"(?:^|[./]){re.escape(module_stem)}$")
    importers: list[tuple[str, int]] = []
    for relative in _production_host_modules(root):
        if relative.endswith(f"/{module_stem}.ts"):
            continue
        code = _strip_ts_comments(_read(root, relative))
        for match in _TS_FROM_IMPORT_RE.finditer(code):
            if not spec_target.search(match.group("spec")):
                continue
            if _clause_is_type_only(match.group("clause")):
                continue
            importers.append((relative, _line_of(code, match.start())))
    return importers


def _python_import_modules(root: Path, relative: str) -> list[str]:
    tree = ast.parse(_read(root, relative))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def _ts_method_body(source: str, name: str) -> str | None:
    """Slice one TypeScript method body by paren/brace matching."""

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
        depth = 0
        cursor = brace
        while cursor < len(source):
            char = source[cursor]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    break
            cursor += 1
        return source[brace : cursor + 1]
    return None


def _agent_renderer_sources(root: Path) -> list[tuple[str, str]]:
    sources: list[tuple[str, str]] = []
    for path in sorted((root / "client/src/agent").rglob("*")):
        if not path.is_file() or path.suffix not in {".ts", ".tsx"}:
            continue
        relative = path.relative_to(root).as_posix()
        if re.search(r"\.(?:test|spec|stories)\.", relative):
            continue
        sources.append((relative, _strip_ts_comments(path.read_text(encoding="utf-8"))))
    return sources


# ---------------------------------------------------------------------------
# Phase B deletion targets — expected RED on the Phase A baseline.
# ---------------------------------------------------------------------------


def test_pi_worker_has_no_legacy_core_turn_host() -> None:
    root = _root()
    residuals: list[str] = []

    if _exists(root, TURN_HOST_MODULE):
        residuals.append(f"- {TURN_HOST_MODULE} still exists")

    for relative, line in _value_importers(root, "turn-host"):
        residuals.append(f"- {relative}:{line} value-imports the legacy core turn host")

    worker_code = _strip_ts_comments(_read(root, WORKER_MODULE))
    for token in (
        "PiTurnHost",
        "activeTurnHost",
        "createCoreTurnHost",
        "closeActiveTurnHost",
    ):
        if re.search(rf"\b{token}\b", worker_code):
            residuals.append(f"- {WORKER_MODULE} still references {token}")

    assert not residuals, (
        "Legacy core turn host is still present (expected red — Phase B deletes it).\n"
        "worker.sessionHostFromEnvironment() only ever returns 'coding-agent' (it rejects "
        "'core' and unknown hosts), so the activeTurnHost/createCoreTurnHost branch in "
        "handleInboundFrame and electron/pi-runtime/turn-host.ts are unreachable rollback "
        "residue:\n" + "\n".join(residuals)
    )


def test_pi_runtime_has_no_model_broker_execution_chain() -> None:
    root = _root()
    residuals: list[str] = []

    if _exists(root, MODEL_BROKER_MODULE):
        residuals.append(
            f"- {MODEL_BROKER_MODULE} still exists (Python-side broker producer)"
        )

    for path in sorted((root / "server/agent_runtime").glob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative == MODEL_BROKER_MODULE:
            continue
        importing = [
            module
            for module in _python_import_modules(root, relative)
            if module == "model_broker" or module.endswith(".model_broker")
        ]
        if importing:
            residuals.append(
                f"- {relative} imports the model broker: {', '.join(importing)}"
            )

    websocket_code = _read(root, WEBSOCKET_MODULE)
    for token, role in (
        ("ModelBroker(", "construction"),
        ("handle_model_sample(", "model.sample dispatcher"),
        ("pi_model_broker", "app.state broker wiring"),
    ):
        if token in websocket_code:
            residuals.append(
                f"- {WEBSOCKET_MODULE} still contains the broker {role}: {token}"
            )

    if re.search(r"\b_model_broker\b", _read(root, PI_PROVIDER_MODULE)):
        residuals.append(
            f"- {PI_PROVIDER_MODULE} still wires the injected broker (_model_broker)"
        )

    if _exists(root, SESSION_RUNNER_MODULE):
        residuals.append(
            f"- {SESSION_RUNNER_MODULE} still exists (Node-side model.sample producer)"
        )
    for relative, line in _value_importers(root, "session-runner"):
        residuals.append(f"- {relative}:{line} value-imports the model.sample producer")

    assert not residuals, (
        "Python-authoritative model broker execution chain is still present (expected red — "
        "Phase B deletes the producer/dispatcher chain; the reserved model.* frame decoders in "
        f"{PROTOCOL_PY_MODULE}/{PROTOCOL_TS_MODULE} and the golden fixture stay until a protocol "
        "version decision removes them):\n" + "\n".join(residuals)
    )


def test_coding_host_teardown_clears_session_model_grant() -> None:
    root = _root()
    worker_code = _strip_ts_comments(_read(root, WORKER_MODULE))
    body = _ts_method_body(worker_code, "removeCodingHost")
    assert (
        body is not None
    ), f"{WORKER_MODULE} no longer defines removeCodingHost — update the inventory"
    assert re.search(r"\bmodelGrants\s*\.\s*(?:delete|clear)\s*\(", body), (
        f"{WORKER_MODULE} removeCodingHost() tears down the CodingAgentHost and clears "
        "activeCodingSessionId but never releases the session's model grant "
        "(modelGrants.delete). Grants set by the model.grant frame survive host teardown on "
        "the turn-start/restore failure paths."
    )


def test_all_coding_hosts_teardown_clears_all_model_grants() -> None:
    root = _root()
    worker_code = _strip_ts_comments(_read(root, WORKER_MODULE))
    body = _ts_method_body(worker_code, "closeAllCodingHosts")
    assert (
        body is not None
    ), f"{WORKER_MODULE} no longer defines closeAllCodingHosts — update the inventory"
    assert re.search(r"\bmodelGrants\s*\.\s*(?:delete|clear)\s*\(", body), (
        f"{WORKER_MODULE} closeAllCodingHosts() clears the codingHosts map on worker close and "
        "on every WebSocket disconnect/reconnect path but never clears modelGrants. Stale "
        "in-memory grants outlive their sessions across reconnects."
    )


def test_agent_runtime_reducer_has_no_unreachable_global_stream_semantics() -> None:
    root = _root()
    reducer_code = _read(root, AGENT_RUNTIME_REDUCER)
    residuals = [
        token
        for token in (
            "global_stream_event",
            "global_connection_changed",
            "globalConnection",
        )
        if token in reducer_code
    ]
    assert not residuals, (
        "client/src/agent/runtime/agentRuntime.ts still carries the unreachable legacy "
        "global SSE semantics (expected red — Phase B removes it). Production only imports "
        "the RecentAgentSession type from this module; the Pi Workbench state lives in "
        "piWorkbenchRuntime.ts, and no production dispatcher ever emits these actions, so "
        "the reducer semantics (and the AgentSessionRail.tsx reads of the forever-idle "
        f"globalConnection/unreadSessionIds fields) are frozen dead state: {residuals}"
    )


# ---------------------------------------------------------------------------
# Completed cutover boundaries — expected GREEN on the Phase A baseline.
# ---------------------------------------------------------------------------


def test_agent_runtime_has_no_legacy_sse_production_path() -> None:
    root = _root()
    residuals: list[str] = []

    if _exists(root, LEGACY_AGENT_STREAM_MODULE):
        residuals.append(
            f"- legacy client SSE connector {LEGACY_AGENT_STREAM_MODULE} exists"
        )

    for relative, code in _agent_renderer_sources(root):
        if re.search(r"\bnew\s+EventSource\s*\(", code):
            residuals.append(f"- {relative} constructs an EventSource")

    for relative in (
        AGENT_SESSIONS_API,
        AGENT_CLIENT_API,
        *(
            path.relative_to(root).as_posix()
            for path in sorted((root / "server/agent_runtime").glob("*.py"))
        ),
    ):
        source = _read(root, relative)
        if "text/event-stream" in source or "StreamingResponse" in source:
            residuals.append(f"- {relative} still serves an SSE response")

    assert not residuals, (
        "Agent legacy SSE production path must stay deleted (already completed in Task 17; "
        "do not plan or reintroduce it):\n" + "\n".join(residuals)
    )


def test_training_and_evaluation_sse_are_outside_agent_cutover() -> None:
    root = _root()
    training_source = _read(root, TRAINING_API)
    evaluation_source = _read(root, EVALUATION_API)
    client_source = _read(root, CLIENT_SERVICES_API)

    assert (
        "text/event-stream" in training_source
    ), f"{TRAINING_API} must keep its SSE streaming endpoints"
    for route in ("/progress/stream", "/v2/events/stream", "/logs/stream/"):
        assert (
            route in training_source
        ), f"{TRAINING_API} must keep the {route} endpoint"
    assert (
        "text/event-stream" in evaluation_source
    ), f"{EVALUATION_API} must keep its evaluation run stream"
    assert re.search(
        r"\bnew\s+EventSource\s*\(", client_source
    ), f"{CLIENT_SERVICES_API} must keep the training/evaluation EventSource consumers"
    for route in (
        "/training/progress/stream",
        "/training/logs/stream/",
        "/training/v2/events/stream",
    ):
        assert (
            route in client_source
        ), f"{CLIENT_SERVICES_API} must keep the {route} consumer"


def test_pi_build_has_no_deepagents_fallback() -> None:
    root = _root()
    forbidden = ("langgraph", "deepagents", "runtime_factory", "deepagents_runtime")
    for relative in (PI_PROVIDER_MODULE, WEBSOCKET_MODULE):
        hits = [
            module
            for module in _python_import_modules(root, relative)
            if module.split(".")[0] in forbidden
        ]
        assert (
            not hits
        ), f"{relative} must not fall back to the DeepAgents runtime (found imports: {hits})"

    provider_source = _read(root, PI_PROVIDER_MODULE)
    hosts = re.search(
        r"_PI_SESSION_HOSTS\s*=\s*frozenset\(\{(?P<body>[^}]*)\}\)", provider_source
    )
    assert (
        hosts is not None
    ), f"{PI_PROVIDER_MODULE} must keep the explicit session host allowlist"
    allowed = set(re.findall(r"[\"']([^\"']+)[\"']", hosts.group("body")))
    assert allowed == {
        "coding-agent"
    }, f"Pi Build session host selection must stay fail-closed on coding-agent (got {sorted(allowed)})"


def test_pi_worker_has_no_provider_credentials_from_environment() -> None:
    root = _root()
    violations: list[str] = []
    for relative in _production_host_modules(root):
        code = _strip_ts_comments(_read(root, relative))
        for match in _ENV_ACCESS_RE.finditer(code):
            key = match.group("key")
            if key and not key.startswith(_SANCTIONED_ENV_PREFIXES):
                violations.append(
                    f"- {relative}:{_line_of(code, match.start())} reads process.env.{key}"
                )

    assert not violations, (
        "Node Pi runtime modules must not read provider credentials from the environment "
        "(only PI_RUNTIME_*/PI_SESSION_HOST* are sanctioned):\n" + "\n".join(violations)
    )
    worker_code = _strip_ts_comments(_read(root, WORKER_MODULE))
    assert re.search(r"\bassertMinimalEnvironment\s*\(\s*\)", worker_code), (
        f"{WORKER_MODULE} must keep the assertMinimalEnvironment() startup guard that rejects "
        "provider-credential-shaped environment variables"
    )


def test_agent_has_exactly_one_public_realtime_transport() -> None:
    root = _root()
    client_api = _read(root, AGENT_CLIENT_API)
    assert (
        'prefix="/agent-client"' in client_api
    ), f"{AGENT_CLIENT_API} must stay the single public agent.client.v2 router"
    assert re.search(
        r"@router\.websocket\(\"/ws\"\)", client_api
    ), f"{AGENT_CLIENT_API} must keep the agent.client.v2 WebSocket endpoint"
    assert (
        "websocket_path" in client_api
    ), f"{AGENT_CLIENT_API} must keep issuing the one-time ticket websocket_path handshake"

    agent_session_api = _read(root, AGENT_SESSIONS_API)
    assert (
        "@router.websocket" not in agent_session_api
        and "@app.websocket" not in agent_session_api
    ), f"{AGENT_SESSIONS_API} must not grow a second public Agent WebSocket route"

    websocket_constructors = {
        relative
        for relative, code in _agent_renderer_sources(root)
        if re.search(r"\bnew\s+WebSocket\s*\(", code)
    }
    sanctioned = {
        CLIENT_TRANSPORT_MODULE,
        "client/src/agent/components/AgentTerminalPanel.tsx",
    }
    assert websocket_constructors <= sanctioned, (
        "client/src/agent must not grow new realtime transports beyond the agent.client.v2 "
        f"transport and the terminal I/O panel: unexpected {sorted(websocket_constructors - sanctioned)}"
    )
    assert (
        CLIENT_TRANSPORT_MODULE in websocket_constructors
    ), f"{CLIENT_TRANSPORT_MODULE} must remain the agent.client.v2 WebSocket owner"

    event_sources = [
        relative
        for relative, code in _agent_renderer_sources(root)
        if re.search(r"\bnew\s+EventSource\s*\(", code)
    ]
    assert (
        not event_sources
    ), f"Agent renderer must not use EventSource: {event_sources}"


def test_private_v1_reserved_model_frame_decoders_are_retained() -> None:
    root = _root()
    protocol_python = _read(root, PROTOCOL_PY_MODULE)
    protocol_typescript = _strip_ts_comments(_read(root, PROTOCOL_TS_MODULE))
    for frame_type in RESERVED_MODEL_FRAME_TYPES:
        assert (
            f'"{frame_type}"' in protocol_python
        ), f"{PROTOCOL_PY_MODULE} must keep the reserved {frame_type} frame definition"
        assert (
            f'"{frame_type}"' in protocol_typescript
        ), f"{PROTOCOL_TS_MODULE} must keep the reserved {frame_type} frame definition"
    assert _exists(root, GOLDEN_FIXTURE) and '"model.sample"' in _read(
        root, GOLDEN_FIXTURE
    ), f"{GOLDEN_FIXTURE} must keep recording the reserved model.* frames"
