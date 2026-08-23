from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.check_pi_sdk_architecture import (
    EXPECTED_CONVERGENCE_FINDINGS,
    find_repository_root,
    main,
    partition_convergence_findings,
    scan_repository,
)

PINNED_VERSION = "0.83.0"


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {
                    "@earendil-works/pi-coding-agent": PINNED_VERSION,
                    "@earendil-works/pi-agent-core": PINNED_VERSION,
                    "@earendil-works/pi-ai": PINNED_VERSION,
                }
            }
        ),
        encoding="utf-8",
    )
    (root / "package-lock.json").write_text(
        json.dumps(
            {
                "packages": {
                    "": {
                        "dependencies": {
                            "@earendil-works/pi-coding-agent": PINNED_VERSION,
                            "@earendil-works/pi-agent-core": PINNED_VERSION,
                            "@earendil-works/pi-ai": PINNED_VERSION,
                        }
                    },
                    "node_modules/@earendil-works/pi-coding-agent": {
                        "version": PINNED_VERSION
                    },
                    "node_modules/@earendil-works/pi-agent-core": {
                        "version": PINNED_VERSION
                    },
                    "node_modules/@earendil-works/pi-ai": {"version": PINNED_VERSION},
                }
            }
        ),
        encoding="utf-8",
    )
    return root


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _ids(root: Path) -> list[str]:
    return [finding.rule_id for finding in scan_repository(root)]


@pytest.mark.parametrize(
    "module", ["agent_session.deepagents_runtime", "langgraph.graph"]
)
def test_blocks_deepagents_and_langgraph_in_production_pi_entrypoints(
    tmp_path: Path, module: str
) -> None:
    root = _repo(tmp_path)
    _write(root, "server/agent_runtime/pi_provider.py", f"from {module} import Host\n")

    assert "PI001" in _ids(root)


def test_blocks_legacy_control_plane_activation_in_pi_entrypoints(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/coding-agent-host.ts",
        "activateWorkUnit(); startAsyncSubagent();\n",
    )

    assert "PI002" in _ids(root)


@pytest.mark.parametrize(
    ("relative", "source"),
    [
        (
            "server/api/agent_client.py",
            "from agent_runtime.websocket import register_runtime_routes\n",
        ),
        (
            "server/api/agent_client.py",
            "from agent_runtime import websocket\n",
        ),
        (
            "server/api/agent_client.py",
            "from agent_runtime import protocol\n",
        ),
        (
            "server/agent_runtime/client_gateway.py",
            "from . import websocket\n",
        ),
        (
            "server/agent_runtime/client_gateway.py",
            "from .protocol import RuntimeFrame\n",
        ),
    ],
)
def test_blocks_public_client_importing_private_worker_boundary(
    tmp_path: Path, relative: str, source: str
) -> None:
    root = _repo(tmp_path)
    _write(root, relative, source)

    assert "PI003" in _ids(root)


@pytest.mark.parametrize("name", ["runtimeToken", "ticketDigest", "providerSecret"])
def test_blocks_renderer_private_authority_identifiers(
    tmp_path: Path, name: str
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/transport/piClientTransport.ts",
        f"const {name} = payload.value;\n",
    )

    assert "PI004" in _ids(root)


def test_blocks_websocket_to_sse_fallback(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/transport/piClientTransport.ts",
        "const fallback = new EventSource('/agent-sessions/events/stream');\n",
    )

    assert "PI005" in _ids(root)


