# Phase E Pi resource supply acceptance — 2026-08-23

Status: **PASS for Phase E implementation scope**. The repository-wide
Ruff/Black gate retains pre-existing findings documented below; no Phase E
resource source/test file is newly responsible for those findings. This
acceptance covers E0 through E4 on branch `codex/pi-runtime-convergence-phase-e`, based on
`cc9f14bbd9b49776c2179be91d1726a3c45cc19b`. It was not merged or pushed.

## Commits

| Phase | Commit | Parent | Scope |
| --- | --- | --- | --- |
| E0 | `a445db26b4a3d9fcf1edbea140c5679d5f19d4ac` | `cc9f14bb` | Inventory and red population contract test. |
| E1 | `7a211bb1` | `a445db26` | Python bounded declaration population, budgets, digest, lifecycle/provider wiring. |
| E2 | `6f30343` | `7a211bb1` | Pi-native TS loader parity, required-field/token validation, golden digest and real AgentSession tests. |
| E3 | `65757829` | `6f30343` | Workspace-root binding, recovery fixture alignment, scope/digest isolation tests. |
| E4 | `e7c225a7` | `65757829` | Bounded loader diagnostic summary and hygiene test. |
| E4 correction | `8d804faf` | `e7c225a7` | Aggregate-only durable marker; per-resource provenance stays worker-private. |
| Docs | `1c90dbb6` | `8d804faf` | Initial Phase E inventory and acceptance record. |
| E3 correction | `d6aeb1c` | `1c90dbb6` | Bind restart/reconnect to the admitted durable resource digest. |
| Docs correction | this commit | `d6aeb1c` | Record the restart drift gate and final evidence. |

Only the files belonging to each phase were staged. No merge, rebase, push,
dependency installation, lockfile change, or public protocol change occurred.

## Resource contract

Python is authoritative for Workspace ownership, selection, path resolution,
precedence, byte/token budgets, recovery facts, and SHA-256 digest creation.
The existing `platform.resource-manifest.v1` is reused. Node consumes the
verified manifest/bytes and invokes Pi's published `loadSkills`,
`DefaultResourceLoader`, context override, prompt-template, and append-prompt
assembly APIs; Node does not discover local directories or install executable
extensions.

| Kind | Workspace source | Platform source | Precedence |
| --- | --- | --- | --- |
| `context` | bounded `AGENTS.md` hierarchy | fixed `AGENTS.md`/`context/` files | `0 + depth` / `100 + fixed offset` |
| `skill` | immediate `skills/*/SKILL.md` | fixed platform `skills/*/SKILL.md` | `10000` / `10100` |
| `template` | immediate `prompts/` and `templates/` Markdown files | same fixed names under process-owned platform root | `20000` / `20100` |
| `append_prompt` | root append-policy names plus fixed append-policy directories | same fixed names under process-owned platform root | `30000` / `30100` |

The manifest admits at most 128 entries, 8 KiB per entry, and 32 KiB total.
The deterministic token estimate is `ceil(bytes / 4)`, capped at 2,048 per
entry and 8,192 total. Canonical references are UTF-8 bounded to 256 bytes;
unknown fields/kinds/versions, malformed data, credential-shaped content,
executables, traversal, and unsafe symlink/reparse containment fail closed.
Selection is ordered by precedence, trust origin, kind, and UTF-8 reference.

## E0 red and E3/E4 red-first evidence

- E0 first red: `server/tests/test_pi_session_adapter_facts.py -q -x`,
  **1 failed, 2 passed**. The exact failure was the lifecycle emitting only
  `[context, AGENTS.md]` while the real-file contract required nested context,
  skill, template, and append-policy resources.
- E3 first red: `test_workspace_metadata_path_mismatch_fails_closed`, **failed
  because no exception was raised**. The Python root binding now rejects a
  canonical mismatch between `project_path` and `metadata.workspace.path`.
- E4 first red: resource summary test raised
  `TypeError: loader.getSummary is not a function`; the bounded aggregate
  summary is now implemented and green.
