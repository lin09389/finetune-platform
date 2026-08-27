# Phase E Pi resource supply acceptance — 2026-08-23

Status: **PASS for Phase E implementation scope after independent review correction**.
The repository-wide Ruff/Black gate retains pre-existing findings documented
below; no Phase E resource source file is newly responsible for those
findings. This acceptance covers E0 through E4 on branch
`codex/pi-runtime-convergence-phase-e`, based on correction commit `ee5de30`
and the validation evidence below. It was not merged or pushed.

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
| Docs correction | `032202ea` | `d6aeb1c` | Record the restart drift gate and final evidence. |
| Review correction | `ee5de30` | `032202ea` | Remove descendant AGENTS discovery and root append filenames; use UTF-8 byte-count token admission in Python and TypeScript with red regressions. |
| Docs correction | this commit | `ee5de30` | Record the independent review findings, corrected boundaries, and red-to-green evidence. |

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
| `context` | Workspace-root `AGENTS.md` only | fixed `context/` files under the process-owned platform root | `0` / `100 + fixed offset` |
| `skill` | immediate `skills/*/SKILL.md` | fixed platform `skills/*/SKILL.md` | `10000` / `10100` |
| `template` | immediate `prompts/` and `templates/` Markdown files | same fixed names under process-owned platform root | `20000` / `20100` |
| `append_prompt` | fixed `append-prompts/` and `policies/` directories | same fixed directories under process-owned platform root | `30000` / `30100` |

The manifest admits at most 128 entries, 8 KiB per entry, and 32 KiB total.
Admission keeps the product budgets at 2,048 per entry and 8,192 total, but
charges the exact UTF-8 byte count as a provider-independent upper bound;
`bytes / 4` is not used. Canonical references are UTF-8 bounded to 256 bytes;
unknown fields/kinds/versions, malformed data, credential-shaped content,
executables, traversal, and unsafe symlink/reparse containment fail closed.
Selection is ordered by precedence, trust origin, kind, and UTF-8 reference.

## E0 red and E3/E4 red-first evidence

- E0 first red: after adding the independent review regressions,
  `test_pi_resource_manifest.py` plus `test_pi_session_adapter_facts.py -q`
  produced **55 passed, 1 skipped, 4 failed**. The failures reproduced all
  three findings: descendant `AGENTS.md` and root policy filenames were
  selected, and the old `ceil(bytes / 4)` estimate accepted a deterministic
  high-entropy ASCII resource above the 2,048-token budget.
- Review correction green: the focused Python resource/session tests passed
  **59 passed, 1 skipped**; the Node resource suite passed **9/9**. The real
  AgentSession product test also confirms root `append.md`, `append-prompt.md`,
  and `policy.md` content is absent from the provider system prompt while an
  explicit append-policy resource remains present.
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
| Python focused resource/session/recovery suites | **97 passed, 1 skipped** |
| Python provider/protocol/convergence/architecture adjacent suites | **218 passed, 1 warning** |
| `py_compile` for resource manifest/provider/lifecycle | **0** |
| Focused Ruff on corrected resource production/test pair | **0** |
| Black on corrected resource production/test pair | **0** |
| `python scripts/check_pi_sdk_architecture.py` | **0 blocking** |
| `python scripts/check_pi_sdk_architecture.py --audit` | **0 blocking / 0 stale** |
| `npm run build:pi-runtime` | **pass** |
| `node --test electron/test/pi-coding-agent-resources.test.js` | **9 passed** |
| focused `node --test electron/test/pi-runtime-worker.test.js` | **10 passed** |
| `npm run test:desktop` final rerun | **155 passed, 1 skipped** |
| `client npm run typecheck` | **pass** |
| `client npm run build` | **pass**; existing Browserslist freshness warning only |
| `npm run check` | **not available**; root package has no `check` script |
| `git diff --check` | **0** |

The correction desktop run passed 155/155 with one historical dependency skip;
the skip is due to the separately absent Spike dependencies, not Phase E code.
The earlier acceptance run had one timing flake in the worker no-tool turn;
that focused worker rerun passed 10/10, and the correction run is green. The
corrected resource production/test pair passes focused Ruff/Black. Full-tree
Ruff/Black still report the same pre-existing E402/formatting findings in
`test_pi_session_adapter_facts.py`, `test_pi_session_tree_recovery.py`,
`pi_provider.py`, and `session_lifecycle.py`; the modified adapter-facts file
retains 10 E402 diagnostics on its existing import seam. The adjacent suite's
one warning is the existing Pydantic `schema` shadow warning.

## Boundaries and final state

The independent worktree is
`C:\Users\JHJ\Desktop\finetune-platform\.worktrees\pi-convergence-e` on
`codex/pi-runtime-convergence-phase-e`; the final acceptance-doc commit hash
is reported by the handoff after commit. The main user worktree was read-only
audited and left untouched. No dependency or lockfile facts changed.

Phase D remains **PARTIAL** at the native `grep` seam blocker. Task 16D remains
**WAIVED / DEFERRED — NOT PASS**. Phase F memory, Phase G headless, and later
phases were not entered.

## Environment repair and re-verification — 2026-08-27

The first independent Phase E desktop run in this acceptance environment
reported **154 passed, 1 failed, 1 skipped**. The only failure was
`product Electron baseline loads root Pi 0.83.0 in a real utility process`:
the locked Electron package metadata was present, but
`node_modules/electron/dist/electron.exe` was absent. This was an environment
artifact failure, not a Phase E source or protocol failure.

The worktree was `C:\Users\JHJ\Desktop\finetune-platform\.worktrees\pi-convergence-e`
on `codex/pi-runtime-convergence-phase-e` at `39273ee7b0440914b17640cdde6a9440cba34c19`.
Pre-repair checks confirmed `package.json` and `package-lock.json` still pin
`electron` to **39.1.0**; `node_modules/electron/package.json` and
`dist/version` also reported **39.1.0**, while `dist/electron.exe` was missing.
The matching official cache artifact already existed at
`C:\Users\JHJ\AppData\Local\electron\Cache\electron-v39.1.0-win32-x64.zip`.

The only repair command was:

```text
node .\node_modules\electron\install.js
```

This used the existing official Electron package installer and its matching
local cache. No dependency installation, `npm ci`, dependency upgrade,
lockfile edit, registry/mirror override, TLS/checksum bypass, junction removal,
or user-data cleanup was performed. The worktree `node_modules` junction to
the main checkout was preserved.

Post-repair, `node_modules/electron/dist/electron.exe` existed and direct
version probing returned **v39.1.0**. The focused command
`node --test electron/test/pi-utility-process-baseline.test.js` passed **1,
failed 0, skipped 0**. Its real utility-process probe reported Pi and Pi AI
**0.83.0**, embedded Node **22.21.1**, embedded Electron **39.1.0**, a
successful no-tool Agent turn, and utility exit code 0.

The complete re-verification command was:

```text
npm run test:desktop
```

The pre-test `npm run build:pi-runtime` passed, and the desktop suite reported
**156 tests: 155 passed, 0 failed, 1 skipped**. The one skip remains the
historical isolated Spike test because its separate
`experiments/pi-runtime-spike/node_modules` does not contain the pinned Pi
packages; it is unrelated to this Electron binary repair. The final state has
no production-code, package, or lockfile changes; this section is the sole
tracked acceptance-record change. Task 16D remains **WAIVED / DEFERRED — NOT
PASS**, the Phase D native `grep` SDK-seam blocker is unchanged, and Phase F/G
were not entered.