def test_allows_route_with_pi_and_legacy_in_separate_conditional_branches(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/workbench/AgentWorkbenchRoute.tsx",
        "import PiAgentWorkbench from './PiAgentWorkbench';\n"
        "import AgentWorkbenchPage from './AgentWorkbenchPage';\n"
        "export default function Route({ isPiBuild }) {\n"
        "  return isPiBuild ? <PiAgentWorkbench /> : <AgentWorkbenchPage />;\n"
        "}\n",
    )
    _write(
        root,
        "client/src/agent/workbench/PiAgentWorkbench.tsx",
        "import { usePiWorkbench } from '../runtime/usePiWorkbench';\n"
        "export default function PiAgentWorkbench() { usePiWorkbench(); return <main />; }\n",
    )
    _write(
        root,
        "client/src/agent/workbench/AgentWorkbenchPage.tsx",
        "import { connectAgentSessionStream } from '../transport/agentTransport';\n"
        "export default function AgentWorkbenchPage() { return <main />; }\n",
    )

    assert "PI006" not in _ids(root)


def test_blocks_pi_and_legacy_owners_mounted_in_same_composition(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/workbench/AgentWorkbenchRoute.tsx",
        "import PiAgentWorkbench from './PiAgentWorkbench';\n"
        "import LegacyOwner from './LegacyOwner';\n"
        "export default function Route() {\n"
        "  return <><PiAgentWorkbench /><LegacyOwner /></>;\n"
        "}\n",
    )
    _write(
        root,
        "client/src/agent/workbench/PiAgentWorkbench.tsx",
        "import { usePiWorkbench } from '../runtime/usePiWorkbench';\n"
        "export default function PiAgentWorkbench() { return <main />; }\n",
    )
    _write(
        root,
        "client/src/agent/workbench/LegacyOwner.tsx",
        "import { connectAgentSessionStream } from '../transport/agentTransport';\n"
        "export default function LegacyOwner() { return <main />; }\n",
    )

    assert "PI006" in _ids(root)


def test_renderer_dependency_closure_blocks_new_pi_component_sse_fallback(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/workbench/AgentWorkbenchRoute.tsx",
        "import PiAgentWorkbench from './PiAgentWorkbench';\n"
        "export default function Route() { return <PiAgentWorkbench />; }\n",
    )
    _write(
        root,
        "client/src/agent/workbench/PiAgentWorkbench.tsx",
        "import { connectAgentSessionStream } from '../transport/agentTransport';\n"
        "export default function PiAgentWorkbench() { return <main />; }\n",
    )

    findings = scan_repository(root)

    assert any(
        item.rule_id == "PI005"
        and item.path == "client/src/agent/workbench/PiAgentWorkbench.tsx"
        for item in findings
    )


def test_renderer_dependency_closure_ignores_named_type_only_legacy_import(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/workbench/AgentWorkbenchRoute.tsx",
        "import PiAgentWorkbench from './PiAgentWorkbench';\n"
        "export default function Route() { return <PiAgentWorkbench />; }\n",
    )
    _write(
        root,
        "client/src/agent/workbench/PiAgentWorkbench.tsx",
        "import { type AgentTransport } from '../transport/agentTransport';\n"
        "import { usePiWorkbench } from '../runtime/usePiWorkbench';\n"
        "export default function PiAgentWorkbench() { return <main />; }\n",
    )

    assert "PI005" not in _ids(root)


def test_renderer_dependency_closure_blocks_new_adapter_private_authority(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/workbench/AgentWorkbenchRoute.tsx",
        "import PiAgentWorkbench from './PiAgentWorkbench';\n"
        "export default function Route() { return <PiAgentWorkbench />; }\n",
    )
    _write(
        root,
        "client/src/agent/workbench/PiAgentWorkbench.tsx",
        "import { readPrivateState } from '../runtime/piPrivateAdapter';\n"
        "export default function PiAgentWorkbench() { readPrivateState(); return <main />; }\n",
    )
    _write(
        root,
        "client/src/agent/runtime/piPrivateAdapter.ts",
        "export const readPrivateState = () => payload.runtimeToken;\n",
    )

    findings = scan_repository(root)

    assert any(
        item.rule_id == "PI004"
        and item.path == "client/src/agent/runtime/piPrivateAdapter.ts"
        for item in findings
    )


