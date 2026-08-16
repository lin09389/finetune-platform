from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.check_pi_sdk_architecture import (
    find_repository_root,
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
