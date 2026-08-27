# Phase F — Pi memory context acceptance

Date: 2026-08-27. Status: **Phase F local implementation and scoped acceptance
complete; broad repository regression is NOT all green.** No merge or push.

## 1. Baseline and ownership

- Worktree: `C:\Users\JHJ\Desktop\finetune-platform\.worktrees\pi-convergence-f`
- Branch: `codex/pi-runtime-convergence-phase-f`
- Baseline: master `b90e7dc40a6e11e938261b4e9a3e594061cc504e` (Phase E merged).
- Initial red-boundary commit: `a110d71`.
- Read-only retrieval and implementation plan: `e858be7`.
- Atomic admission, restore, and SDK request boundary: `cdeb245`.
- Active native overflow compaction test: `1265f27`.
- The documentation commit containing this report follows those code/test commits.
- Main worktree remains clean at the baseline. No original user data,
  memories, sessions, database, Electron profile, or other task was modified.

The plan is `docs/plans/2026-08-27-pi-memory-phase-f.md`. The architecture and
explicit limitations are in `docs/architecture/pi-memory-context.md`.

## 2. Completed phases

| Phase | Delivered evidence |
| --- | --- |
| F0 — boundaries | Initial missing-module red; subsequent real behavioral red tests; bounded plan and ownership |
| F1 — retrieval | Existing lexical scorer, canonical user namespace, exact Workspace policy, no default fallback or source writes, bounded reads/snippets, source-level secret filtering |
| F2 — admission | Migration 022 private SQLite images; transactional scope recheck and rollback; summary-only durable command; full private worker facts; real SDK request-only user context |
| F3 — continuation | Frozen retry/reconnect/approval/restart image; new-turn refresh; missing/corrupt image rejection; no stale cross-turn memory; manual and active-overflow compaction hygiene |
| F4 — review | Complete diff review, adversarial corrections, final regressions, baseline comparison, append-only commits and this report |

## 3. Concrete red-to-green and review findings

1. Initial Python boundary collection failed because `memory_context` did not
   exist. This is an implementation-absence red, not claimed as behavioral
   failure evidence.
2. Product admission initially failed with `KeyError: 'memory'`; the private
   frame had no memory. Node's first memory tests rejected the unsupported
   adapter-facts field. Both turned green after integration.
3. An early negative Python test was too broad; it was tightened to require
   `PiRestoreStateUnavailable`, not an unrelated exception.
4. A second admitted turn exposed an existing runtime-binding identity bug:
   an omitted `bound_at` generated a new timestamp and conflicted with the
   same worker. The minimal correction retains the original timestamp only
   when omitted. The regression forces a different clock value; all existing
   UnitOfWork identity tests remain passing. Explicit times and other binding
   fields still require exact identity.
5. Final adversarial review reproduced **3 failed / 19 passed**: quoted
   `"api_key": ...` and backtick password assignments bypassed the first
   sensitive regex; duplicate admission checked the digest column but not
   corrupt stored JSON. Both Python/Node filters were corrected and duplicate
   admission now revalidates the stored content. That selection became
   **22 passed** before the cross-language test was added.
6. Node scope tests now recompute valid digests after scope mutation, so they
   cannot accidentally pass only because of a stale digest.
7. The real SDK uses its request stream during compaction. Suppression is
   driven by actual compaction start/end events. Tests now prove both settled
   manual compaction and **active-turn overflow -> native summary -> retry**:
   summary receives no memory, continuation gets the original frozen image.

Review was a separate coordinator code-review/test pass, not a claim of an
external model or second human reviewer. No known Phase F-specific blocker
remained after these corrections.

## 4. Final validation

Commands use the repository's Python 3.11.14 virtual environment and pinned
Pi packages 0.83.0. No dependency or lockfile was changed. The two worktree
`node_modules` directories link to the already-installed root/client trees;
they were not copied, upgraded, or cleaned recursively.

| Validation | Final result |
| --- | --- |
| `pytest server/tests/test_pi_memory_context.py server/tests/test_pi_memory_admission.py -q -rs` | **23 passed**, no skip |
| `node --test electron/test/pi-coding-agent-memory.test.js` | **7 passed** |
| `npm run test:desktop` (includes Pi TypeScript build) | **162 passed, 0 failed, 1 skipped**, 163 total |
| Broad Python selection below | **436 passed, 22 failed, 1 skipped**, 459 total |
| Earlier adjacent acceptance/recovery/architecture/UnitOfWork selection | **126 passed** |
| Architecture checker, standard and `--audit` | Both exit 0; **0 blocking, 0 expected residuals**, no stale entries |
| Existing `check_pi_sdk_acceptance_ci.py` | Pass; existing wiring only, no remote CI run claimed |
| Client `npm run typecheck` | Pass |
| Client `npm run build` | Pass; AgentWorkbenchRoute **26.4 / 45 KiB gzip** |
| `py_compile` on all changed Python | Pass |
| Ruff on changed runtime modules and new tests | Pass |
| Black check on new Python modules/tests | Pass; existing modules formatted only in changed ranges |
| `git diff --check` | Pass |

