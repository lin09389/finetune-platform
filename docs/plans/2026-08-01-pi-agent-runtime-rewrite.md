# Pi Agent Runtime Rewrite Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replace the complete DeepAgents/LangGraph Build execution path with a Pi Coding Agent SDK session host only after durable recovery, security, Windows packaging, and product-parity gates are proven.

**Architecture:** Tasks 1–8 established the Python-authoritative runtime protocol, journal, Tool Gateway, approval, mutation, intervention, and cancellation boundaries around Pi Core. From Task 8.5 onward, the supervised TypeScript worker adopts `@earendil-works/pi-coding-agent` as the sole live Build Session host, reusing its prompt assembly, resource loading, skills, compaction, retry, session events, and tree semantics. Python remains the capability plane for model access, Tool Gateway, Workspace policy, training, inference, RAG, and GPU work. Pi local filesystem/shell operations, credential stores, unrestricted extensions, packages, and JSONL persistence are replaced by platform adapters. The Agent journal always has exactly one writer; Python and TypeScript never dual-write authoritative state.

**Tech Stack:** Python 3.11, FastAPI WebSocket, Pydantic v2, SQLite, TypeScript/Node, `@earendil-works/pi-coding-agent` 0.83.x, `@earendil-works/pi-agent-core` 0.83.x, Electron, React 18, pytest, Vitest.

---

## Execution rules

- ADR-0015 and ADR-0017 remain **Proposed** and ADR-0011 remains **Accepted** until the revised Task 16 acceptance passes.
- Task 0 is a stop/go gate. Do not start production runtime work if any Spike criterion fails without an approved redesign.
- Build only. Train/Hybrid Agent creation stays disabled during migration; standalone training remains untouched.
- A session uses exactly one loop. Never nest or simultaneously run Pi and DeepAgents for one session.
- Pi starts with `toolExecution: "sequential"`. Parallel execution is deferred.
- Through revised Task 18, Python is the sole runtime-token issuer/verifier and the sole durable fact source. Revised Task 20 may transfer only the Agent-store writer under ADR-0016's exclusive handoff.
- Every accepted command is committed before acknowledgement through one runtime UnitOfWork.
- No mutating tool is enabled before the mutation ledger and durable approval resume pass.
- No frontend protocol rewrite begins before Tasks 4–7 pass.
- Pi Coding Agent stays opt-in until revised Task 16 acceptance. Default cutover and session clearing happen only in revised Task 17.
- The TypeScript writer transfer begins only in revised Task 19, after revised Task 18 removes legacy runtimes.
- TypeScript control-plane migration uses replay parity and an explicit exclusive-writer handoff. Shadow readers may compare state; shadow writers are forbidden.
- Each task follows TDD, focused regression, `git diff --check`, and an atomic commit.
- Use the untracked nested `pi/` checkout as a read-only upstream reference; never stage, modify, delete, or vendor it.
- From Task 8.5 onward, reuse Pi Coding Agent SDK public APIs instead of copying its source. Use Pi's native prompt/resource/skill/compaction/session behavior, but inject platform-owned model and tool adapters.
- Pi built-in local filesystem and Bash operations, Pi auth/model credential files, unrestricted package/extension execution, and Pi JSONL as a second durable authority remain forbidden.
- New Pi Build sessions do not run the platform Goal Planner, Phase Controller, typed WorkUnit orchestrator, or legacy async subagent decision tools. Their old persisted facts remain readable for audit only until final session clearing.

## Milestone 0 — Feasibility and decision gate

### Task 0: Prove the four high-risk Pi integration facts

**Status:** Completed on 2026-08-02 by commits `91ede1e` and `683d98e`. Pi loop proofs passed 3/3; the Windows Electron proof passed 1/1 with Electron 39.1.0 / Node 22.21.1. The repository's current Electron 28.3.3 / Node 18.18.2 is a recorded NO-GO for Pi and must be upgraded in Task 3.

**Files:**
- Create: `experiments/pi-runtime-spike/package.json`
- Create: `experiments/pi-runtime-spike/src/worker.ts`
- Create: `experiments/pi-runtime-spike/src/fake-python-broker.ts`
- Create: `experiments/pi-runtime-spike/test/model-stream.test.ts`
- Create: `experiments/pi-runtime-spike/test/approval-restart.test.ts`
- Create: `experiments/pi-runtime-spike/test/sequential-tools.test.ts`
- Create: `electron/test/pi-utility-process-spike.test.js`
- Create: `docs/acceptance/pi-runtime-feasibility-spike.md`

**Step 1: Pin the upstream evidence**

Record the Pi commit/package version, Node engine, `agentLoopContinue()` restriction, default parallel-tool behavior, hook semantics, and Windows runtime assumptions. Do not edit `package.json` or upgrade Electron yet.

**Step 2: Write four failing executable proofs**

Prove:

1. Python-shaped model stream frames can drive a Pi assistant response and tool call without provider secrets in Node.
2. A pending canonical invocation survives Node termination; after restart and approval, that exact invocation executes once without regenerating the tool call.
3. Two tool calls execute and return in deterministic order with `toolExecution: "sequential"`; duplicate frames do not duplicate execution.
4. A supported Electron utility process loads the pinned Pi package on Windows, receives a process-scoped secret without renderer exposure, exits cleanly, and restarts.

**Step 3: Run the Spike**

```powershell
Set-Location experiments\pi-runtime-spike
cmd /c npm test
Set-Location ..\..
cmd /c node --test electron/test/pi-utility-process-spike.test.js
```

Expected: all four proofs pass on Windows. A mock that bypasses Pi's actual loop is not sufficient.

**Step 4: Record the decision**

