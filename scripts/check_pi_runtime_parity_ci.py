#!/usr/bin/env python3
"""Guard the blocking Python/Node Pi runtime protocol parity job wiring."""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _job_block(workflow: str, job_id: str) -> str | None:
    match = re.search(
        rf"(?ms)^  {re.escape(job_id)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)",
        workflow,
    )
    return match.group(0) if match else None


def _step_run_block(workflow: str, step_name: str) -> str | None:
    match = re.search(
        rf"(?ms)^      - name: {re.escape(step_name)}\n(.*?)(?=^      - name:|^  [A-Za-z0-9_-]+:|\Z)",
        workflow,
    )
    return match.group(0) if match else None


def main() -> int:
    if not CI_PATH.is_file():
        print(f"[pi-runtime-parity-ci] ERROR: workflow not found: {CI_PATH}", file=sys.stderr)
        return 1
    workflow = CI_PATH.read_text(encoding="utf-8")
    parity_job = _job_block(workflow, "pi-runtime-parity")
    if parity_job is None:
        print("[pi-runtime-parity-ci] ERROR: pi-runtime-parity job is missing", file=sys.stderr)
        return 1

    required_fragments = (
        "needs: lint",
        "actions/setup-python@v5",
        "actions/setup-node@v4",
        "uv sync --frozen --extra dev --extra agent",
        "cd client && npm ci",
        'PI_RUNTIME_REQUIRE_TYPESCRIPT: "1"',
        "uv run pytest server/tests/test_pi_runtime_protocol.py -m cross_language -q",
    )
    missing = [fragment for fragment in required_fragments if fragment not in parity_job]
    if missing:
        print("[pi-runtime-parity-ci] ERROR: parity job is incomplete:", file=sys.stderr)
        for fragment in missing:
            print(f"  missing: {fragment}", file=sys.stderr)
        return 1
    if "continue-on-error" in parity_job:
        print("[pi-runtime-parity-ci] ERROR: parity job must be blocking", file=sys.stderr)
        return 1

    backend_unit_step = _step_run_block(workflow, "Run unit tests")
    expected_exclusion = '-m "not integration and not e2e and not cross_language"'
    if backend_unit_step is None or expected_exclusion not in backend_unit_step:
        print(
            "[pi-runtime-parity-ci] ERROR: backend unit tests must explicitly exclude cross_language tests",
            file=sys.stderr,
        )
        return 1

    print("[pi-runtime-parity-ci] OK: blocking Python/Node/TypeScript parity job is wired")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