Broad Python selection (PowerShell, fail if discovery fails):

```powershell
$phaseFTests = @(rg --files server/tests -g 'test_pi_*.py')
if ($LASTEXITCODE -ne 0 -or $phaseFTests.Count -lt 10) { throw 'test discovery failed' }
python -m pytest @phaseFTests `
  server/tests/test_agent_runtime_repository.py `
  server/tests/test_agent_runtime_unit_of_work.py `
  server/tests/test_memory_service.py `
  server/tests/test_phase2_context_retrieval.py `
  server/tests/test_deepagents_consumer_boundaries.py -q --tb=line -rs
```

### Baseline failures, not hidden or relabeled

All 22 failures were reproduced independently on untouched master `b90e7dc`
by running these same three files (**22 failed / 3 passed**):

| File | Failing cases | Reason before Phase F admission |
| --- | ---: | --- |
| `test_pi_durable_approval.py` | 18 | Old fixture omits required adapter facts: `Pi adapter facts are incomplete` |
| `test_pi_cancellation.py` | 3 | Old fixture has no fake configured grant: `Pi model provider credentials are not configured` |
| `test_pi_followup_queue.py` | 1 | Same missing fake grant setup |

These fixtures were not rewritten and production validation was not weakened.
The existing Task 16B CI baseline includes affected files, so this report is
**not** an all-green release/remote-CI certificate. Repairing the old fixtures
is a separate follow-up, not an unreported Phase F fix.

Ruff on the whole changed `memory_service.py` still reports four pre-existing
findings (UP017 twice and SIM105 twice). The same four were verified on
master. Only the new read-store accessor was added/formatted; no unrelated
lint cleanup was mixed in.

### Skips and warnings

- Broad Python: one existing resource test skips because Windows does not
  expose executable mode bits. The final cross-language memory test did run.
- Desktop: one historical isolated Pi Spike skips because its own separate
  SDK dependencies are not installed. Production Pi dependencies are present.
- Python: existing Pydantic `WorkspaceManifestV1.schema` shadow warning.
- Client: stale Browserslist database warning; dependencies were not updated.
- An earlier adjacent run emitted an existing recovery timeout task teardown
  warning; the final broad run did not reproduce it.

## 5. Product-path proof and its boundaries

The cross-language test starts the actual Python provider over disposable
SQLite and a temporary memory file, captures the admitted private wire frame,
decodes it in Node, and runs a real `CodingAgentHost` / published
`AgentSession`. The native model adapter uses a fake provider stream, not a
mock AgentSession. It asserts turn completion and the memory-bearing user
context while emitted frames and persisted SDK entries remain clean.

Python additionally exercises real approval resume with a Gateway-authorized
temporary write and a restarted provider's session-state recovery. Source
changes/deletion do not alter the admitted image. A Unicode digest golden is
identical between Python and TypeScript.

The Python-to-Node test explicitly skips if Node or the compiled runtime is
absent (backend-only environments). It passed in this desktop acceptance
environment. New Node memory tests run in the root desktop test glob. This
task did not extend remote CI wiring or claim a remote job result.

No hosted/local production model, real desktop GUI session, malicious-host
filesystem race proof, or universal prompt-injection/secret detection claim
is included. Low-trust labels do not prevent a model from quoting memory;
Gateway permissions remain authoritative. Raw snapshots are private SQLite
data, not encrypted memory or an automatic retention service.

## 6. Scope and handoff

Python remains the permission/persistence authority. No source-memory writes,
automatic consolidation, memory UI, new realtime transport, resource-policy
promotion, native grep workaround, Docker/headless hosting, or later-phase
implementation was added. No protocol/golden fixture, dependency, lockfile,
frontend implementation, CI workflow, or real user store was changed.

Phase D remains **PARTIAL — BLOCKED BY PINNED SDK OPERATIONS SEAM (grep)**.
Task 16D remains **WAIVED / DEFERRED — NOT PASS**. Phase G–I were not entered.
This branch is ready for the user's merge review; this task does not merge,
push, rebase, amend, or delete any branch/worktree.