@pytest.mark.parametrize(
    "source",
    [
        "const ops = createLocalBashOperations();\n",
        "const sessions = SessionManager.create('/tmp/session.jsonl');\n",
        "const auth = readFileSync('auth.json');\n",
        "resourceLoader.loadExtensions();\n",
    ],
)
def test_blocks_direct_local_or_executable_pi_authority(
    tmp_path: Path, source: str
) -> None:
    root = _repo(tmp_path)
    _write(root, "electron/pi-runtime/coding-agent-host.ts", source)

    assert "PI007" in _ids(root)


def test_blocks_unpinned_or_mismatched_sdk_versions(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    package["dependencies"]["@earendil-works/pi-coding-agent"] = "^0.83.0"
    (root / "package.json").write_text(json.dumps(package), encoding="utf-8")

    assert "PI008" in _ids(root)


def test_dormant_rollback_tests_and_docs_are_classified_not_blocked(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/transport/agentTransport.ts",
        "new EventSource('/legacy');\n",
    )
    _write(
        root, "server/tests/test_legacy.py", "from langgraph.graph import StateGraph\n"
    )
    _write(root, "docs/rollback.md", "runtimeToken providerSecret\n")

    assert scan_repository(root) == []


def test_fail_closed_adapter_method_definitions_are_not_activation(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/platform-model-runtime.ts",
        "class ModelAdapter { registerProvider(): never { throw new Error('disabled'); } }\n",
    )

    assert scan_repository(root) == []


def test_pi_host_comments_and_explanatory_strings_do_not_activate_pi_authority(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/platform-model-runtime.ts",
        "// readFileSync('auth.json') and resourceLoader.loadExtensions() stay disabled\n"
        "const explanation = \"readFileSync('auth.json')\";\n"
        "class Adapter { loadExtensions(): never { throw new Error('disabled'); } }\n",
    )

    assert scan_repository(root) == []


@pytest.mark.parametrize(
    "source",
    [
        "const auth = readFileSync('auth.json');\n",
        "resourceLoader.loadExtensions();\n",
    ],
)
def test_pi_host_real_sensitive_file_and_loader_calls_remain_blocked(
    tmp_path: Path, source: str
) -> None:
    root = _repo(tmp_path)
    _write(root, "electron/pi-runtime/platform-resource-loader.ts", source)

    assert "PI007" in _ids(root)


@pytest.mark.parametrize(
    "source",
    [
        "runtime.registerProvider('acme', config);\n",
    ],
)
def test_blocks_provider_registration_outside_the_native_grant_module(
    tmp_path: Path, source: str
) -> None:
    root = _repo(tmp_path)
    _write(root, "electron/pi-runtime/coding-agent-host.ts", source)

    assert "PI007" in _ids(root)


def test_allows_data_form_provider_registration_only_in_native_grant_module(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/native-model-runtime.ts",
        "runtime.registerProvider(grant.providerId, { baseUrl: grant.baseUrl, apiKey: grant.apiKey });\n",
    )

    assert scan_repository(root) == []


@pytest.mark.parametrize(
    "source",
    [
        "console.error('grant', grant.apiKey);\n",
        "writeFileSync('grant.json', JSON.stringify(grant));\n",
        "import { readFile } from 'node:fs';\n",
    ],
)
def test_native_grant_module_never_logs_or_persists_the_grant(
    tmp_path: Path, source: str
) -> None:
    root = _repo(tmp_path)
    _write(root, "electron/pi-runtime/native-model-runtime.ts", source)

    assert "PI007" in _ids(root)


def test_root_discovery_uses_markers_and_accepts_windows_style_start(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    nested = root / "outside" / "nested"
    nested.mkdir(parents=True)

    assert find_repository_root(str(nested).replace("/", "\\")) == root.resolve()


def test_findings_have_deterministic_rule_and_path_order(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/pi_provider.py",
        "from langgraph.graph import StateGraph\n",
    )
    _write(
        root,
        "client/src/agent/transport/piClientTransport.ts",
        "const runtimeToken = value;\n",
    )

    first = [(item.rule_id, item.path) for item in scan_repository(root)]
    second = [(item.rule_id, item.path) for item in scan_repository(root)]

    assert first == second == sorted(first)


# --- Pi runtime convergence rules (PI009–PI011, Phase A baseline) ----------


def test_blocks_core_turn_host_module_existence(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, "electron/pi-runtime/turn-host.ts", "export class PiTurnHost {}\n")

    findings = scan_repository(root)

    assert any(
        item.rule_id == "PI009" and item.path == "electron/pi-runtime/turn-host.ts"
        for item in findings
    )


def test_blocks_new_core_turn_host_importers(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/new-host.ts",
        "import { PiTurnHost } from './turn-host';\n",
    )

    findings = scan_repository(root)

    assert any(
        item.rule_id == "PI009" and item.path == "electron/pi-runtime/new-host.ts"
        for item in findings
    )


def test_type_only_turn_host_import_is_not_a_runtime_closure(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/coding-agent-host.ts",
        "import type { AdapterFacts } from './turn-host';\nexport const x = 1;\n",
    )

    assert not [item for item in scan_repository(root) if item.rule_id == "PI009"]


def test_blocks_model_broker_execution_chain(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, "server/agent_runtime/model_broker.py", "class ModelBroker: ...\n")
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "from .model_broker import ModelBroker\n",
    )
    _write(root, "server/agent_runtime/pi_provider.py", "self._model_broker = broker\n")
    _write(
        root,
        "electron/pi-runtime/session-runner.ts",
        "export class PiSessionRunner {}\n",
    )
    _write(
        root,
        "electron/pi-runtime/coding-agent-host.ts",
        "import { createPiSessionRunner } from './session-runner';\n",
    )

    pairs = {(item.rule_id, item.path) for item in scan_repository(root)}

    assert ("PI010", "server/agent_runtime/model_broker.py") in pairs
    assert ("PI010", "server/agent_runtime/websocket.py") in pairs
    assert ("PI010", "server/agent_runtime/pi_provider.py") in pairs
    assert ("PI010", "electron/pi-runtime/session-runner.ts") in pairs
    assert ("PI010", "electron/pi-runtime/coding-agent-host.ts") in pairs


def test_reserved_protocol_decoders_are_not_broker_producers(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/protocol.ts",
        'export const FRAME_TYPES = ["model.grant", "model.delta", "model.completion"];\n',
    )
    _write(
        root,
        "server/agent_runtime/protocol.py",
        "MODEL_SAMPLE = 'model.sample'\n",
    )

    assert not [item for item in scan_repository(root) if item.rule_id == "PI010"]


def test_grant_teardown_rule_blocks_incomplete_release(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/worker.ts",
        "private readonly modelGrants = new Map();\n"
        "private removeCodingHost(id) { this.codingHosts.delete(id); }\n"
        "private closeAllCodingHosts() { this.codingHosts.clear(); }\n",
    )

    findings = scan_repository(root)

    assert [item for item in findings if item.rule_id == "PI011"]


def test_grant_teardown_rule_passes_complete_release(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/worker.ts",
        "private readonly modelGrants = new Map();\n"
        "private removeCodingHost(id) { this.codingHosts.delete(id); this.modelGrants.delete(id); }\n"
        "private closeAllCodingHosts() { this.codingHosts.clear(); this.modelGrants.clear(); }\n",
    )

    assert not [item for item in scan_repository(root) if item.rule_id == "PI011"]


def test_worker_without_grant_map_is_outside_the_teardown_rule(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/worker.ts",
        "private removeCodingHost(id) { this.codingHosts.delete(id); }\n",
    )

    assert not [item for item in scan_repository(root) if item.rule_id == "PI011"]


def test_reintroduced_broker_and_core_host_findings_block(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "from .model_broker import ModelBroker\n",
    )
    _write(
        root,
        "electron/pi-runtime/new-host.ts",
        "import { PiTurnHost } from './turn-host';\n",
    )

    findings = scan_repository(root)
    expected, unexpected, stale = partition_convergence_findings(findings)

    # Phase B emptied the baseline: every reintroduced residual blocks.
    assert expected == []
    assert stale == []
    assert any(
        item.rule_id == "PI010" and item.path == "server/agent_runtime/websocket.py"
        for item in unexpected
    )
    assert any(item.path == "electron/pi-runtime/new-host.ts" for item in unexpected)


def test_duplicate_broker_import_yields_two_blocking_findings(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "from .model_broker import ModelBroker\n"
        "from agent_runtime.model_broker import ModelBroker as BrokerAgain\n",
    )

    findings = scan_repository(root)
    expected, unexpected, stale = partition_convergence_findings(findings)

    assert len([item for item in findings if item.site == "broker-import"]) == 2
    assert expected == []
    assert len([item for item in unexpected if item.site == "broker-import"]) == 2
    assert stale == []


def test_partial_broker_chain_still_blocks_per_finding(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "from .model_broker import ModelBroker\n"
        "async def relay(frame):\n"
        "    await broker.handle_model_sample(frame)\n",
    )

    findings = scan_repository(root)
    expected, unexpected, stale = partition_convergence_findings(findings)

    assert expected == []
    assert stale == []
    assert {item.site for item in unexpected} == {"broker-import", "broker-dispatch"}


def test_expected_baseline_is_empty_after_phase_b() -> None:
    # B1 fixed grant teardown, B2 removed the core host, B3 removed the
    # broker chain: no convergence finding may be pre-expected any more.
    assert not EXPECTED_CONVERGENCE_FINDINGS


def test_real_repository_convergence_baseline_is_fully_closed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = find_repository_root(Path(__file__))
    findings = scan_repository(root)
    expected, unexpected, stale = partition_convergence_findings(findings)

    assert len(expected) == 0
    assert unexpected == []
    assert stale == []
    assert main(["--root", str(root)]) == 0
    assert main(["--root", str(root), "--audit"]) == 0
    report = capsys.readouterr().out
    assert "RESULT pass: 0 blocking findings (0 expected Phase A residual(s))" in report


def test_reintroduced_broker_residual_fails_the_standard_checker_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "from .model_broker import ModelBroker\n",
    )

    assert main(["--root", str(root)]) == 1
    assert main(["--root", str(root), "--audit"]) == 1
    report = capsys.readouterr().out
    assert "[blocking: beyond the Phase A baseline]" in report
    assert "RESULT blocked: 1 blocking finding(s)" in report


