# Pi Coding Agent SDK automated product acceptance (Task 16C)

Status: Task 16C automated acceptance complete (2026-08-15). This record
covers the automated, credential-free, CI-blocking acceptance only. Task 16
product acceptance is still incomplete (Task 16D real-desktop/model runs and
Task 16E backup/restore rehearsal remain). This document does not authorize
Task 17.

## Baseline and execution facts

| Fact | Value |
|---|---|
| Baseline commit | `1c6a22bff055672b0ee07b8e349b37ef4fca5ca2` (Task 16B HEAD, final-reviewed) |
| Branch | `task16c-pi-automated-acceptance` (worktree `.worktrees/task16c`) |
| Date | 2026-08-15 |
| Python | 3.11.14 (pytest 7.4.3) |
| Node | v24.15.0 (SDK floor is `>=22.19.0`; CI pins `22.19.0`) |
| npm | 11.12.1 |
| Electron | 39.1.0 |
| Pi Coding Agent SDK | `@earendil-works/pi-coding-agent`, `pi-agent-core`, `pi-ai`, all exact `0.83.0` |
| Private session host | `PI_SESSION_HOST=coding-agent` set explicitly for the SDK acceptance steps; the product default stays `core` |

`PI_SESSION_HOST=coding-agent` is mandatory for SDK acceptance evidence: a
core-host run is not SDK-host acceptance. The default flip is Task 17 scope
and is not performed here. The environment variable is scoped to the two
Python acceptance steps in CI and to the local acceptance invocation; the
Task 16B baseline and the architecture gate intentionally keep running under
the default core host (a job-wide override makes the baseline fail closed
with `PiRuntimeSelectionError: Pi adapter facts are incomplete`, which is the
correct fail-closed behavior, not a defect).

## Automated commands and results

All commands ran sequentially in the task16c worktree with
`uv sync --frozen --extra dev --extra agent`, root `npm ci`, and
`client` `npm ci` (no lockfile or manifest changes).

| # | Command | Result |
|---|---|---|
| 1 | `$env:PI_SESSION_HOST = "coding-agent"`; `python -m pytest server/tests/test_pi_sdk_acceptance.py server/tests/test_agent_client_v2_acceptance.py -q` | 40 passed, 0 failed, 0 skipped (24 + 16) |
| 2 | `npm run build:pi-runtime` | success (`tsc -p electron/pi-runtime/tsconfig.json`) |
| 3 | `node --test electron/test/pi-coding-agent-sdk-gate.test.js electron/test/pi-coding-agent-product.test.js` | 5 tests, 5 pass, 0 fail (gate 2 + product 3) |
| 4 | Task 16B baseline: `pytest` over `test_pi_cancellation.py`, `test_pi_durable_approval.py`, `test_pi_steering_queue.py`, `test_agent_client_workbench_projection.py`, `test_agent_client_websocket.py`, `test_agent_runtime_unit_of_work.py` | 76 passed, 0 failed, 0 skipped (matches the required floor `76 passed`) |
| 5 | Extended Pi Python regression: explicit deterministic list of all 28 `server/tests/test_pi_*.py` plus `test_agent_client_protocol.py`, `test_agent_client_websocket.py`, `test_agent_client_workbench_projection.py` (no `-k`) | 374 passed, 0 failed, 1 skipped |
| 6 | `pytest server/tests/test_pi_sdk_architecture.py -q` | 29 passed, 0 failed |
| 7 | `python scripts/check_pi_sdk_architecture.py` | pass, 0 blocking findings |
| 8 | Frontend full gate (in `client/`): `npx vitest run` / `npm run lint` / `npm run typecheck` / `npm run build` | see "Frontend gate detail" |
| 9 | `python scripts/check_ci_heavy_consistency.py` | OK (6 excluded targets consistent) |
| 10 | `python scripts/check_pi_runtime_parity_ci.py` | OK |
| 11 | `python scripts/check_pi_sdk_acceptance_ci.py` | OK (blocking job wired) |
| 12 | `pytest server/tests/test_pi_sdk_acceptance_ci_wiring.py -q` | 12 passed, 0 failed |

The single skip in row 5 is
`server/tests/test_pi_resource_manifest.py:240: the current filesystem does
not expose executable mode bits` — an environment-conditional skip on
Windows, unrelated to this task.