Document exact versions, commands, output, limitations, and a go/no-go result. If approval restart requires replaying a non-idempotent tool or calling `agentLoopContinue()` after an assistant message, stop and redesign before Task 1.

**Step 5: Commit**

```powershell
git add experiments/pi-runtime-spike electron/test/pi-utility-process-spike.test.js docs/acceptance/pi-runtime-feasibility-spike.md
git commit -m "test(agent): prove pi runtime feasibility"
```

## Milestone 1 — Contracts and atomic durability

### Task 1: Freeze provider-neutral runtime and wire contracts

**Status:** Completed and hardened by `3483e2a`, `2a20c8e`, `37b9782`, and `618f68a`. Python and TypeScript share strict `agent.pi.runtime.v1` fixtures, reject unsafe integers/non-finite values/unknown fields, and keep runtime tokens outside DTOs.

**Files:**
- Create: `server/agent_runtime/__init__.py`
- Create: `server/agent_runtime/contracts.py`
- Create: `server/agent_runtime/protocol.py`
- Create: `server/tests/test_agent_runtime_contracts.py`
- Create: `server/tests/test_pi_runtime_protocol.py`
- Create: `electron/pi-runtime/protocol.ts`
- Create: `electron/test/pi-runtime-protocol.test.js`

**Step 1: Write failing strict-schema tests**

Cover runtime binding, turn request, model request/delta, canonical tool invocation/result, approval suspension, steering/follow-up, cancellation, snapshot candidate, heartbeat, `result_ref`, idempotency key, sequence, attempt, and UTC timestamps. Unknown fields/types fail closed; frames over 1 MiB fail before decoding.

**Step 2: Implement the smallest contracts**

The Python domain contract must not import DeepAgents, LangGraph, FastAPI, Electron, or concrete model clients. The TypeScript protocol mirrors versioned wire DTOs only.

**Step 3: Prove runtime-token ownership**

Add contract tests stating that Python issues/verifies a process-scoped token, Electron only passes it to the child environment/pipe, Node holds it in memory, and renderer/public events never receive it.

**Step 4: Run focused tests**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_agent_runtime_contracts.py server\tests\test_pi_runtime_protocol.py -q
cmd /c node --test electron/test/pi-runtime-protocol.test.js
```

**Step 5: Commit**

```powershell
git add server/agent_runtime server/tests/test_agent_runtime_contracts.py server/tests/test_pi_runtime_protocol.py electron/pi-runtime/protocol.ts electron/test/pi-runtime-protocol.test.js
git commit -m "feat(agent): define pi runtime contracts"
```

### Task 2: Add one runtime UnitOfWork, journal, snapshots, and outbox

**Status:** Completed and reviewed by `976ff2f` and `8e0013a`. Migration 017, atomic journal writes, snapshots, queue/invocation/approval facts, projections, and recovery guards are in place.

**Files:**
- Create: `server/agent_runtime/repository.py`
- Create: `server/agent_runtime/unit_of_work.py`
- Create: `server/agent_runtime/reducer.py`
- Create: `server/core/migrations/017_agent_runtime_journal.sql` (015 and 016 are already occupied by training migrations.)
- Modify: `server/agent_session/repository.py`
- Modify: `server/agent_session/services/event_broadcast.py`
- Test: `server/tests/test_agent_runtime_repository.py`
- Test: `server/tests/test_agent_runtime_unit_of_work.py`
- Test: `server/tests/test_agent_runtime_recovery.py`

**Step 1: Write failing transaction/crash tests**

One commit must atomically persist accepted command, runtime journal, session status, approval/outbox facts, and public projection. Inject failures after each write and prove no partial authority is visible. Prove duplicate frame/operation/idempotency keys are harmless and outbox delivery occurs only after commit.

**Step 2: Implement schema and UnitOfWork**

Add bindings, operations, runtime events, snapshots, model requests, queue facts, invocation facts, and public-event outbox. Existing per-method repository helpers may remain for legacy paths, but the Pi path may not compose them as separate transactions.

**Step 3: Implement deterministic reduction**

Snapshots are accelerators. Corrupt snapshots are discarded; replay starts strictly after the snapshot sequence. Reducers do no I/O, model calls, tool calls, or broadcasting.

**Step 4: Run recovery tests**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_agent_runtime_repository.py server\tests\test_agent_runtime_unit_of_work.py server\tests\test_agent_runtime_recovery.py server\tests\test_agent_execution_plan_recovery.py -q
```

**Step 5: Commit**

```powershell
git add server/agent_runtime server/core/migrations/017_agent_runtime_journal.sql server/agent_session/repository.py server/agent_session/services/event_broadcast.py server/tests/test_agent_runtime_repository.py server/tests/test_agent_runtime_unit_of_work.py server/tests/test_agent_runtime_recovery.py
git commit -m "feat(agent): add atomic pi runtime journal"
```

## Milestone 2 — Worker, model stream, and read-only Build

### Task 3: Build and supervise the Pi worker and model broker

**Status:** Completed in three reviewed slices. Task 3A/3B established the Electron 39.1.0 utility worker, authenticated loopback WebSocket, lifecycle supervision, package policy, and transport hardening (`df0184c`, `108400a`, `be80d77`, `52f5af3`). Task 3C added the Python-authoritative model broker and real Pi `AssistantMessageEventStream` bridge (`1c49a1c`), followed by journal replay after post-commit transport loss and event-loop-safe repository access (`6fbc115`). `runtime.start_turn` and `tool.invoke` remain disabled until Task 4.

