#!/usr/bin/env python3
"""Guard the blocking Pi SDK product acceptance CI job wiring (Task 16C).

The ``pi-sdk-acceptance`` job is the CI-blocking evidence that the Pi Coding
Agent SDK product composition stays acceptable without real credentials. This
checker mechanically verifies the job exists, is blocking, pins the SDK's
Node floor, forces ``PI_SESSION_HOST=coding-agent``, and runs the focused
acceptance artifacts by explicit path (never a broad ``-k`` filter).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"

JOB_ID = "pi-sdk-acceptance"

ACCEPTANCE_ARTIFACTS = (
    "server/tests/test_pi_sdk_acceptance.py",
    "server/tests/test_agent_client_v2_acceptance.py",
    "electron/test/pi-coding-agent-product.test.js",
)

BASELINE_PYTEST_FILES = (
    "server/tests/test_pi_cancellation.py",
    "server/tests/test_pi_durable_approval.py",
    "server/tests/test_pi_steering_queue.py",
    "server/tests/test_agent_client_workbench_projection.py",
    "server/tests/test_agent_client_websocket.py",
    "server/tests/test_agent_runtime_unit_of_work.py",
)


def _job_block(workflow: str, job_id: str) -> str | None:
    match = re.search(
        rf"(?ms)^  {re.escape(job_id)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)",
        workflow,
    )
    return match.group(0) if match else None


def main(argv: list[str] | None = None) -> int:
    ci_path = Path(argv[0]) if argv else CI_PATH
    if not ci_path.is_file():
        print(f"[pi-sdk-acceptance-ci] ERROR: workflow not found: {ci_path}", file=sys.stderr)
        return 1
    workflow = ci_path.read_text(encoding="utf-8")
    job = _job_block(workflow, JOB_ID)
    if job is None:
        print(f"[pi-sdk-acceptance-ci] ERROR: {JOB_ID} job is missing", file=sys.stderr)
        return 1

    required_fragments = (
        "needs: lint",
        "actions/setup-python@v5",
        "python-version: '3.11'",
        "actions/setup-node@v4",
        "node-version: ${{ env.PI_NODE_VERSION }}",
        "PI_NODE_VERSION: '22.19.0'",
        "uv sync --frozen --extra dev --extra agent",
        "npm ci",
        "PI_SESSION_HOST: coding-agent",
        "server/tests/test_pi_sdk_architecture.py",
        "scripts/check_pi_sdk_architecture.py",
        "npm run build:pi-runtime",
        "electron/test/pi-coding-agent-sdk-gate.test.js",
        *ACCEPTANCE_ARTIFACTS,
        *BASELINE_PYTEST_FILES,
    )
    missing = [fragment for fragment in required_fragments if fragment not in job]
    if missing:
        print(f"[pi-sdk-acceptance-ci] ERROR: {JOB_ID} job is incomplete:", file=sys.stderr)
        for fragment in missing:
            print(f"  missing: {fragment}", file=sys.stderr)
        return 1

    forbidden_fragments = (
        "continue-on-error",
        "|| true",
        "--report-only",
    )
    present = [fragment for fragment in forbidden_fragments if fragment in job]
    if present:
        print(f"[pi-sdk-acceptance-ci] ERROR: {JOB_ID} job must stay blocking:", file=sys.stderr)
        for fragment in present:
            print(f"  forbidden: {fragment}", file=sys.stderr)
        return 1

    if re.search(r"(?m)\s-k\s", job):
        print(f"[pi-sdk-acceptance-ci] ERROR: {JOB_ID} job must not use broad -k selection", file=sys.stderr)
        return 1

    print(f"[pi-sdk-acceptance-ci] OK: blocking {JOB_ID} job is wired")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
