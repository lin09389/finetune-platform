# Phase F Pi Memory Implementation Plan

> Execute task-by-task with the executing-plans workflow. The user authorized this entire goal; merge/push and later phases remain excluded.

**Goal:** Make existing durable memory available to Pi Build through bounded, isolated, reproducible low-trust context.

**Architecture:** Python selects existing file memory read-only and atomically freezes admitted content beside the runtime command in a private SQLite table. Only authenticated worker adapter facts carry content. The SDK model-runtime boundary injects a synthetic user-context message without changing the SDK history/system-resource loader. Durable command/journal facts carry a digest/count only; recovery loads the exact private snapshot, never re-runs retrieval.

**Tech Stack:** Python 3.11, existing MemoryFileStore/MemorySearchService, SQLite UnitOfWork, pinned Pi 0.83.0/TypeScript, pytest and Node tests.

## Decisions and alternatives

- Selected: Python retrieval + private per-turn snapshot + model-boundary injection. This preserves Python ownership and avoids memory being compacted into durable SDK history.
- Rejected: Node querying the memory store (duplicates authority and assumes host filesystem locality).
- Rejected: generating AGENTS.md/append-policy resources from memory (promotes low-trust material and introduces file/recovery drift).
- Missing owner/workspace: empty memory, never `default`/agent/org fallback. Ambiguous/non-canonical user namespaces are rejected for retrieval (no lossy normalization).
- User-wide `preferences.md`/`user.md` may apply across that user's workspaces. Other memory files require an exact `metadata.workspace_id` match. Explicit mismatching workspace metadata always excludes a file.
- At most 4 selected snippets, 1,024 UTF-8 bytes each, 4,096 bytes aggregate and a model-context-derived lower cap. No automatic memory writes/consolidation; missing store does not create directories.
- Unavailable/malformed sources are excluded with bounded status; corrupt/missing admitted snapshots fail closed during recovery. No raw exception/path/body in diagnostics.
- Existing pre-F turns remain recoverable without invented memory. Newly admitted F turns always have a digest marker, including empty memory.

## F0 — Freeze boundaries

Create `server/tests/test_pi_memory_context.py` and `electron/test/pi-coding-agent-memory.test.js`. First prove absence of read-only retrieval/snapshot injection with real red runs. Use temporary files/SQLite and the real SDK, never real user memory/models.

## F1 — Read-only scoped retrieval

Create `server/agent_runtime/memory_context.py`; add a non-initializing store accessor in `server/memory/memory_service.py`. Reuse the existing lexical scorer; bounded reads, namespace/root containment, no symlink/reparse traversal, no agent/org/legacy fallback. Validate file metadata scope, filter sensitive content before snippet selection, deterministically sort/admit. Tests cover two owners/workspaces, missing owner, unsafe aliases, no writes, unsafe links, secrets, UTF-8 budgets, malicious instruction text kept as data.

Run: `python -m pytest server/tests/test_pi_memory_context.py -q` (red, then green).

## F2 — Atomic admission and model context

Add migration `server/core/migrations/022_pi_memory_snapshots.sql`, private repository read and UnitOfWork write; extend `PiRuntimeProvider.start_turn` with an admitted snapshot. Add optional validated memory facts in `coding-agent-host.ts` and a focused `platform-memory-context.ts` helper. Content never enters public prompt, tool schema, SDK persisted messages, or journal.

Run Python admission/rollback/idempotency tests and `npm run build:pi-runtime`; then `node --test electron/test/pi-coding-agent-memory.test.js`. Assert real model callback sees a bounded synthetic user message while system prompt, SDK snapshots and emitted frames do not contain raw memory.

## F3 — Recovery and hygiene

Restore memory by session/turn with user/workspace/digest verification on reconnect and approval resume. Verify model retry sees identical content, new turn selects fresh content, deleted/edited source cannot change an admitted snapshot, no stale cross-turn leakage, corrupt/missing snapshot fails closed. Keep original resource manifest digest checks and protocol/golden fixtures unchanged. Extend existing product harnesses where useful.

## F4 — Review, regression and acceptance

Review the complete diff against the above boundary matrix, add adversarial regressions for each discovered defect, and rerun focused + adjacent Python suites, full desktop, architecture standard/audit, client typecheck/build as integration evidence, Ruff/Black for changed Python, and diff-check. Record exact red/green counts, skips and limitations in `docs/acceptance/pi-memory-phase-f-2026-08-27.md`; publish small append-only commits. No merge/push, dependencies/lockfiles, Phase D grep workaround, Task16D status rewrite or Phase G work.

## Completion audit — 2026-08-27

F0–F4 are implemented and locally verified. Phase F tests: Python 23 passed,
Node 7 passed. Desktop: 162 passed / 1 historical skip. Broad Python: 436
passed / 22 independently reproduced baseline failures / 1 Windows skip.
Architecture dual-mode, Pi build, client typecheck/build and changed-code
checks pass within the limitations recorded in the acceptance report.
This is scoped completion, not an all-green repository or a remote CI claim.
No merge, push, automatic memory write, or later-phase work was performed.
