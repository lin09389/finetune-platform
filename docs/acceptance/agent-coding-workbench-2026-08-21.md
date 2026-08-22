# Agent Coding Workbench acceptance

Date: 2026-08-21
Branch: `codex/agent-coding-workbench`
Status: **PASS for local development preview**

## Outcome

The previous card-oriented Pi page is replaced by an immersive, desktop-first
coding application on `/agent` and `/agent/:sessionId`:

- the platform Sidebar, Header, and contextual toolbar are absent;
- the left rail is a service-authoritative Workspace task index with search,
  pin, rename, archive, restore, new task, and deep-link navigation;
- the centre is a continuous, virtualized conversation/execution document;
- the fixed composer supports initial prompt, follow-up/steering, cancel,
  draft restoration, keyboard focus, and connection-aware disabled states;
- the Review Dock exposes overview, real Workspace Git changes/diff, bounded
  command output, approval, typed Git actions, and recovery points.

The result deliberately follows the supplied Codex Desktop reference through
information hierarchy, dense dark surfaces, quiet borders, full-height panes,
conversation-first interaction, and review beside the task. It does not copy
branding or introduce gradients, decorative glass, fake terminal state, or
mock production data.

## Authority and recovery facts

- `agent.client.v2` remains the only public real-time transport. No Agent SSE
  or fallback runtime was added.
- Durable user messages, assistant deltas/completions, turn completion,
  commands, tests, plans, diff, and Git events are exact-field public facts.
- The history endpoint pages authorized public outbox data; the 10,000-event
  renderer test confirms that the DOM remains windowed.
- Python's Workspace registry resolves the canonical repository root. Clients
  cannot submit arbitrary working directories, absolute paths, `.git` paths,
  escaping links, or unbounded output.
- Typed Git mutations share one policy surface across Agent tools and the UI.
  Commit with pre-existing staged work, dirty switching, deletion, discard,
  and restore require the persisted session-bound approval `part_id`.
- Destructive operations use bounded, checksummed recovery points and a reverse
  recovery point. Direct Git write verbs in the generic command path are
  rejected.
- Visible assistant text crosses the private Electron boundary as bounded
  `assistant.text.delta` and `assistant.message.completed` facts. The Python
  and TypeScript `agent.pi.runtime.v1` golden now covers all 32 frame types.

## Acceptance evidence

### Frontend

- Focused Pi/Coding Workbench regression: **12 files, 152 passed**.
- Full Vitest suite: **72 files, 524 passed**.
- `npm run typecheck`: pass.
- `npm run lint`: pass with the repository's existing warning-only baseline
  and no errors.
- `npm run build`: pass; bundle budget pass.
- Agent route bundle: **26.4 KiB gzip / 45 KiB budget**.

### Backend and runtime

- Focused public event, projection, Git, tool, and API suites:
  **53 passed**.
- Pi runtime protocol suite: **61 passed**.
- Electron desktop suite: **125 passed, 1 historical spike skipped**.
- `scripts/check_pi_sdk_architecture.py`: **0 blocking findings**.
- Focused Ruff gate on all changed production Python and new service/protocol
  tests: pass.

### Real browser review

Headless Chromium rendered the production Vite application with controlled
API facts, not a separate mock component:

- 1536 x 960: full viewport workbench; rail 268 px; Review Dock 390 px; centre
  fills the remaining width; no horizontal overflow;
- 960 x 800: bounded three-pane desktop layout with no horizontal overflow;
- below 860 px: CSS collapses to the compact rail and hides the Review Dock;
- the composer shows a real `:focus-visible` state;
- no page-level JavaScript errors occurred;
- the Agent route suppresses the redundant global backend-disconnect toast and
  leaves connection/recovery status inside the workbench.

Temporary browser fixture code, screenshots, and dependency junctions were
removed after inspection and are not part of the product or commit.

## Defects found and closed during acceptance

- `react-virtuoso`'s initial-index path left the jsdom item list hidden. Initial
  bottom positioning now uses the mounted handle; route ordering and 10,000
  item windowing have independent coverage.
- A stale Task 15E accessibility assertion revealed that the status text had
  changed the task button's accessible name. The exact task title is restored
  as the accessible name while the status remains visible.
- Full-suite resource contention exposed two 5-second end-to-end test flakes;
  only those interaction tests now have a 15-second budget.
- The private runtime golden still expected 30 frame types after assistant
  streaming was added. Both language gates now require and accept 32.
- Visual review found duplicate disconnected-backend toasts and inherited
  serif headings; both were corrected before the final gate run.

## Release boundary

Task 16D remains **WAIVED / DEFERRED — NOT PASS**. This acceptance is for a
local development preview and does not claim hosted-provider, complete live
kill/restart, network-capture, or production-release evidence. It also does not
authorize clearing or restoring real user data.

The separate future gaps identified by the owner—expanding Pi resources beyond
`AGENTS.md`, injecting memory, and providing a headless non-Electron host—are
runtime architecture work and were not silently folded into this frontend
workbench acceptance.
