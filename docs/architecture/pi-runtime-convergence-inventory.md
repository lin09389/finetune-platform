# Pi Runtime Convergence Inventory — Phase A Freeze

> **Phase F implementation (2026-08-27, appended):** the Phase E baseline
> `b90e7dc` now has a reviewed, separately committed Phase F implementation
> on `codex/pi-runtime-convergence-phase-f` (not merged by this task).
> Python selects bounded user/Workspace memory read-only, freezes it atomically
> per admitted turn, and supplies it to Pi as request-only low-trust user data.
> Recovery uses the frozen image, not a fresh search. See
> `pi-memory-context.md` and `../acceptance/pi-memory-phase-f-2026-08-27.md`
> for exact evidence and the independently reproduced baseline test failures.
> Older "Phase E–I have not started" notes below are historical snapshots.
> Phase D's grep blocker and Task 16D's waived/not-pass status are unchanged.

> **Phase B outcome (2026-08-22, appended):** every residual recorded below
> has been deleted or repaired on branch `codex/pi-runtime-convergence-phase-b`
> (baseline `4190783`): B0 completed the worker frame directions
> (`worker_registry.py`, commit `100cc5d`); B1 fixed the session model-grant
> teardown in `worker.ts` (`a648b4a`); B2 deleted the legacy core host
> (`turn-host.ts`, `bc56af0`) and moved `PI_RUNTIME_ADAPTER_FACTS_KEY` to
> `electron/pi-runtime/runtime-adapter-facts.ts`; B3 deleted the dormant
> model broker execution chain — `model_broker.py`, `session-runner.ts`,
> `platform-model-runtime.ts` (`PlatformModelFact` moved to
> `native-model-runtime.ts`, sdk-probe now verifies the native grant path,
> and an ownerless `model.sample` fails closed with close code 4406)
> (`787b960`); B4 removed the unreachable Agent global-stream reducer state
> (`d5e7e61`). `server/tests/test_pi_runtime_convergence.py` is 11/11 green
> and the checker's `EXPECTED_CONVERGENCE_FINDINGS` baseline is empty:
> standard and `--audit` runs both report 0 blocking / 0 expected / 0 STALE,
> and any PI009–PI011 finding blocks immediately. The sections below are the
> historical Phase A snapshot and are intentionally not rewritten. Task 16D
> remains **WAIVED / DEFERRED — NOT PASS**.

> **Phase D status (2026-08-23, current branch): PARTIAL — BLOCKED BY PINNED
> SDK OPERATIONS SEAM (grep only).** `read`, `ls`, `find`, `write`, `edit`, and
> `bash` now have Gateway-backed Pi-native definitions. `MIGRATED_NATIVE_FAMILIES`
> is `read, ls, find, write, edit, bash`; `workspace.grep` remains the
> projection-driven Python definition because the pinned 0.83.0 grep factory
> still performs matching with local `ensureTool("rg", true)` + `spawn` even
> when its context-read operations are injected. The production adapter never
> calls `createGrepToolDefinition`, and PI007 blocks future references in both
> the adapter and `sdk-probe.ts`. Task 16D remains **WAIVED / DEFERRED — NOT
> PASS**; Phase E–I have not started.

> **Phase D restore correction.** The previous handover's §5 diagnosis of an
> `initialize()` hang was wrong. Commit `679f282` established the actual root
> cause: a Gateway invocation used synthetic `native-op-1` while the restored
> assistant tool call carried the model's `call-write-1`; the exact protocol
> check rejected the mismatch before `host.restore()`. `AsyncLocalStorage`
> now carries the real SDK `ToolDefinition.execute(toolCallId)` identity across
> the operations seam, while platform-internal result paging keeps its separate
> identity. The worker-B restore wait is scoped to its restore operation, so an
> old worker-A frame cannot satisfy it. The untracked main-worktree handover is
> intentionally not modified; this tracked inventory and the tests supersede
> its stale suspicion.