**Files:**
- Modify: `package.json`
- Modify: `package-lock.json`
- Create: `electron/pi-runtime/worker.ts`
- Create: `electron/pi-runtime/session-runner.ts`
- Create: `server/agent_runtime/worker_registry.py`
- Create: `server/agent_runtime/websocket.py`
- Create: `server/agent_runtime/model_broker.py`
- Modify: `electron/main.js`
- Modify: `electron/process-supervisor.js`
- Modify: `electron/runtime-contract.js`
- Test: `server/tests/test_pi_worker_registry.py`
- Test: `server/tests/test_pi_model_broker.py`
- Test: `electron/test/pi-runtime-worker.test.js`

**Step 1: Write failing lifecycle and stream tests**

Cover one active worker per runtime ID, capability negotiation, token rejection, heartbeat expiry, cancel propagation, provider timeout, tool-call delta association, usage facts, crash/reconnect, and backpressure.

**Step 2: Pin Pi and the Spike-proven desktop runtime**

Upgrade the root Electron baseline from 28.3.3 to the Spike-proven 39.1.0 line (or a later separately re-proven compatible line) because its embedded Node must satisfy Pi's `>=22.19.0` engine. Re-run all existing desktop runtime, IPC, packaging, and managed-Python tests; do not assume a major Electron upgrade is mechanical.

**Step 3: Implement the worker and broker**

Node gets no provider key. Python uses the existing Build model/provider path. The Pi session runner sets `toolExecution: "sequential"` explicitly.

**Step 4: Run focused and desktop regression**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_worker_registry.py server\tests\test_pi_model_broker.py -q
cmd /c npm run test:desktop
cmd /c npm run test:package-policy
```

**Step 5: Commit**

```powershell
git add package.json package-lock.json electron server/agent_runtime server/tests/test_pi_worker_registry.py server/tests/test_pi_model_broker.py
git commit -m "feat(agent): supervise pi runtime worker"
```

### Task 4: Deliver no-tool and read-only Pi Build turns

**Status:** Completed and main-thread reviewed in `67c6ce7` and `a5d7131`.
The opt-in Pi Build path now runs real no-tool and canonical read/search/Git-read
turns without a DeepAgents fallback.  Python commits commands, tool facts,
results, lifecycle events, and public outbox rows before transport.  Main-thread
hardening serializes Pi lifecycle events before the terminal turn fact and
cancels active model-broker work by session across event-loop threads.

Acceptance: 212 focused backend tests, 17 sequential Electron/Pi worker tests,
92 default DeepAgents runtime tests, and 7 background-task tests passed; Pi
TypeScript compilation, scoped Ruff, and whitespace checks passed.  The
repository's optional-auth SSE stream test remains a separately observed
non-terminating test and was not counted as Task 4 acceptance.

**Files:**
- Create: `server/agent_runtime/pi_provider.py`
- Create: `server/agent_runtime/tool_bridge.py`
- Modify: `server/agent_session/runtime_contract.py`
- Modify: `server/agent_session/runtime_factory.py`
- Modify: `server/agent_session/services/background_task_manager.py`
- Test: `server/tests/test_pi_no_tool_turn.py`
- Test: `server/tests/test_pi_read_only_build.py`
- Test: `server/tests/test_pi_empty_tool_projection.py`

**Step 1: Write failing opt-in tests**

Prove no-tool chat completion, read/search/Git-read through Canonical Tool Gateway, zero tools for empty/blocked projection, absolute-path redaction, cancel, API restart, Node restart, and no DeepAgents fallback for a Pi-bound test session.

**Step 2: Implement an opt-in provider**

Pi is selectable only by explicit test/config binding. Production/default Build remains DeepAgents. Built-in Pi filesystem/shell/package/extension paths stay disabled.

**Step 3: Project canonical events**

Use committed outbox facts, not direct worker broadcast. Enforce bounded inline output and prepare `result_ref` without exposing host paths.

**Step 4: Run the read-only gate**

```powershell
$env:AGENT_RUNTIME_PROVIDER='pi'
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_no_tool_turn.py server\tests\test_pi_read_only_build.py server\tests\test_pi_empty_tool_projection.py server\tests\test_tool_platform_gateway.py -q
```

**Step 5: Commit**

```powershell
git add server/agent_runtime server/agent_session/runtime_contract.py server/agent_session/runtime_factory.py server/agent_session/services/background_task_manager.py server/tests/test_pi_no_tool_turn.py server/tests/test_pi_read_only_build.py server/tests/test_pi_empty_tool_projection.py
git commit -m "feat(agent): run read only build turns with pi"
```

### Task 5: Add managed large-result references

**Status:** Completed and main-thread reviewed in `26f3254`.
Oversized Pi tool results now become opaque, session/workspace-bound text
artifacts beside the authoritative application database.  Writes and reads are
byte bounded, recursively redacted, digest checked, expiring, and path-free on
the wire.  `workspace.read_result` exposes only authorized UTF-8 ranges; small
results remain inline.  Acceptance passed 205 focused result-store, Pi turn,
Gateway, built-in-tool, runtime-contract, and protocol tests plus scoped Ruff,
Python compilation, and whitespace checks.

**Files:**
- Create: `server/agent_runtime/result_store.py`
- Modify: `server/agent_session/tool_result_limits.py`
- Modify: `server/tool_platform/builtins/filesystem.py`
- Modify: `server/agent_runtime/tool_bridge.py`
- Test: `server/tests/test_agent_result_store.py`
- Test: `server/tests/test_pi_result_reference.py`

**Step 1: Write failing authorization/limit tests**

Cover bounded inline content, session/workspace ownership, byte/range limits, expiry, redaction, missing artifact, traversal attempts, cross-session reads, and cleanup.

**Step 2: Implement `result_ref` and a managed read tool**

References are opaque IDs. The read tool returns only authorized text ranges and never a host path or unrestricted VFS capability.

**Step 3: Run focused tests**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_agent_result_store.py server\tests\test_pi_result_reference.py server\tests\test_tool_result_limits.py -q
```