def test_reintroduced_core_host_fails_the_standard_checker_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _write(root, "electron/pi-runtime/turn-host.ts", "export class PiTurnHost {}\n")
    _write(
        root,
        "electron/pi-runtime/worker.ts",
        "import { PiTurnHost } from './turn-host';\n",
    )

    assert main(["--root", str(root)]) == 1
    report = capsys.readouterr().out
    assert "PI009" in report
    assert "turn-host" in report
    assert "RESULT blocked: 2 blocking finding(s)" in report


def test_reintroduced_grant_teardown_gap_fails_the_standard_checker_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/worker.ts",
        "private readonly modelGrants = new Map();\n"
        "private removeCodingHost(id) { this.codingHosts.delete(id); }\n"
        "private closeAllCodingHosts() { this.codingHosts.clear(); }\n",
    )

    assert main(["--root", str(root)]) == 1
    report = capsys.readouterr().out
    assert "PI011" in report
    assert "does not release session model grants" in report


def test_duplicate_signature_report_marks_every_occurrence_blocking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "from .model_broker import ModelBroker\n"
        "from agent_runtime.model_broker import ModelBroker as BrokerAgain\n",
    )

    assert main(["--root", str(root)]) == 1
    report = capsys.readouterr().out

    # With the Phase B baseline empty, both occurrences are marked blocking
    # individually: the per-occurrence report never collapses duplicates.
    assert report.count("[expected Phase A residual - Phase B deletion candidate]") == 0
    assert report.count("[blocking: beyond the Phase A baseline]") == 2
    assert "RESULT blocked: 2 blocking finding(s)" in report