Baseline: `codex/agent-coding-workbench@5d53425` (Task 17 / Coding Workbench
accepted for local development preview). This document is the inventory behind
`server/tests/test_pi_runtime_convergence.py` and the PI009–PI011 rules in
`scripts/check_pi_sdk_architecture.py`. Phase A changes no production code.

Task 16D remains **WAIVED / DEFERRED — NOT PASS** (see
`docs/acceptance/task16d-owner-waiver-2026-08-19.md`). Nothing here relabels
local-preview evidence as production acceptance.

## 1. Already complete — do not re-plan for deletion

| Boundary | Evidence |
| --- | --- |
| Agent legacy SSE client removed | `client/src/utils/agentSessionStream.ts` absent; no `new EventSource(` under `client/src/agent/` |
| Agent legacy SSE server endpoints removed | no `text/event-stream` / `StreamingResponse` in `server/api/agent_sessions.py`, `server/api/agent_client.py`, or `server/agent_runtime/*.py` |
| Single public Agent realtime transport | `agent.client.v2` WebSocket at `server/api/agent_client.py` (`/agent-client/ws`, one-time ticket + `websocket_path`); client owner is `client/src/agent/transport/piClientTransport.ts`; no EventSource in the agent tree |
| Pi Build host fixed to `coding-agent` | `pi_provider.py::_session_host()` allowlist `_PI_SESSION_HOSTS == {"coding-agent"}`; `worker.ts::sessionHostFromEnvironment()` rejects `core`/unknown |
| No DeepAgents fallback behind the Pi runtime | `pi_provider.py` / `websocket.py` import no langgraph/deepagents/runtime-factory modules |
| No Node-side provider credentials | `electron/pi-runtime/*.ts` touch `process.env` only through the `PI_RUNTIME_*`/`PI_SESSION_HOST` allowlist; `worker.ts::assertMinimalEnvironment()` rejects credential-shaped env vars at startup |
| Training / Evaluation SSE retained (other domains) | `server/api/training.py` (`/progress/stream`, `/v2/events/stream`, `/logs/stream/{task_id}`, plus `/v2/ws/{task_id}` WS), `server/api/evaluation.py` (`stream_evaluation_run`); client consumers in `client/src/services/api.ts` |

The agent terminal WebSocket (`/agent-terminals/{id}/ws`,
`server/api/agent_terminals.py`, opened by `AgentTerminalPanel.tsx`) is
terminal I/O, not an Agent session realtime channel; it is outside the
cutover. Cloud Chat streaming SSE (`server/api/cloud_chat.py`) is likewise a
separate domain.

## 2. Real residuals at the baseline (Phase A red tests)

### 2.1 Legacy core turn host — PI009

- `electron/pi-runtime/turn-host.ts` still exists (`PiTurnHost`, plus
  `PI_RUNTIME_ADAPTER_FACTS_KEY` / `isPiRuntimeAdapterFacts`).
- `electron/pi-runtime/worker.ts:21` imports `PiTurnHost`; keeps
  `activeTurnHost`, `createCoreTurnHost` (worker.ts:770),
  `closeActiveTurnHost` (worker.ts:774), and the entire non-coding-agent
  dispatch branch after the `sessionHost === "coding-agent"` early return
  (worker.ts:449–559). Since host selection only ever returns `coding-agent`,
  the branch is unreachable dead code.
- `electron/pi-runtime/coding-agent-host.ts:56` value-imports
  `PI_RUNTIME_ADAPTER_FACTS_KEY` from `./turn-host` — this constant must move
  before `turn-host.ts` can be deleted.
- Test consumers of the core host: `electron/test/pi-runtime-intervention.test.js`;
  package policy expects `dist/turn-host.js` (`electron/test/package-policy.test.js`,
  `scripts/desktop/inspect-package.mjs`).

### 2.2 Model broker execution chain — PI010

Producer / dispatcher sites (the deletion targets):

- `server/agent_runtime/model_broker.py` — Python-authoritative model stream
  bridge; emits `model.delta` / `model.completion` / `model.error`.
- `server/agent_runtime/websocket.py` — imports `ModelBroker` (line 29),
  constructs it in `register_runtime_routes` (line 300), dispatches
  `MODEL_SAMPLE` frames to `handle_model_sample` (line 508), stores
  `app.state.pi_model_broker` (line 570).