**Step 4: Commit**

```powershell
git add server/agent_runtime/result_store.py server/agent_session/tool_result_limits.py server/tool_platform/builtins/filesystem.py server/agent_runtime/tool_bridge.py server/tests/test_agent_result_store.py server/tests/test_pi_result_reference.py
git commit -m "feat(agent): add managed tool result references"
```

## Milestone 3 — Safe mutation and intervention

### Task 6: Implement the durable mutation ledger before enabling writes

**Status:** Completed and main-thread reviewed in `9acb276`.
Migration `018` (the planned `016` was already occupied) adds the durable
mutation ledger.  Exact pre-images are bounded UTF-8 files in an opaque backup
store beside the application database rather than database blobs; SQLite keeps
only owner, relative path, hashes, and transition facts.  Intent commits before
dispatch, completion records the post-image, crash recovery classifies unknown
outcomes, and approved restoration checks current hashes and runs in reverse
order.  Bulk restore deliberately excludes `manual_review` rows.  Acceptance
passed 123 mutation, migration, UnitOfWork, recovery, result-store, Pi read,
Gateway, and coding-diff tests plus scoped Ruff, compilation, and whitespace
checks.

**Files:**
- Create: `server/agent_runtime/mutation_ledger.py`
- Create: `server/core/migrations/018_agent_mutation_ledger.sql`
- Modify: `server/agent_runtime/unit_of_work.py`
- Modify: `server/agent_session/coding_diff.py`
- Test: `server/tests/test_agent_mutation_ledger.py`
- Test: `server/tests/test_agent_mutation_restore.py`

**Step 1: Write failing ledger tests**

Cover mutation intent before write, workspace-relative canonical path, pre/post hashes, bounded pre-image backup, reverse-order restore, deleted/new files, oversized/binary refusal, crash between intent/write/completion, concurrent external changes, cross-session refusal, and approved restoration.

**Step 2: Implement ledger and backup store**

If a safe pre-image cannot be recorded, deny before mutation. Restoration compares current hash with the recorded post-image and enters manual review on mismatch. `coding_diff.py` remains evidence only.

**Step 3: Run ledger tests**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_agent_mutation_ledger.py server\tests\test_agent_mutation_restore.py server\tests\test_agent_coding_diff.py -q
```

**Step 4: Commit**

```powershell
git add server/agent_runtime/mutation_ledger.py server/core/migrations/018_agent_mutation_ledger.sql server/agent_runtime/unit_of_work.py server/agent_session/coding_diff.py server/tests/test_agent_mutation_ledger.py server/tests/test_agent_mutation_restore.py
git commit -m "feat(agent): add durable mutation ledger"
```

### Task 7A: Add durable HITL and restorable file mutations

**Status:** Completed and reviewed by `b0e992d`. The exact pending invocation,
original model messages, tool schemas, and server-owned system prompt now
survive API/Node restart. Approval suspension and resolution are atomic, stale
or conflicting decisions fail closed, write/edit execute at most once, and a
crash after dispatch becomes manual review rather than automatic replay.

**Files:**
- Modify: `server/agent_runtime/tool_bridge.py`
- Create: `server/agent_runtime/approval_resume.py`
- Modify: `server/agent_session/services/approval_service.py`
- Modify: `server/tool_platform/builtins/filesystem.py`
- Test: `server/tests/test_pi_durable_approval.py`
- Test: `server/tests/test_pi_mutating_tools.py`
- Test: `server/tests/test_pi_mutation_unknown_outcome.py`

**Step 1: Write failing exact-resume tests**

Cover write/edit asking before dispatch, approval/rejection, Node/API restart
while waiting, same invocation ID after resume, at-most-once execution, stale
and duplicate approval, unknown mutating outcome, output limits, and file
restoration. Cancellation is completed with the queue semantics in Task 8.

**Step 2: Implement suspension without model regeneration**

Python persists the pending invocation before acknowledgement. After approval, it dispatches that stored invocation once. Unknown mutating outcome becomes `needs_manual_review`; never replay it automatically.

**Step 3: Run controlled mutation gate**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_durable_approval.py server\tests\test_pi_mutating_tools.py server\tests\test_pi_mutation_unknown_outcome.py server\tests\test_tool_platform_gateway.py server\tests\test_agent_permission.py -q
```

**Step 4: Commit**

```powershell
git add server/agent_runtime server/agent_session/services/approval_service.py server/tool_platform/builtins server/tests/test_pi_durable_approval.py server/tests/test_pi_mutating_tools.py server/tests/test_pi_mutation_unknown_outcome.py
git commit -m "feat(agent): resume approved pi tools exactly once"
```

The initial implementation intentionally did not project `workspace.execute`
or `workspace.run_tests`. The existing handler invokes a host shell with an
inherited environment and cannot yet prove process-tree termination, credential
non-disclosure, or a durable start-before-spawn boundary. Exposing it under the
Pi label would therefore be a false controlled-mode guarantee.

### Task 7B: Add the bounded canonical command boundary

**Status:** Completed and reviewed by `5abc3e2`. Pi exposes canonical
`workspace.execute`/`workspace.run_tests` only when the host can provide the
managed boundary. Commands require approval, write a dispatch fact before
spawn, inherit only an explicit non-secret environment allowlist, stream
redacted bounded output, terminate the process tree on timeout/cancel, and
classify a lost running command as `needs_manual_review` without replay.