def test_same_line_duplicate_imports_keep_separate_findings(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "from .model_broker import ModelBroker; "
        "from agent_runtime.model_broker import ModelBroker as Again\n",
    )

    findings = scan_repository(root)
    expected, unexpected, stale = partition_convergence_findings(findings)
    imports = [item for item in findings if item.site == "broker-import"]

    assert len(imports) == 2
    assert imports[0] == imports[1]  # same line: only occurrence count separates them
    assert expected == []
    assert len([item for item in unexpected if item.site == "broker-import"]) == 2
    assert stale == []


def test_same_line_duplicate_dispatch_tokens_keep_separate_findings(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/websocket.py",
        "async def relay():\n"
        "    await b.handle_model_sample(f); await b.handle_model_sample(g)\n",
    )

    findings = scan_repository(root)
    expected, unexpected, _ = partition_convergence_findings(findings)
    dispatches = [item for item in findings if item.site == "broker-dispatch"]

    assert len(dispatches) == 2
    assert dispatches[0] == dispatches[1]
    assert expected == []
    assert len([item for item in unexpected if item.site == "broker-dispatch"]) == 2


def test_new_host_file_emitting_model_sample_blocks(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/new-producer.ts",
        'const frame = { type: "model.sample", payload: { request: {} } };\n'
        "export const producer = frame;\n",
    )

    findings = scan_repository(root)
    expected, unexpected, _ = partition_convergence_findings(findings)

    assert expected == []
    assert any(
        item.rule_id == "PI010"
        and item.path == "electron/pi-runtime/new-producer.ts"
        and item.site == "model-sample-producer"
        for item in unexpected
    )


