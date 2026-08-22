# Agent Coding Workbench implementation plan

Date: 2026-08-19
Implementation base: `task17-pi-sdk-default-cutover@dce69528`
Working branch: `codex/agent-coding-workbench`

## Outcome

Replace the card-oriented Pi page with a desktop-only, conversation-driven
coding workbench whose interaction model matches the supplied Codex Desktop
reference:

- `/agent` and `/agent/:sessionId` are immersive routes without the platform
  Sidebar or Header.
- A Workspace-grouped task rail is on the left.
- A continuous conversation and execution feed is in the centre.
- A live Git Review Dock is on the right.
- A fixed composer supports prompt, steering, and cancel.
- Refresh, WebSocket reconnect, and Electron restart restore the same task.

Visual similarity alone is not sufficient. Assistant commentary/final text,
commands, tests, plans, approvals, and changes must be backed by durable public
events or the real Git working tree. Placeholder or mock production state is
not an acceptable substitute.

## Non-negotiable boundaries

- Keep one public `agent.client.v2` WebSocket. Do not add Agent SSE, a second
  public socket, or a DeepAgents fallback.
- Keep `agent.pi.workbench.projection.v2`; add strict, versioned event payloads
  rather than changing the top-level projection.
- Python owns public events, authorization, approvals, Git policy, history,
  and recovery. Electron runs the Coding Agent SDK and emits bounded private
  facts. React only consumes public facts and read-only REST data.
- Reasoning, thinking, model grants, credentials, absolute host paths, and
  internal exceptions must not enter public frames, history, or logs.
- Approval uses the persisted session-bound `part_id`.
- Git review reads the real Workspace repository. Timeline events provide
  navigation, never Git truth.
- First release is desktop, local Git, and one Build agent. It excludes mobile
  workflow, subagent orchestration, interactive PTY, remote Git/PR operations,
  merge/rebase/cherry-pick/amend/tag, and arbitrary reset.

## Phase A — freeze contracts

- Record this plan, ADR-0021, and the Task 16D owner waiver.
- Add red tests for deep links, durable assistant text, history paging,
  server-authoritative Workspace task navigation, Git authority, and the
  single-transport boundary.
- Prove each test fails because the capability is absent, not because the test
  is malformed.

Gate: contract tests accurately describe the missing product behaviour.

## Phase B — conversation, history, and explicit plans

- Add bounded private assistant delta/completed/turn-completed facts from the
  Coding Agent SDK host.
- Persist sanitized user, assistant, command, test, diff, Git, and plan events
  in the existing journal/public outbox.
- Add exact Python and TypeScript decoders for the versioned public payloads.
- Add authorized, cursor-based timeline history from the public outbox.
- Add a canonical `workflow.update_plan` tool with at most twelve steps and at
  most one `in_progress` item.
- Preserve reducer-commit-before-ACK and reconnect/resync invariants.

Gate: prompt, commentary, final response, and plan survive refresh, reconnect,
and process restart without leaking private data.

## Phase C — Workspace Git authority

- Add `WorkspaceGitService` using the registered canonical Workspace root.
- Add bounded status, diff, and local commit read APIs.
- Add typed stage, unstage, branch-create/switch/delete, commit,
  discard-paths, and recovery-restore operations.
- Apply approval policy consistently to Agent tools and UI actions.
- Extend the mutation ledger with HEAD, branch, index fingerprint, exact file
  scope, tracked backups, bounded untracked backups, and reverse recovery.
- Capture Git fingerprints around approved generic commands and require manual
  review when undeclared index/ref changes occur.

Gate: no dangerous Git mutation runs without its authoritative approval; every
completed destructive mutation has a verifiable recovery path.

## Phase D — immersive shell and task navigation

- Add route-prefix immersive layout and `/agent/:sessionId` deep links.
- Build resizable/collapsible left, centre, and right panels for desktop.
- Add paginated Workspace/task navigation with search, pin, rename, archive,
  and restore backed by server facts.
- Make new-task flow Workspace-first and create the Session only on first send.
- Preserve the initial draft and idempotent create/prompt identities on error.

Gate: a refreshed deep link restores the same authorized task; local storage
contains layout preferences, not task truth.

## Phase E — conversation feed, composer, and Review Dock

- Render a continuous document feed for user text, commentary/final text,
  plans, commands/tools, tests, diffs, approvals, recovery, and errors.
- Incrementally update only the active assistant block. Window older history,
  follow the bottom only when the reader is already there, and expose a new
  content affordance otherwise.
- Add the fixed composer with prompt/steering/cancel, context labels, draft
  recovery, keyboard access, focus recovery, and reduced motion.
- Add Overview, Changes, Terminal, and Approval dock views. Approval has the
  highest alert priority; user-pinned views are not stolen and focus remains
  in the composer.
- Refresh Git on focus, tool completion, Git receipt, and bounded active-task
  polling; reduce/stop polling in the background or terminal state.

Gate: the complete task workflow uses real public events and Git data, with no
legacy UI types, placeholder assistant messages, or production mocks.

## Phase F — integration and acceptance

Use a disposable Workspace and user-data root to verify new task creation,
multi-turn commentary/final output, file edits, tests, live diff, stage,
unstage, commit approval, local branches, discard/recovery, reconnect,
Electron restart, external-editor changes, long history, and hygiene.

Required gates include focused and full frontend tests, typecheck, lint, build,
focused backend suites, Electron desktop tests, architecture checks,
`git diff --check`, bundle budget, accessibility, and a visual screenshot
comparison against the user-supplied target.

Task 16D remains waived/deferred. Acceptance of this workbench must describe
that release limitation and must not upgrade Task 16D to PASS.