- E4 hygiene correction red: the durable-journal provenance test exposed a
  per-resource `resources` array; it now requires only resource count, kind
  counts, total bytes, and aggregate digest, and passes after the corrective
  commit.
- E3 restart red: the provider-restart drift test initially did not raise
  after `AGENTS.md` changed; `_ensure_handle` now compares the rebuilt digest
  with the admitted turn's durable marker and fails closed.
- E2 golden fixture was initially written with literal backslash-newline bytes;
  Python and Node exposed the digest mismatch, the fixture was corrected to
  actual UTF-8 newlines, and the exact golden digest now agrees on both sides.

## Recovery, isolation, and hygiene

An admitted turn, retry, reconnect, and worker restart reuse persisted
declarations and the same manifest digest. Provider recovery re-reads the
current bytes and enters manual review on digest drift; it never silently
reselects disk resources for the admitted image. A new turn refreshes
selection through the Python lifecycle. Two Workspace roots produce distinct
resource digests, and safe projections contain no private root. Snapshot,
journal, restore correlation, and workspace-drift tests remain covered; Python
remains the durable writer.

The loader summary and durable journal marker expose only `resourceCount`,
`kindCounts`, `totalByteSize`, and `manifestDigest` (plus the manifest schema
version). The authenticated Worker frame alone carries the verified
per-resource descriptors and roots needed to read bytes. Python-owned session
metadata retains bounded relative declarations as private recovery authority;
those declarations are not copied into public frames, logs, or journal
markers. Public/durable projections do not carry full resource text, absolute
paths, private roots, credentials, secrets, or runtime tokens. Skills remain
declarative prompt resources and do not grant tools; extensions, packages,
providers, themes, and hooks remain empty/disabled.

## Verification

| Gate | Result |
| --- | --- |
| Python focused resource/session/recovery/host/websocket/provider/convergence/architecture suites | **171 passed, 1 skipped, 1 warning** |
| `py_compile` for resource manifest/provider/lifecycle | **0** |
| Focused ruff on changed production/resource files and resource tests | **0** |
| Black on changed resource source/tests | **0** |
| `python scripts/check_pi_sdk_architecture.py` | **0 blocking** |
| `python scripts/check_pi_sdk_architecture.py --audit` | **0 blocking / 0 stale** |
| `npm run build:pi-runtime` | **pass** |
| `node --test electron/test/pi-coding-agent-resources.test.js` | **8 passed** |
| focused `node --test electron/test/pi-runtime-worker.test.js` | **10 passed** |
| `npm run test:desktop` final rerun | **154 passed, 1 skipped** |
| `client npm run typecheck` | **pass** |
| `client npm run build` | **pass**; existing Browserslist freshness warning only |
| `npm run check` | **not available**; root package has no `check` script |
| `git diff --check` | **0** |

The first full desktop rerun had one timing flake in the worker no-tool turn
(153 tests passed and one failed); the focused worker rerun passed 10/10 and
the final full desktop rerun passed 154/154 with one historical dependency
skip. The historical isolated Spike skip is due to its separately absent
dependencies, not Phase E code. Full-tree Ruff/Black still report the same
pre-existing E402/formatting findings in `test_pi_session_adapter_facts.py`,
`test_pi_session_tree_recovery.py`, `pi_provider.py`, and
`session_lifecycle.py`; each file fails the same check on the Phase E base.
The changed resource source/tests pass their focused Ruff/Black checks. The
focused suite's one warning is the existing Pydantic `schema` shadow warning.

## Boundaries and final state

The independent worktree is
`C:\Users\JHJ\Desktop\finetune-platform\.worktrees\pi-convergence-e` on
`codex/pi-runtime-convergence-phase-e`; the final acceptance-doc commit hash
is reported by the handoff after commit. The main user worktree was read-only
audited and left untouched. No dependency or lockfile facts changed.

Phase D remains **PARTIAL** at the native `grep` seam blocker. Task 16D remains
**WAIVED / DEFERRED — NOT PASS**. Phase F memory, Phase G headless, and later
phases were not entered.