def test_worker_direction_declaration_is_not_a_producer(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/worker.ts",
        'const PI_TO_PYTHON_TYPES = new Set([\n  "model.sample",\n  "tool.invoke",\n]);\n',
    )

    assert not [
        item
        for item in scan_repository(root)
        if item.rule_id == "PI010" and item.site == "model-sample-producer"
    ]


def test_new_python_module_constructing_model_sample_frame_blocks(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/new_dispatch.py",
        "from .protocol import ModelSampleFrame\n"
        "frame = ModelSampleFrame(frame_id='f')\n",
    )

    findings = scan_repository(root)
    expected, unexpected, _ = partition_convergence_findings(findings)

    assert expected == []
    assert any(
        item.rule_id == "PI010"
        and item.path == "server/agent_runtime/new_dispatch.py"
        and item.site == "model-sample-producer"
        for item in unexpected
    )


def test_protocol_class_definition_is_not_a_producer(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/agent_runtime/protocol.py",
        "class ModelSampleFrame(_FrameBase):\n    pass\n",
    )

    assert not [
        item
        for item in scan_repository(root)
        if item.rule_id == "PI010" and item.site == "model-sample-producer"
    ]


def test_new_model_sample_producer_fails_the_standard_checker_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/new-producer.ts",
        'const frame = { type: "model.sample", payload: {} };\n',
    )

    assert main(["--root", str(root)]) == 1
    report = capsys.readouterr().out
    assert "PI010" in report
    assert "model.sample" in report


# --- Phase D native tool factory containment (narrow PI007 exemption) --------

_VALID_NAMES_MODULE = """export const NATIVE_TOOL_GATEWAY_NAMES = Object.freeze({
  read: "workspace.read_file",
  ls: "workspace.ls",
  find: "workspace.glob",
  write: "workspace.write_file",
  edit: "workspace.edit_file",
  bash: "workspace.execute",
});
"""