- `server/agent_runtime/pi_provider.py` — accepts and stores an injected
  broker (`model_broker` ctor param, `self._model_broker`, line 554) and
  cancels in-flight samples through it (lines 1142–1147).
- `electron/pi-runtime/session-runner.ts` — Node-side `model.sample` producer
  (`PiSessionRunner.openStream`, line 376) and `model.*` consumer. Imported by
  `coding-agent-host.ts` (line 52) and `turn-host.ts` (line 23). In the
  coding-agent host the runner is constructed per turn but its broker
  `streamFn` is never wired into the SDK session (the native runtime from the
  session grant is); it survives only as a `model.*` frame sink and
  maintenance-turn flag, with a stale comment claiming maintenance still needs
  the broker.
- `electron/pi-runtime/platform-model-runtime.ts` — Task 9 platform-model
  adapter wrapping the broker `streamFn`. Production only imports the
  `PlatformModelFact` type and `PLATFORM_MODEL_SCHEMA_VERSION` constant from
  it (`coding-agent-host.ts:21-22`); the `PlatformModelRuntime` class has no
  production consumer.
- Non-production dependent: `electron/pi-runtime/sdk-probe.ts` (SDK gate
  harness, excluded from the packaged app) builds a fake broker harness from
  `PiSessionRunner`; Phase B must rework it before `session-runner.ts` can be
  deleted.
- Broker tests to delete/adapt with the chain: `server/tests/test_pi_model_broker.py`,
  `server/tests/test_pi_no_tool_turn.py`, parts of
  `server/tests/test_pi_runtime_websocket.py`, and the electron
  session-runner / adapter / resource tests listed in the plan.

Adjacent journal surface (not broker imports, decide during Phase B):
`server/agent_runtime/unit_of_work.py`, `server/agent_runtime/repository.py`,
and `server/agent_runtime/approval_resume.py` persist/replay `model.*` events
generically.

### 2.3 Session model-grant teardown — PI011

`electron/pi-runtime/worker.ts`:

- `modelGrants.set` on the `model.grant` frame (line 569); the only release
  today is `modelGrants.delete` on `runtime.close_session` (line 637).
- `removeCodingHost()` (line 744) drops the host on turn/restore failure
  paths without releasing that session's grant.
- `closeAllCodingHosts()` (line 754) — used by worker close and every
  disconnect/reconnect path — never clears `modelGrants`; stale in-memory
  grants outlive their sessions across reconnects.

### 2.4 Unreachable legacy global-stream reducer semantics

`client/src/agent/runtime/agentRuntime.ts` still defines the SSE-era actions
`global_stream_event` / `global_connection_changed` and state
(`globalConnection`, `unreadSessionIds`, lines 78–96) plus their reducer
cases. Production only imports the `RecentAgentSession` type from this
module; the Pi Workbench state lives in `piWorkbenchRuntime.ts`, and no
production dispatcher emits these actions.
`client/src/agent/components/AgentSessionRail.tsx` reads the forever-idle
`globalConnection` / `unreadSessionIds` fields and must be cleaned with them.

## 3. Reserved private-protocol frames — retained on purpose

The `agent.pi.runtime.v1` frame definitions and decoders for `model.grant`,
`model.delta`, `model.completion`, `model.error`, and `model.sample` stay in
`server/agent_runtime/protocol.py`, `electron/pi-runtime/protocol.ts`, and
`server/agent_runtime/fixtures/agent.pi.runtime.v1.golden.json`
(`test_private_v1_reserved_model_frame_decoders_are_retained` pins this).
Removing reserved frame types or introducing v2 is the separate ADR decision
(plan Phase H). Producer/dispatcher removal (Phase B) is judged independently
from decoder retention — the PI010 rule flags only producer/dispatcher sites.

`model.grant` itself is live Task 16F surface (session-scoped credential
push) and is not part of the deletion candidates.

## 4. DeepAgents live consumers (do not blind-delete in Phase B)