**Files:**
- Create: `server/agent_runtime/command_boundary.py`
- Modify: `server/tool_platform/builtins/execute.py`
- Modify: `server/agent_runtime/tool_bridge.py`
- Modify: `server/agent_runtime/pi_provider.py`
- Test: `server/tests/test_pi_managed_execute.py`
- Test: `server/tests/test_pi_command_unknown_outcome.py`

**Step 1: Characterize the current command surface**

Write failing tests proving that Pi cannot see the legacy DeepAgents execute
tool, commands are never spawned before approval, provider/runtime credentials
are absent from the child environment and diagnostics, the working directory
is the authorized Workspace, output and duration are bounded, and termination
kills the process tree. Keep the canonical shell string because Build tasks
need pipelines, but route it only through the platform handler.

**Step 2: Persist dispatch authority before spawn**

Add a command execution boundary that accepts the already approved canonical
invocation, writes a durable `running`/dispatch fact before creating the child,
uses a minimal allowlisted environment, and records exit, timeout, truncation,
and cancellation facts. A process/API crash after the dispatch fact is an
unknown mutating outcome and requires manual review; it is never replayed.

**Step 3: Project execute and run_tests only when the boundary is enforceable**

Register per-session handlers for `workspace.execute` and
`workspace.run_tests` only when the command boundary passes its platform
availability check. Both tools always require explicit approval in Pi v1;
session trust cannot bypass it. If process-tree containment or durable dispatch
cannot be established on the host, project zero command tools rather than
falling back to the legacy backend.

**Step 4: Run the command boundary gate**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_managed_execute.py server\tests\test_pi_command_unknown_outcome.py server\tests\test_pi_durable_approval.py server\tests\test_tool_platform_gateway.py -q
npm run build:pi-runtime
node --test electron/test/pi-runtime-worker.test.js
```

**Step 5: Commit**

```powershell
git add server/agent_runtime/command_boundary.py server/agent_runtime/tool_bridge.py server/agent_runtime/pi_provider.py server/tool_platform/builtins/execute.py server/tests/test_pi_managed_execute.py server/tests/test_pi_command_unknown_outcome.py docs/plans/2026-08-01-pi-agent-runtime-rewrite.md
git commit -m "feat(agent): add bounded pi command execution"
```

### Task 8: Add durable steering, follow-up, and cancellation

**Files:**
- Create: `server/agent_runtime/intervention.py`
- Modify: `server/agent_runtime/pi_provider.py`
- Modify: `server/agent_runtime/reducer.py`
- Test: `server/tests/test_pi_steering_queue.py`
- Test: `server/tests/test_pi_followup_queue.py`
- Test: `server/tests/test_pi_cancellation.py`

**Step 1: Write failing queue/restart tests**

Steering is consumed once at a safe turn/tool-batch boundary. Follow-up begins only after the current turn completes. Persist enqueue and consumption IDs; prove reconnect/restart does not drop or replay entries. Cancellation invalidates stale approval and leaves journaled terminal facts.

**Step 2: Implement bounded queues**

Reject overload explicitly. Do not inject steering mid-tool or mutate the transcript out of sequence.

**Step 3: Run focused tests and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_steering_queue.py server\tests\test_pi_followup_queue.py server\tests\test_pi_cancellation.py -q
git add server/agent_runtime server/tests/test_pi_steering_queue.py server/tests/test_pi_followup_queue.py server/tests/test_pi_cancellation.py
git commit -m "feat(agent): persist pi runtime interventions"
```

**Accepted 2026-08-08:** implemented in `d5b9b7f` with the main-thread
hardening follow-up `e88ca8d`. Steering and follow-up use Pi Core's native
queues, durable bounded admission, accepted/consumed lifecycle facts, and
automatic reconnect replay of accepted entries. Cancellation atomically
interrupts the turn, cancels queued entries, invalidates pending approval and
permission facts, and marks running invocations as unknown/manual-review. A
stale cancellation is rejected by the Node host instead of aborting a newer
turn. Acceptance passed 232 Python Agent Runtime/Pi tests and 69 Electron
desktop tests (one historical isolated spike skipped), plus TypeScript build,
Ruff, and `git diff --check`.

## Milestone 4 — Platform orchestration and client protocol

> **Superseded continuation:** the original Tasks 9–20 below are retained only
> as historical context and MUST NOT be executed. After the Task 8 acceptance,
> the project chose the Pi Coding Agent SDK as the full Build Session host
> instead of rebuilding its session, prompt, skill, compaction, and tree layers.
> The authoritative continuation is
> `docs/plans/2026-08-08-pi-coding-agent-sdk-cutover.md`, governed by ADR-0017.

### Historical Task 9: Rebind Goal Plan, Phase, and WorkUnits to Pi — DO NOT EXECUTE

**Files:**
- Modify: `server/agent_session/goal_planner.py`
- Modify: `server/agent_session/phase_controller.py`
- Modify: `server/agent_session/phase_tool_router.py`
- Modify: `server/agent_session/subagent_orchestrator.py`
- Modify: `server/agent_session/async_subagents.py`
- Modify: `server/agent_session/work_unit.py`
- Modify: `server/agent_session/services/model_call_coordinator.py`
- Test: `server/tests/test_pi_goal_phase_work_units.py`
- Test: `server/tests/test_pi_work_unit_recovery.py`

**Step 1: Write failing orchestration tests**

Prove Build-only planner use, phase-boundary tool rebinding, immutable WorkUnit scope, parent-owned serial Implement, read-only Explore/Review concurrency capped at two, Goal Plan retry budgets, crash recovery, and no authority widening from Goal Plan or caller metadata.

**Step 2: Replace only DeepAgents-bound invocation adapters**