_VALID_NATIVE_MODULE = """export const MIGRATED_NATIVE_FAMILIES = Object.freeze(["read"]);
const def = factories.createReadToolDefinition("/workspace", {});
"""


def _write_valid_native_modules(root: Path) -> None:
    _write(root, "electron/pi-runtime/native-tool-names.ts", _VALID_NAMES_MODULE)
    _write(root, "electron/pi-runtime/native-tool-definitions.ts", _VALID_NATIVE_MODULE)


def test_native_tool_factory_reference_outside_the_adapter_fails(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/coding-agent-host.ts",
        "const def = sdk.createReadToolDefinition('/workspace', {});\n",
    )

    assert "PI007" in _ids(root)


def test_blocked_native_grep_factory_fails_inside_and_outside_the_adapter(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/native-tool-definitions.ts",
        "const def = sdk.createGrepToolDefinition('/workspace', {});\n",
    )
    # sdk-probe.ts is excluded from the legacy host rules but the factory
    # containment scan still covers it.
    _write(
        root,
        "electron/pi-runtime/sdk-probe.ts",
        "const grep = sdk.createGrepToolDefinition('/workspace', {});\n",
    )

    findings = [item for item in scan_repository(root) if item.rule_id == "PI007"]
    assert any("grep factory" in item.reason for item in findings)
    assert {item.path for item in findings if "grep factory" in item.reason} == {
        "electron/pi-runtime/native-tool-definitions.ts",
        "electron/pi-runtime/sdk-probe.ts",
    }


def test_standard_checker_blocks_grep_factory_in_sdk_probe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/sdk-probe.ts",
        "const grep = sdk.createGrepToolDefinition('/workspace', {});\n",
    )

    assert main(["--root", str(root)]) == 1
    report = capsys.readouterr().out
    assert "PI007" in report
    assert "sdk-probe.ts" in report
    assert "blocked native grep factory" in report


def test_native_tool_mapping_divergence_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "electron/pi-runtime/native-tool-names.ts",
        _VALID_NAMES_MODULE.replace(
            'read: "workspace.read_file"', 'read: "workspace.read"'
        ),
    )
    _write(root, "electron/pi-runtime/native-tool-definitions.ts", _VALID_NATIVE_MODULE)

    findings = [item for item in scan_repository(root) if item.rule_id == "PI007"]
    assert any("golden" in item.reason for item in findings)


def test_unknown_migrated_native_family_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, "electron/pi-runtime/native-tool-names.ts", _VALID_NAMES_MODULE)
    _write(
        root,
        "electron/pi-runtime/native-tool-definitions.ts",
        _VALID_NATIVE_MODULE.replace('["read"]', '["read", "grep"]'),
    )

    findings = [item for item in scan_repository(root) if item.rule_id == "PI007"]
    assert any("unknown family" in item.reason for item in findings)


def test_valid_native_tool_module_produces_no_containment_findings(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write_valid_native_modules(root)

    assert not [item for item in scan_repository(root) if item.rule_id == "PI007"]


def test_real_repo_native_tool_mapping_matches_the_frozen_golden() -> None:
    from scripts.check_pi_sdk_architecture import FROZEN_NATIVE_TOOL_GATEWAY_NAMES

    real_root = Path(__file__).resolve().parents[2]
    source = (real_root / "electron/pi-runtime/native-tool-names.ts").read_text(
        encoding="utf-8"
    )
    mapping = re.search(
        r"NATIVE_TOOL_GATEWAY_NAMES[^=]*=\s*Object\.freeze\(\{(.*?)\}\)",
        source,
        re.DOTALL,
    )
    assert mapping is not None
    pairs = dict(re.findall(r'(\w+)\s*:\s*"([a-z_.]+)"', mapping.group(1)))
    assert pairs == dict(FROZEN_NATIVE_TOOL_GATEWAY_NAMES)