### Frontend gate detail

- `npx vitest run`: 71 test files / 532 tests. Under full local parallel
  load the run is flaky on this workstation (first run 11 failed across 5
  files, second run 6 failed across 4 files; all in
  `WorkspaceManager.test.tsx`, `AgentProductPolish.test.tsx`,
  `DesktopRuntimeSection.test.tsx`, `NavigationConsistency.test.tsx`).
  Re-running those four files in isolation passes 36/36. This task changed
  zero files under `client/`, so these are pre-existing load-sensitive
  flakes (`WorkspaceManager.test.tsx` instability was already recorded in
  the Task 15E report), not regressions.
- `npm run lint`: 0 errors, 119 warnings (known `no-explicit-any` advisory
  backlog).
- `npm run typecheck`: 0 errors.
- `npm run build`: success; bundle budget all within limits (largest:
  `vendor-ui` 364.7/430 KiB gzip).

## Acceptance area → test evidence

### Python SDK acceptance (`server/tests/test_pi_sdk_acceptance.py`, 24 tests)

All tests compose the product shape through the existing public
router/provider/repository seams with disposable SQLite, a fake broker, and
a fake Worker/transport. No real model, network, or credential is touched.

| Acceptance area | Evidence |
|---|---|
| Explicit `PI_SESSION_HOST=coding-agent` selection | `test_sdk_host_selection_is_explicit_and_persisted`, `test_invalid_host_selection_fails_closed_before_dispatch` |
| SDK host facts persisted/verified, fail closed on incomplete facts | `test_sdk_host_fails_closed_without_complete_adapter_facts` |
| No-tool turn | `test_no_tool_turn_completes_with_zero_tools` |
| Read turn through the Canonical Tool Gateway | `test_read_turn_returns_content_through_gateway` |
| Large result is a reference, not inline payload | `test_large_read_returns_result_reference_not_inline` |
| Approval-gated write (pause, resume exactly once, rejection) | `test_write_suspends_for_approval_and_resumes_exactly_once`, `test_rejected_write_never_dispatches`, `test_stale_conflicting_approval_fails_closed` |
| Approval-gated command runs once through the boundary | `test_command_requires_approval_and_runs_once_through_boundary` |
| Prompt/context/template/Skill provenance | `test_resource_provenance_covers_context_template_and_skill` |
| Executable extension/package/provider stay disabled | `test_executable_package_and_provider_kinds_are_rejected` |
| Compaction is durable and dispatched to the worker | `test_compaction_is_durable_and_dispatched_to_worker` |
| Retry exhaustion is terminal (no auto-retry loop) | `test_turn_failure_is_terminal_without_auto_retry_loop` |
| Session tree/branch navigation and restore | `test_tree_branch_navigates_and_restores` |
| Steering / follow-up / cancellation | `test_steering_and_followup_are_durable_and_replayed_after_reconnect`, `test_cancellation_is_terminal_and_late_frames_do_not_resurrect` |
| Pending approval restart/recovery, no replayed mutation | `test_worker_reconnect_restores_pending_approval_exactly`, `test_restart_after_committed_approval_never_replays_mutation`, `test_missing_restore_image_fails_closed` |
| Worker disconnect with pending mutation → manual review | `test_worker_disconnect_with_pending_mutation_routes_to_manual_review` |
| Multi-session isolation | `test_multi_session_turns_and_journals_are_isolated` |
| No local Pi JSONL authority (SQLite only) | `test_sqlite_is_the_only_session_authority_no_jsonl` |
| No Node-side model credentials | `test_no_model_credentials_reach_worker_frames_or_journal` |

### Public client acceptance (`server/tests/test_agent_client_v2_acceptance.py`, 16 tests)

All tests go through the public REST ticket endpoint and the
`agent.client.v2` WebSocket boundary (router/gateway/repository seams); no
private function is used as a shortcut.