Keep deterministic platform state machines. Each WorkUnit starts a bounded Pi turn; the orchestration layer never chooses the next tool call.

**Step 3: Run orchestration regression and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_goal_phase_work_units.py server\tests\test_pi_work_unit_recovery.py server\tests\test_agent_goal_plan.py server\tests\test_agent_phase_controller.py server\tests\test_agent_subagent_orchestrator.py -q
git add server/agent_session server/tests/test_pi_goal_phase_work_units.py server/tests/test_pi_work_unit_recovery.py
git commit -m "feat(agent): orchestrate pi build work units"
```

### Historical Task 10: Implement backend `agent.client.v2` — DO NOT EXECUTE

**Files:**
- Create: `server/agent_runtime/client_protocol.py`
- Create: `server/agent_runtime/client_websocket.py`
- Modify: `server/api/agent_sessions.py`
- Test: `server/tests/test_agent_client_v2_protocol.py`
- Test: `server/tests/test_agent_client_v2_recovery.py`

**Step 1: Write failing protocol tests**

Cover short-lived single-use ticket, authenticated multiplexed socket, prompt/interrupt/approval/steering/follow-up commands, authoritative snapshots, ordered event batches, acknowledgement, duplicate commands, event gaps, resync, backpressure, ownership, malformed frames, and token non-disclosure.

**Step 2: Implement WebSocket v2 beside the old UI path**

The backend protocol can exist while SSE still serves the old frontend. Do not delete SSE until Task 13 acceptance.

**Step 3: Run API/auth/recovery tests and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_agent_client_v2_protocol.py server\tests\test_agent_client_v2_recovery.py server\tests\test_agent_session_auth_optional.py -q
git add server/agent_runtime/client_protocol.py server/agent_runtime/client_websocket.py server/api/agent_sessions.py server/tests/test_agent_client_v2_protocol.py server/tests/test_agent_client_v2_recovery.py
git commit -m "feat(agent): add bidirectional client protocol"
```

### Historical Task 11: Rewrite the Workbench transport and state runtime — DO NOT EXECUTE

**Files:**
- Create: `client/src/agent/protocol/agentClientV2.ts`
- Modify: `client/src/agent/transport/agentTransport.ts`
- Modify: `client/src/agent/runtime/agentRuntime.ts`
- Modify: `client/src/agent/runtime/useAgentWorkbench.ts`
- Modify: `client/src/services/api.ts`
- Test: `client/src/test/AgentClientV2Protocol.test.ts`
- Test: `client/src/test/AgentWorkbenchRuntimeV2.test.tsx`
- Test: `client/src/test/AgentWorkbenchRecoveryV2.test.tsx`

**Step 1: Write failing reducer/transport tests**

Cover authoritative snapshot, ordered batches, duplicates, reconnect, stale responses, malformed-frame isolation, queued intervention, approval correlation, and event-gap resync.

**Step 2: Implement one WebSocket runtime**

For the Pi opt-in UI route, replace EventSource with v2. Keep the old SSE code isolated until parity acceptance; do not add an SSE fallback inside v2.

**Step 3: Run tests, typecheck, and commit**

```powershell
Set-Location client
cmd /c npx vitest run src/test/AgentClientV2Protocol.test.ts src/test/AgentWorkbenchRuntimeV2.test.tsx src/test/AgentWorkbenchRecoveryV2.test.tsx
cmd /c npm run typecheck
Set-Location ..
git add client/src/agent client/src/services/api.ts client/src/test/AgentClientV2Protocol.test.ts client/src/test/AgentWorkbenchRuntimeV2.test.tsx client/src/test/AgentWorkbenchRecoveryV2.test.tsx
git commit -m "feat(agent): add workbench websocket runtime"
```

### Historical Task 12: Rebuild the Build-only Workbench experience — DO NOT EXECUTE

**Files:**
- Modify: `client/src/agent/workbench/AgentWorkbenchPage.tsx`
- Modify: `client/src/agent/workbench/AgentWorkbenchShell.tsx`
- Modify: `client/src/agent/components/AgentTaskComposer.tsx`
- Modify: `client/src/agent/components/AgentRunTimeline.tsx`
- Modify: `client/src/agent/components/PermissionReviewCard.tsx`
- Modify: `client/src/agent/components/AgentTaskContextBar.tsx`
- Modify: `client/src/agent/selectors/currentActivity.ts`
- Modify: `client/src/agent/selectors/sessionProgress.ts`
- Test: `client/src/test/PiBuildWorkbench.test.tsx`
- Test: `client/src/test/PiBuildApproval.test.tsx`
- Test: `client/src/test/PiBuildSteering.test.tsx`

**Step 1: Write failing product-flow tests**

Cover task creation, streaming, queued steering/follow-up, exact approval card, phase/WorkUnit progress, mutation/restore evidence, tests, reconnect, cancellation, manual review, and final delivery.

**Step 2: Implement runtime-neutral UI**

Hide Pi/DeepAgents terminology. Disable Train/Hybrid creation with an explicit temporary message. Reuse visual components only when they consume v2 projections.

**Step 3: Run full Agent frontend gate and commit**

```powershell
Set-Location client
cmd /c npm run test:agent-foundation
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
git add client/src/agent client/src/test/PiBuildWorkbench.test.tsx client/src/test/PiBuildApproval.test.tsx client/src/test/PiBuildSteering.test.tsx
git commit -m "feat(agent): rebuild build workbench for pi"
```

## Historical Milestone 5 — Acceptance, cutover, and removal — DO NOT EXECUTE

### Historical Task 13: Run full parity, recovery, security, and desktop acceptance — DO NOT EXECUTE

