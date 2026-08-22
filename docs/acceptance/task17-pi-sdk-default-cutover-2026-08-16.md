# Task 17 Pi SDK default cutover handoff

Date: 2026-08-16
Branch: `task17-pi-sdk-default-cutover`
Base: `bb421697c8d6997163aa238e6e3476ff65ffb33b`
Status: **IMPLEMENTATION-READY / OWNER-WAIVED FOR LOCAL PREVIEW**

This is an implementation and handoff record, not evidence that Task 16D
passed. Task 16D remains partial and is explicitly waived/deferred by the
project owner for a local development preview; see
`task16d-owner-waiver-2026-08-19.md`. The waiver does not authorize a real-state
apply and does not claim production readiness.

## Prerequisite gates

- Task 16D (`task16d-pi-real-desktop@8d383a3`) is **PARTIAL PASS**. The local
  native model and packaged startup passed, but the disposable hosted
  credential returned HTTP 401 and the complete real GUI/failure matrix was
  not completed (prompt, two isolated sessions, Worker kill/restart, live
  approval recovery, and public-socket interruption/replay remain blocked).
- Task 16E (`task16e-pi-backup-restore-rehearsal@e17c6a8`) is **PASS for the
  disposable rehearsal**. Its backup, read-only verification, scoped clear,
  rollback, restore, and unrelated-data preservation evidence was run only on
  pytest-owned temporary databases.
- Because Task 16D is not complete, ADR-0015 and ADR-0017 remain Proposed for
  production release. The owner waiver only permits local-preview integration.
  No real `app.db`, Electron `userData`, Workspace, model, dataset, RAG, or
  checkpoint data was opened, cleared, moved, or restored by this worktree.

## Task 17 implementation facts

- Python and Electron default `PI_SESSION_HOST` to `coding-agent`; `core` is
  rejected rather than used as a runtime fallback, and missing runtime/model
  facts fail closed.
- Pi Build uses one authenticated `agent.client.v2` WebSocket. Agent SSE
  routes and query-token stream code are absent from the Agent session
  production path; Training and evaluation SSE remain separate consumers.
- The disposable backup tool is Task 17-labelled (`task17-backup-restore-v1`)
  and remains dry-run/quiesce/manifest/read-only-verify/scoped-clear/restore
  gated. It is not a command to apply against real user state.

## Frontend production import-closure inventory

The active `/agent` production chain is:

`App.tsx` → `agent/workbench/AgentWorkbenchRoute.tsx` →
`agent/workbench/PiAgentWorkbench.tsx` → `runtime/usePiWorkbench.ts` →
`runtime/piWorkbenchController.ts` → `transport/piClientTransport.ts`.

The following legacy Agent SSE closure was deleted rather than replaced by a
compatibility shim:

- `client/src/agent/transport/agentTransport.ts`
- `client/src/agent/runtime/useAgentWorkbench.ts`
- `client/src/agent/workbench/AgentWorkbenchPage.tsx`
- `client/src/agent/commands/agentCommands.ts`
- `client/src/utils/agentSessionStream.ts` (already removed by the earlier
  Task 17 implementation)

`AgentWorkbenchRoute` has no legacy `transport` prop and no legacy renderer
branch. Non-Pi identity is fail-closed with a visible disabled-session state;
it never starts SSE. Neutral presentation and routing helpers that do not
import the removed transport remain available for future Pi/Codex composition,
including `workbench/AgentWorkbenchShell`, `AgentRunTimeline`, `AgentTaskComposer`,
`AgentWorkspaceView`, `AgentTerminalDock`, `AgentAttentionRail`, and
`agent/commands/nextActionRouting.ts`.

The inventory also confirms that unrelated consumers remain outside this
closure: Training and evaluation `EventSource` paths stay in their service
modules, and server-side DeepAgents/Cloud Chat consumers are not removed in
Task 17. Their migration/removal is Task 18 scope.

## Task 16E integration and merge recommendation

Task 16E and Task 17 both add
`server/scripts/backup_and_clear_legacy_agent_state.py` and
`server/tests/test_backup_and_clear_legacy_agent_state.py`. The Task 16E
versions carry the disposable rehearsal at `2d9d0eae`; Task 17 carries the
same canonical tool with the operation/CLI identity changed to Task 17 and
additional cutover assertions. Merging both additions blindly would create an
add/add conflict and risks retaining the stale `task16e` operation label.

Recommended append-only order:

1. Review and merge Task 16E first, preserving its acceptance artifact and
   disposable-only safety boundary.
2. Integrate Task 17 after that merge without rewriting either branch history;
   resolve the duplicate script/test files once, retaining one canonical
   implementation and applying the Task 17 operation/CLI/test delta.
3. Do not double-merge the two duplicate additions and do not mark the ADRs or
   perform real apply until Task 16D is independently complete.

## Acceptance boundary

The deterministic implementation gates can be green while production release
stays blocked. The 2026-08-19 owner waiver removes the local-preview
integration block but does not remove the production release block. Required
production evidence remains the hosted credential repair and missing live
clean-desktop matrix, followed by an explicitly authorized operational
decision for any real-state apply. This worktree is safe to integrate for the
preview; it is not a final production cutover.
