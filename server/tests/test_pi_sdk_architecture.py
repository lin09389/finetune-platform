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


def test_blocks_public_client_importing_private_worker_boundary(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "server/api/agent_client.py",
        "from agent_runtime.websocket import register_runtime_routes\n",
    )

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


def test_blocks_pi_route_with_two_active_event_transports(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "client/src/agent/workbench/AgentWorkbenchRoute.tsx",
        "import { usePiWorkbench } from '../runtime/usePiWorkbench';\n"
        "import { connectAgentSessionStream } from '../transport/agentTransport';\n",
    )

    assert "PI006" in _ids(root)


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