**Files:**
- Create: `server/tests/test_pi_build_golden_path.py`
- Create: `server/tests/test_pi_build_restart_matrix.py`
- Create: `server/tests/test_pi_build_security.py`
- Create: `server/tests/test_pi_runtime_atomicity.py`
- Create: `client/src/agent/testing/piBuildScenarios.ts`
- Create: `docs/acceptance/pi-runtime-replacement.md`

**Step 1: Encode the fixed matrix**

Include no-tool/read-only, multi-file mutation, result references, approval/rejection/cancel, API/Node/Electron restart in every stable state, steering/follow-up, WorkUnits, zero-tool projections, malicious frames/paths, mutation restoration/concurrent-change refusal, outbox atomicity, final diff/verification, reconnect/resync, and clean Windows desktop launch.

**Step 2: Run without DeepAgents fallback**

```powershell
$env:AGENT_RUNTIME_PROVIDER='pi'
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_build_golden_path.py server\tests\test_pi_build_restart_matrix.py server\tests\test_pi_build_security.py server\tests\test_pi_runtime_atomicity.py -q
Set-Location client
cmd /c npm run test:agent-foundation
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
cmd /c npm run test:desktop
cmd /c npm run test:package-policy
```

**Step 3: Run real-model Agent Eval**

Compare success, tool count, retries, latency, token use, diff coverage, and verification with the recorded DeepAgents baseline. Required scenarios may not regress. Skipped real-model, restart, or packaging checks mean acceptance is incomplete.

**Step 4: Record exact evidence and commit**

```powershell
git add server/tests/test_pi_build_golden_path.py server/tests/test_pi_build_restart_matrix.py server/tests/test_pi_build_security.py server/tests/test_pi_runtime_atomicity.py client/src/agent/testing/piBuildScenarios.ts docs/acceptance/pi-runtime-replacement.md
git commit -m "test(agent): accept pi build runtime"
```

### Historical Task 14: Accept the ADR, switch Build default, and clear legacy Agent state — DO NOT EXECUTE

**Files:**
- Modify: `docs/adr/0015-replace-deepagents-with-pi-runtime.md`
- Modify: `docs/adr/0011-keep-deepagents-as-the-only-agent-loop.md`
- Create: `server/agent_runtime/cutover.py`
- Modify: `server/agent_session/models.py`
- Modify: `server/agent_session/services/session_lifecycle.py`
- Modify: `server/core/config.py`
- Modify: `server/.env.example`
- Create: `server/scripts/backup_and_clear_agent_sessions.py`
- Test: `server/tests/test_pi_runtime_cutover.py`
- Test: `server/tests/test_clear_legacy_agent_sessions.py`

**Step 1: Write failing cutover tests**

Prove Pi is now the Build default, Train/Hybrid is temporarily unavailable, running sessions cannot switch provider, backup precedes clearing, only Agent/runtime/checkpoint state is cleared, and users/Workspaces/training/models/datasets/project files remain. Refuse cutover while workers are active.

**Step 2: Implement cutover support without changing the ADR status**

The maintenance command is explicit, supports dry-run, reports exact targets, and is never called during ordinary startup. Keep ADR-0015 Proposed and ADR-0011 Accepted until the applied migration and clean-desktop smoke test succeed.

**Step 3: Run dry-run and focused tests**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_runtime_cutover.py server\tests\test_clear_legacy_agent_sessions.py -q
.\.venv\Scripts\python.exe -m server.scripts.backup_and_clear_agent_sessions --dry-run
```

**Step 4: Request explicit user confirmation before `--apply`**

After approval, stop Agent workers, run `--apply`, report the timestamped backup path and cleared counts, then create a new Build session and verify Pi binding.

**Step 5: Run the clean-desktop smoke test and then transition the ADRs**

Create a new Build task, inspect files, edit and restore a file, approve a command, run tests, steer once, restart, recover, and deliver verified evidence. Only after it passes, set ADR-0015 to Accepted and ADR-0011 to Superseded.

**Step 6: Commit code/docs**

```powershell
git add docs/adr/0011-keep-deepagents-as-the-only-agent-loop.md docs/adr/0015-replace-deepagents-with-pi-runtime.md server/agent_runtime/cutover.py server/agent_session/models.py server/agent_session/services/session_lifecycle.py server/core/config.py server/.env.example server/scripts/backup_and_clear_agent_sessions.py server/tests/test_pi_runtime_cutover.py server/tests/test_clear_legacy_agent_sessions.py
git commit -m "feat(agent): cut over build sessions to pi"
```

### Historical Task 15: Remove every DeepAgents/LangGraph production dependency by slice — DO NOT EXECUTE

**Files:**
- Create: `server/tests/test_no_legacy_agent_runtime_imports.py`
- Delete or replace: `server/agent_session/deepagents_runtime.py`
- Delete or replace: `server/agent_session/deepagents_events.py`
- Delete or replace: `server/agent_session/deepagents_checkpoint.py`
- Delete or replace: `server/agent_session/runtime_factory.py`
- Delete or replace: `server/tool_platform/adapters/deepagents.py`
- Replace imports in: `server/agent_session/model_adapter.py`
- Replace imports in: `server/agent_session/platform_shell.py`
- Replace imports in: `server/agent_session/permission.py`
- Replace imports in: `server/agent_session/trajectory.py`
- Replace imports in: `server/agent_session/project_chat.py`
- Replace imports in: `server/context/deepagents.py`
- Replace imports in: `server/skills/deepagents.py`
- Replace imports/config in: `server/core/config.py`
- Replace imports/config in: `server/core/storage.py`
- Replace imports/config in: `server/core/runtime_env.py`
- Modify: `pyproject.toml`
- Modify: `uv.lock`
- Regenerate: `server/requirements.txt`
- Regenerate: `server/requirements-api.txt`
- Modify: `server/api/agent_sessions.py`
- Delete: `client/src/utils/agentSessionStream.ts`
- Modify: `AGENTS.md`
- Modify: `server/agent_session/AGENTS.md`
- Modify: `README.md`
- Modify: `README_EN.md`
- Modify: `docs/architecture-reference.md`

**Step 1: Inventory before deleting**

Generate a reviewed list of production imports and classify each consumer into model layer, filesystem/shell backend, Tool Platform adapter, context/skills, permission/trajectory, project chat, configuration/storage, or runtime/checkpoint. Do not use a short hard-coded deletion list as proof of completion.

**Step 2: Add a failing architecture guard**

Reject production imports of `deepagents`, `langgraph`, old runtime adapters, and old Agent SSE. Allow historical documents and explicitly justified non-Agent LangGraph uses only if recorded in the acceptance document.

**Step 3: Remove one dependency slice at a time**

After each slice, run its focused tests. Use `uv lock` and `uv export`; never hand-edit generated requirements. Preserve training/inference/RAG behavior unrelated to the Agent loop.

**Step 4: Run full acceptance**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests -m "not integration and not e2e" -q
Set-Location client
cmd /c npx vitest run
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
cmd /c npm run test:desktop
cmd /c npm run test:runtime-pack
cmd /c npm run test:package-policy
git diff --check
```

