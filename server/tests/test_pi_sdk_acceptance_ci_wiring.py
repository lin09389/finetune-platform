"""Task 16C wiring guard tests for the blocking pi-sdk-acceptance CI job."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from textwrap import dedent, indent

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHECKER = REPO_ROOT / "scripts" / "check_pi_sdk_acceptance_ci.py"
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"

ACCEPTANCE_ARTIFACTS = (
    REPO_ROOT / "server" / "tests" / "test_pi_sdk_acceptance.py",
    REPO_ROOT / "server" / "tests" / "test_agent_client_v2_acceptance.py",
    REPO_ROOT / "electron" / "test" / "pi-coding-agent-product.test.js",
)


def _run_checker(target: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER), str(target)],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )


def test_pi_sdk_acceptance_ci_job_is_wired_and_blocking() -> None:
    result = _run_checker(CI_PATH)
    assert result.returncode == 0, result.stdout + result.stderr


def test_acceptance_artifacts_exist() -> None:
    for artifact in ACCEPTANCE_ARTIFACTS:
        assert artifact.is_file(), f"acceptance artifact is missing: {artifact}"


def _workflow_with_job(job_body: str) -> str:
    return dedent(
        """
        name: CI
        jobs:
          lint:
            runs-on: ubuntu-latest
          pi-sdk-acceptance:
        """
    ) + job_body


# Job keys stay at the same 4-space indentation as the real ci.yml so the
# checker's job-block regex (2-space ``key:`` lines are treated as the next
# job id) keeps the whole body inside the pi-sdk-acceptance block.
_COMPLIANT_JOB_BODY = indent(
    dedent(
        """
        needs: lint
        runs-on: ubuntu-latest
        env:
          PI_NODE_VERSION: '22.19.0'
          PI_SESSION_HOST: coding-agent
        steps:
          - name: Set up Python
            uses: actions/setup-python@v5
            with:
              python-version: '3.11'
          - name: Set up Node.js
            uses: actions/setup-node@v4
            with:
              node-version: ${{ env.PI_NODE_VERSION }}
          - name: Install dependencies
            run: |
              uv sync --frozen --extra dev --extra agent
              npm ci
          - name: Run acceptance
            run: |
              uv run pytest server/tests/test_pi_sdk_acceptance.py server/tests/test_agent_client_v2_acceptance.py server/tests/test_pi_cancellation.py server/tests/test_pi_durable_approval.py server/tests/test_pi_steering_queue.py server/tests/test_agent_client_workbench_projection.py server/tests/test_agent_client_websocket.py server/tests/test_agent_runtime_unit_of_work.py server/tests/test_pi_sdk_architecture.py -q
              uv run python scripts/check_pi_sdk_architecture.py
              npm run build:pi-runtime
              node --test electron/test/pi-coding-agent-sdk-gate.test.js electron/test/pi-coding-agent-product.test.js
        """
    ),
    "    ",
)


def test_checker_accepts_compliant_job(tmp_path: Path) -> None:
    target = tmp_path / "ci-compliant.yml"
    target.write_text(_workflow_with_job(_COMPLIANT_JOB_BODY), encoding="utf-8")
    result = _run_checker(target)
    assert result.returncode == 0, result.stdout + result.stderr


def test_checker_rejects_non_blocking_job(tmp_path: Path) -> None:
    sabotage = _COMPLIANT_JOB_BODY + "    continue-on-error: true\n"
    target = tmp_path / "ci-sabotage.yml"
    target.write_text(_workflow_with_job(sabotage), encoding="utf-8")
    result = _run_checker(target)
    assert result.returncode == 1
    assert "continue-on-error" in result.stderr


def test_checker_rejects_broad_k_selection(tmp_path: Path) -> None:
    sabotage = _COMPLIANT_JOB_BODY + "      - run: uv run pytest server/tests -k 'pi_ or agent_client_v2' -q\n"
    target = tmp_path / "ci-sabotage.yml"
    target.write_text(_workflow_with_job(sabotage), encoding="utf-8")
    result = _run_checker(target)
    assert result.returncode == 1
    assert "broad -k" in result.stderr


def test_checker_rejects_missing_node_floor(tmp_path: Path) -> None:
    sabotage = _COMPLIANT_JOB_BODY.replace("      PI_NODE_VERSION: '22.19.0'\n", "").replace(
        "node-version: ${{ env.PI_NODE_VERSION }}", "node-version: 18"
    )
    target = tmp_path / "ci-sabotage.yml"
    target.write_text(_workflow_with_job(sabotage), encoding="utf-8")
    result = _run_checker(target)
    assert result.returncode == 1
    assert "PI_NODE_VERSION: '22.19.0'" in result.stderr


@pytest.mark.parametrize(
    "fragment",
    [
        "PI_SESSION_HOST: coding-agent",
        "uv sync --frozen --extra dev --extra agent",
        "npm run build:pi-runtime",
        "electron/test/pi-coding-agent-product.test.js",
        "server/tests/test_pi_sdk_acceptance.py",
        "server/tests/test_agent_client_v2_acceptance.py",
    ],
)
def test_checker_rejects_job_missing_required_fragment(tmp_path: Path, fragment: str) -> None:
    workflow = _workflow_with_job("    needs: lint\n    runs-on: ubuntu-latest\n")
    target = tmp_path / "ci-minimal.yml"
    target.write_text(workflow, encoding="utf-8")
    result = _run_checker(target)
    assert result.returncode == 1
    assert "incomplete" in result.stderr
    assert fragment in result.stderr