| Acceptance area | Evidence |
|---|---|
| Ticket one-time use, expiry, replay denial; no credential in URL (ticket rides the subprotocol) | `test_ticket_is_one_time_scoped_and_credential_free` |
| Invalid subprotocol / invalid Origin fail closed | `test_subprotocol_and_origin_are_fail_closed` |
| Cross-owner / cross-session / cross-workspace denial | `test_cross_owner_and_cross_workspace_tickets_are_denied`, `test_frame_scope_mismatch_closes_fail_closed` |
| Duplicate command ID / duplicate idempotency key / identity drift | `test_command_identity_drift_and_duplicate_delivery` |
| Post-commit, pre-receipt crash/retry recovers without second execution | `test_retry_after_post_commit_crash_recovers_without_second_execution` |
| Duplicate event batch / missing batch (gap) / digest mismatch force resync | `test_digest_mismatch_and_invalid_cursor_force_authoritative_resync`, `test_missing_outbox_row_forces_authoritative_resync` |
| Authoritative resync snapshot | `test_client_resync_request_returns_authoritative_snapshot` |
| Slow-consumer backpressure then resync close | `test_slow_consumer_gets_backpressure_then_resync_close` |
| Stale generation / reconnect race fenced | `test_reconnect_race_fences_the_stale_generation_socket` |
| Terminal replay on reconnect | `test_terminal_state_replays_authoritatively_on_reconnect` |
| Multi-session frame isolation | `test_multi_session_frames_stay_isolated` |
| Approval resolves only via persisted session-bound `part_id` | `test_approval_resolves_only_session_bound_part` |
| Public frames never carry JWT / Runtime Token / ticket digest / provider secret / hidden reasoning / absolute private paths | `test_public_frames_never_expose_credentials_or_private_paths` |

### Node product acceptance (`electron/test/pi-coding-agent-product.test.js`, 3 tests)

Uses the installed public SDK (`@earendil-works/pi-coding-agent` 0.83.0)
against controlled fake Python capability boundaries; no real GUI, real
model, or external network.

| Acceptance area | Evidence |
|---|---|
| One `AgentSession` per active session across turns; model stream via Python broker; tool calls via Canonical Tool Gateway; trusted resource/Skill provenance; steering; cancellation; compaction; tree navigation; large result reference | `product composition: one SDK session across turns with gateway tools, provenance, steering, cancel, compaction, and tree navigation` |
| Approval pause/resume survives utility-process shutdown/restart through exact restore | `product composition: approval pause survives utility-process restart through exact restore` |
| Coding-agent selection fails closed when the environment carries provider credentials (no SDK credential store; no Runtime Token to renderer/log) | `product boundary: coding-agent selection fails closed when the environment carries provider credentials` |

No-direct-local-file/shell-authority and SDK-public-surface guarantees are
additionally pinned by the existing gate file
`electron/test/pi-coding-agent-sdk-gate.test.js` (SDK probe proves model,
tool, resource, and session boundaries through public APIs), which this job
runs alongside the product tests.

## CI blocking gate

Job: `pi-sdk-acceptance` in `.github/workflows/ci.yml`:

- `needs: lint`; blocking (no `continue-on-error`, no `|| true`, no
  `--report-only`, no broad `-k`);
- Python 3.11 via `uv sync --frozen --extra dev --extra agent`;
  Node `22.19.0` via `PI_NODE_VERSION` (repo-wide `NODE_VERSION` stays 18);
  root `npm ci` (the SDK gate runs against the repository-root
  `node_modules`);
- runs, by explicit path: `test_pi_sdk_architecture.py`,
  `scripts/check_pi_sdk_architecture.py`, both new Python acceptance files
  (each with step-level `PI_SESSION_HOST: coding-agent`), the Task 16B
  six-file baseline, `npm run build:pi-runtime`, the SDK gate, and the Node
  product acceptance;
- wired by the mechanical guard `scripts/check_pi_sdk_acceptance_ci.py`
  (blocking step in the `lint` job), with regression tests in
  `server/tests/test_pi_sdk_acceptance_ci_wiring.py`. Guard red→green
  evidence: before the job existed the checker failed with
  `[pi-sdk-acceptance-ci] ERROR: pi-sdk-acceptance job is missing` and
  `test_pi_sdk_acceptance_ci_job_is_wired_and_blocking` failed; after the
  job was added the checker reports
  `[pi-sdk-acceptance-ci] OK: blocking pi-sdk-acceptance job is wired` and
  all 12 wiring tests pass.

## Defects found and fixed

The Node product acceptance initially failed red on real product defects
(not artificial constants or bad imports); each fix is minimal and committed
separately:

1. Session maintenance after turn settlement
   (`electron/pi-runtime/coding-agent-host.ts`): `finishTurnOnce()` dropped
   the runner, so post-settle `runtime.compact` / `runtime.navigate_tree`
   could not reach the model runtime (`coding-agent session maintenance
   runner is unavailable` / `runtime transport failed`). Fix: preserve the
   settled turn and rebuild a maintenance runner on demand.
2. Maintenance frame routing (`electron/pi-runtime/worker.ts`): after turn
   settlement the worker rejected model/tool frames
   (`PI_RUNTIME_SESSION_FRAME_REJECTED`) because routing was gated on the
   active turn. Fix: route model/tool frames by session scope so
   maintenance operations for a settled session keep working, while other
   sessions stay isolated.
3. Regression test update
   (`electron/test/pi-coding-agent-compaction.test.js`): the durable
   post-settle compaction regression now spans two turns of context (to
   pass the SDK compaction threshold) and passes the operation id in the
   frame envelope.

No public `agent.client.v2` or private `agent.pi.runtime.v1` protocol, no
database schema/migration, no SDK version, and no private-host default was
changed.

### Review findings fixed after the report (2026-08-15)

The post-completion code review of the Task 16C report found two further
defects in the same seam; both are fixed in follow-up commits on this branch:

4. Sequential maintenance inherited a stale operation id
   (`electron/pi-runtime/coding-agent-host.ts`): `ensureMaintenanceRunner`
   returned early while the runner rebuilt by a previous maintenance command
   was still live, so a second command with no intervening turn (for example
   `runtime.compact` followed by summarized `runtime.navigate_tree`) tagged
   its model traffic with the first command's operation id, which the journal
   would misattribute. Fix: rebuild the adapters whenever the command's
   operation id differs; reuse only on an idempotent retry of the same
   command. Red->green evidence: with the early-return variant the new
   regression observes `['compact-operation-1', 'compact-operation-1']`;
   with the fix it observes `['compact-operation-1', 'navigate-operation-1']`.
   The regression is
   `electron/test/pi-coding-agent-compaction.test.js` ("sequential session
   maintenance tags each command with its own operation id"); the Node suite
   re-ran 13/13 green (gate 2 + product 3 + compaction 8) and the Python
   acceptance re-ran 40 passed under `PI_SESSION_HOST=coding-agent`.
5. Diagnostic logging leftover (`electron/pi-runtime/coding-agent-host.ts`):
   the compaction catch path still carried a
   `console.error("DIAGNOSTIC compaction failure:", ...)` debug line from the
   defect-1 investigation. Replaced with a stable
   `coding-agent compaction failed:` prefix that still surfaces the
   underlying error (the thrown error is intentionally generic).

## Capabilities that already passed on first run

The public client boundary (ticket scoping, subprotocol/Origin checks,
cross-owner/workspace denial, resync/backpressure semantics) and the Python
SDK composition for no-tool/read/approval turns already behaved as
contracted: those acceptance tests passed on their first execution against
the unmodified production seams. They are retained as regression evidence;
no production code was changed to make them pass. The first-run failures
were concentrated in the post-settlement maintenance defects above and in
the missing CI wiring.

## Known limitations

- Acceptance uses fake broker / fake Worker / disposable SQLite; it proves
  the composed contract, not real model throughput or a clean desktop.
- The full frontend Vitest suite is load-flaky on this workstation (see
  Frontend gate detail); the four affected files pass deterministically in
  isolation. Zero `client/` files were modified by this task.
- The single Windows-environment skip is documented above.

## Explicitly incomplete (Task 16D/16E scope)

- Real local model run.
- Real hosted model run.
- Clean Windows desktop smoke.
- Real Worker process kill/restart (acceptance uses controlled restart
  boundaries, not OS-level kills).
- Real network/process capture.
- Backup/restore rehearsal (Task 16E).

## Conclusion

- Task 16C automated acceptance complete: the three acceptance artifacts,
  the blocking `pi-sdk-acceptance` CI job, and the mechanical wiring guard
  are in place and green under `PI_SESSION_HOST=coding-agent`.
- Task 16 product acceptance remains incomplete: the Task 16D/16E items
  above are unproven.
- This document does not authorize Task 17 (private host default flip,
  legacy state clear, or SSE removal).