Expected: all required checks pass, the architecture inventory is empty for production Agent runtime dependencies, and no SSE fallback or DeepAgents provider remains.

**Step 5: Commit**

```powershell
git add -A
git commit -m "refactor(agent): remove deepagents runtime"
```

## Historical Milestone 6 — TypeScript Agent control plane, without dual authority — DO NOT EXECUTE

This milestone begins only after Task 15 is accepted. It is not required for the Pi replacement itself. Each task has an independent rollback point and preserves Python capability services.

### Historical Task 16: Freeze service boundaries and prove cross-language replay parity — DO NOT EXECUTE

Create `agent.platform.service.v1` contracts for model sampling, canonical tool execution, Workspace authorization, policy decisions, and artifact access. Port the Agent runtime reducer to TypeScript as a read-only shadow and replay the same versioned journal fixtures through Python and TypeScript. State, terminal status, queues, approvals, and public projections must be byte-equivalent after normalization. No production writer changes in this task.

Acceptance: differential fixtures cover snapshots, gaps, duplicates, approval suspension, steering/follow-up, cancellation, mutation unknown-outcome, and corrupt input. Unknown fields and versions fail closed on both sides.

### Historical Task 17: Add the TypeScript durable store behind an exclusive-writer lease — DO NOT EXECUTE

Implement the Agent-only SQLite journal, snapshots, outbox, idempotency keys, and migrations in TypeScript. Add a process-scoped exclusive-writer lease and startup refusal when Python owns the Agent store. Run copy/replay verification against a disposable database; do not point both implementations at the live database.

Acceptance: failure injection proves command + journal + status + approval/outbox atomicity; crash recovery and duplicate commands match the Python reference; a second writer cannot start.

### Historical Task 18: Move session host, queues, and approval orchestration to TypeScript — DO NOT EXECUTE

Move Build session lifecycle, runtime binding, steering/follow-up queues, cancellation, snapshot scheduling, and approval suspension/resolution to the TypeScript host. Python returns policy/tool/model decisions through strict internal service calls but does not write Agent state. Provider credentials and unrestricted host paths remain outside the TypeScript process.

Acceptance: one-session-one-runtime, exact approval resume, bounded queues, restart recovery, and secret non-disclosure pass with Python Agent writes disabled.

### Historical Task 19: Port deterministic Goal/Phase/WorkUnit orchestration — DO NOT EXECUTE

Port only deterministic orchestration and its versioned schemas. Goal planning model calls still use the Python model service; TypeScript owns the resulting Goal Plan, Phase, and WorkUnit state transitions. Run Python/TypeScript trace parity before switching ownership. The orchestration layer never chooses the next model tool call.

Acceptance: retry budgets, phase boundaries, immutable scopes, child concurrency, terminal handling, and recovery produce the same canonical facts.

### Historical Task 20: Move `agent.client.v2` and cut over the Agent host — DO NOT EXECUTE

Terminate the Workbench WebSocket in the TypeScript Agent host, retain narrow authenticated Python service protocols, back up the Agent database, acquire the TypeScript writer lease, replay/verify state, and switch atomically. Remove Python Agent-session writers only after clean-desktop restart, approval, mutation/restore, steering, and delivery smoke tests pass.

Acceptance: renderer cannot access runtime/service secrets; reconnect/resync and backpressure remain correct; rollback restores the Python-host backup without mixed writers. Record the result before accepting ADR-0016.

## Final rollback policy

Before Task 14, DeepAgents remains the default and Pi is opt-in. After Task 14, rollback uses the preserved Git branch and timestamped database backup; there is intentionally no mixed-runtime production mode. Task 15 starts only after a successful clean-desktop smoke run on the cutover state.

Tasks 16–20 have a second rollback boundary. Before Task 20, Python remains the sole Agent-store writer. Task 20 transfers the writer lease only after backup and replay parity; rollback stops the TypeScript host before restoring Python ownership. Running both writers is never a rollback strategy.

## Deferred work

- Train/Hybrid Agent migration;
- parallel Pi tool execution;
- Pi-backed project chat if it remains a product requirement;
- task-level Git worktrees;
- Docker/WSL/remote sandbox providers;
- Trace-to-Train automatic selection;
- Pi branch/tree UI;
- Pi Server/CBOR adoption;
- public extension or package execution.
