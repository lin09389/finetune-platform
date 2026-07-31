#!/usr/bin/env python3
"""Mechanical complementarity guard: ci.yml exclusions vs heavy-tests.yml cases.

Read-only check that the --ignore/--deselect exclusion set of the "Run unit
tests" step in .github/workflows/ci.yml and the pytest execution target set of
the "Run heavy path tests" step in .github/workflows/heavy-tests.yml are
exactly complementary (same case set, no omission, no extra).

Single source of truth remains the workflow files themselves; this script only
asserts they agree. Stdlib-only so it runs under the lint job's minimal
`uv sync --frozen --extra dev` environment.

Normalization: ci.yml --deselect nodeids are relative to the pytest rootdir
(server/, per server/pytest.ini) and are prefixed with "server/" before
comparison; --ignore values and heavy-tests targets are already filesystem
paths rooted at the repository.

Usage:
    python scripts/check_ci_heavy_consistency.py [--ci PATH] [--heavy PATH]

Exit code 0 when both sets match, 1 on any mismatch or parse failure.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DEFAULT_HEAVY = REPO_ROOT / ".github" / "workflows" / "heavy-tests.yml"

CI_STEP_NAME = "Run unit tests"
HEAVY_STEP_NAME = "Run heavy path tests"

# pytest rootdir is server/ (server/pytest.ini), so --deselect nodeids like
# "tests/foo.py::case" map to the filesystem path "server/tests/foo.py::case".
DESELECT_ROOTDIR_PREFIX = "server/"


def extract_step_run_block(text: str, step_name: str, path: Path) -> str:
    """Return the run block lines of the named step, or exit with an error."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(rf"^\s*-\s*name:\s*{re.escape(step_name)}\b", line):
            start = i
            break
    if start is None:
        fail(f"{path}: step named '{step_name}' not found")
    block: list[str] = []
    in_run = False
    run_indent = None
    for line in lines[start + 1 :]:
        if re.match(r"^\s*-\s*name:", line):
            break
        if not in_run:
            if re.match(r"^\s*run:\s*\|", line):
                in_run = True
            continue
        stripped = line.rstrip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if run_indent is None:
            run_indent = indent
        if indent < run_indent:
            break
        block.append(stripped.strip())
    if not block:
        fail(f"{path}: step '{step_name}' has no run block content")
    return "\n".join(block)


def parse_ci_exclusions(path: Path) -> set[str]:
    """Parse --ignore/--deselect args of ci.yml's unit test step."""
    block = extract_step_run_block(path.read_text(encoding="utf-8"), CI_STEP_NAME, path)
    ignores = re.findall(r"--ignore=(\S+)", block)
    deselects = re.findall(r'--deselect\s+"([^"]+)"', block)
    if not ignores and not deselects:
        fail(f"{path}: no --ignore/--deselect args found in '{CI_STEP_NAME}' step")
    targets: set[str] = set()
    for item in ignores:
        targets.add(item.rstrip("\\").strip())
    for item in deselects:
        targets.add(DESELECT_ROOTDIR_PREFIX + item.strip())
    return targets


def parse_heavy_targets(path: Path) -> set[str]:
    """Parse pytest positional targets of heavy-tests.yml's execution step."""
    block = extract_step_run_block(
        path.read_text(encoding="utf-8"), HEAVY_STEP_NAME, path
    )
    if "pytest" not in block:
        fail(f"{path}: '{HEAVY_STEP_NAME}' step does not invoke pytest")
    targets: set[str] = set()
    for raw in block.splitlines():
        token = raw.rstrip("\\").strip().strip('"')
        if token.startswith("server/tests/"):
            targets.add(token)
    if not targets:
        fail(f"{path}: no server/tests/ targets found in '{HEAVY_STEP_NAME}' step")
    return targets


def fail(message: str) -> None:
    print(f"[ci-heavy-consistency] ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ci", type=Path, default=DEFAULT_CI)
    parser.add_argument("--heavy", type=Path, default=DEFAULT_HEAVY)
    args = parser.parse_args()

    for p in (args.ci, args.heavy):
        if not p.is_file():
            fail(f"workflow file not found: {p}")

    ci_exclusions = parse_ci_exclusions(args.ci)
    heavy_targets = parse_heavy_targets(args.heavy)

    missing_in_heavy = sorted(ci_exclusions - heavy_targets)
    extra_in_heavy = sorted(heavy_targets - ci_exclusions)

    if missing_in_heavy or extra_in_heavy:
        print("[ci-heavy-consistency] MISMATCH between exclusion and execution sets:")
        for item in missing_in_heavy:
            print(f"  excluded in ci.yml but NOT executed by heavy-tests.yml: {item}")
        for item in extra_in_heavy:
            print(f"  executed by heavy-tests.yml but NOT excluded in ci.yml: {item}")
        print(
            "[ci-heavy-consistency] update both files together: the ci.yml "
            "'Run unit tests' --ignore/--deselect args and the heavy-tests.yml "
            "'Run heavy path tests' case set must stay exactly complementary."
        )
        return 1

    print(
        f"[ci-heavy-consistency] OK: {len(ci_exclusions)} excluded case target(s) "
        "in ci.yml exactly match the heavy-tests.yml execution set."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