- `server/agent_session/runtime_factory.py` — defines
  `DeepAgentsRuntimeFactory` / `build_runtime`.
- `server/agent_session/project_chat.py` — `DeepAgentsProjectChatRunner`
  (Cloud Chat / Project Chat read-only path; ADR-protected until Task 18A).
- `server/agent_session/service.py` — holds `DeepAgentsSessionRunner` for
  explicit legacy/rollback sessions (never selected for Pi Build).
- `server/agent_session/async_subagents.py` — legacy subagent path.
- `server/tool_platform/adapters/deepagents.py` — tool-contract enforcement
  capability (imported by `server/agent_runtime/tool_bridge.py`); not a
  runtime fallback.

Phase C of the plan classifies these into retain/migrate matrices before any
removal.

## 5. Discovered baseline defect (pre-existing, not introduced by Phase A)

At `5d53425`, importing `server/agent_runtime/worker_registry.py` raises
`RuntimeError: agent.pi.runtime.v1 frame directions must be exhaustive and
disjoint`: commit `678758e` added `ASSISTANT_TEXT_DELTA` /
`ASSISTANT_MESSAGE_COMPLETED` to the `FrameType` enum (and to
`worker.ts`'s direction sets) but not to `worker_registry.py`'s
`PYTHON_TO_PI_FRAME_TYPES` / `PI_TO_PYTHON_FRAME_TYPES`, so the import-time
exhaustiveness guard fires (30 directed vs 32 enum members).

Consequences verified on a pristine worktree of `5d53425` (no Phase A
changes): `server/tests/test_pi_runtime_websocket.py` and
`server/tests/test_pi_sdk_default_cutover.py` abort pytest collection with
INTERNALERROR, as does any module importing `agent_runtime.websocket`,
`agent_runtime.pi_provider`, or `agent_runtime.worker_registry`. Phase B must
fix `worker_registry.py` (add the two assistant members to
`PI_TO_PYTHON_FRAME_TYPES`) before the plan's B5/I1 gates can run.

## 6. Phase A scope confirmation

Phase A modifies only `server/tests/test_pi_runtime_convergence.py`,
`server/tests/test_pi_sdk_architecture.py`,
`scripts/check_pi_sdk_architecture.py`, and this document. No production
implementation, protocol golden fixture, dependency manifest, lockfile,
Docker configuration, ADR, or acceptance report was touched, and no real
Agent session, database, or Electron userData was read or migrated. The five
red tests in `test_pi_runtime_convergence.py` are the intended Phase A
result; the standard `scripts/check_pi_sdk_architecture.py` run stays green
via the `EXPECTED_CONVERGENCE_FINDINGS` baseline — a per-finding multiset
keyed by `(rule_id, path, site)` with expected counts, so each of the 13
residual findings is recorded individually: an occurrence beyond the
recorded count, a new site, or a new file blocks immediately, and a missing
site is reported as STALE — and `--audit` reproduces the red light on
demand.

## 7. Phase D native tool convergence record

Phase D is append-only on top of the Phase B/C branch. The independently
reviewed commits are:

| Commit | Scope |
| --- | --- |
| `679f282` | Preserve the real SDK/model `toolCallId` through native operations and exact restore; correct the stale worker-frame diagnosis. |
| `00b3faa` | Enable native `edit`; SDK owns edit application and diff metadata, Python Gateway owns whole-file `workspace.write_file`, approval, ledger, and mutation. |
| `245c2a2` | Enable native `bash`; Python Gateway owns command execution, with Node-side env suppression, timeout clamping, pre-bounded output, and no local shell. |
| `77cd4bc` | Freeze the projection-driven `workspace.grep` boundary and standard-checker blocking regression. |

The seven-factory contract and runtime evidence live in
`docs/architecture/pi-native-tool-factory-contract.md` and the two Electron
test suites named there. No public `agent.client.v2`/transport/protocol,
frontend, dependency, lockfile, SSE, DeepAgents, core-host, or model-broker
surface was changed by Phase D. The only unfinished native factory is grep,
and it is intentionally blocked rather than shimmed around the pinned SDK.
