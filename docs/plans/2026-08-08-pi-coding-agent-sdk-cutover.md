# Pi Coding Agent SDK Cutover Implementation Plan

> **Amended by [ADR-0020](../adr/0020-use-native-pi-model-providers-with-python-granted-credentials.md)
> (2026-08-16, Task 16F):** the model-execution clauses below — provider/model
> sampling through the Python broker and credentials never crossing into the
> Pi worker — are superseded by native Pi model providers with Python-granted
> session credentials (`model.grant` over the private transport, in-memory
> only). The Task 8.5 / Task 9 broker gates are historical records of the
> broker era, kept for the dormant rollback path. All non-model clauses
> (tools, approvals, Workspace, persistence, journal authority, disabled
> executable resources) stand unchanged.


> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replace the post-Task-8 Pi Core-only Build host, DeepAgents, and duplicated platform planning/session behavior with a secure Pi Coding Agent SDK host while preserving platform-owned model, tool, approval, Workspace, persistence, and ML capabilities.

**Architecture:** A supervised TypeScript host runs one Pi Coding Agent `AgentSession` per active Build session. Pi owns live prompt/resource/Skill/compaction/retry/tree behavior; Python initially remains the sole durable writer and capability authority through versioned model/tool protocols. After product cutover and DeepAgents removal, Agent-store ownership moves to TypeScript behind an exclusive-writer lease. Pi local operations, credential storage, JSONL authority, and unrestricted executable resources remain disabled.

**Tech Stack:** Python 3.11, FastAPI WebSocket, Pydantic v2, SQLite, TypeScript, Electron 39/Node 22, React 18, `@earendil-works/pi-coding-agent` 0.83.x, `@earendil-works/pi-agent-core` 0.83.x, pytest, Node test runner, Vitest.

---

## Execution rules

- This document is the authoritative continuation after accepted Task 8 in
  `2026-08-01-pi-agent-runtime-rewrite.md`.
- Use the untracked `pi/` checkout only for read-only source analysis. Never
  stage it, modify it, vendor it, or depend on it at runtime.
- Pin published Pi packages to one exact version. Dependency or lockfile changes
  occur only in the task that explicitly owns them.
- Build only. Train/Hybrid Agent creation stays disabled; standalone ML features
  remain untouched.
- One session uses one host and the Agent store has one writer. No Pi Core host
  beside Pi Coding Agent, no DeepAgents fallback, and no Python/TypeScript dual
  writes.
- Python remains provider/model/secret authority and Canonical Tool Gateway
  authority. Explicit Pi selection fails closed.
- Use Pi native prompt, resource, Skill, compaction, retry, queue, and tree APIs.
  Do not copy their implementations.
- Production Pi tools have platform-backed operations. Never call
  `createLocalBashOperations` or Pi direct local file operations.
- Pi JSONL, auth files, model files, package execution, provider registration,
  and arbitrary extensions are disabled.
- New Pi Build sessions do not activate platform Goal/Phase/WorkUnit or legacy
  async-subagent decision paths. Historical records remain read-only until the
  cutover backup/clear step.
- The Task 14–20 section was recalibrated after Task 13 against the current
  repository layout. Public `agent.client.v2` and private
  `agent.pi.runtime.v1` are separate transports under ADR-0019.
- Tasks 14–15 do not delete the legacy Agent SSE rollback path. Task 16 is the
  acceptance gate; Task 17 atomically clears old Agent state and removes Agent
  SSE. Unrelated Training/evaluation streams are not in scope.
- Task 15A–15E are complete. New Pi Build sessions already use the Pi
  Workbench route and the public `agent.client.v2` transport; this does not
  satisfy Task 16 product acceptance or authorize a state clear. The private
  Pi session-host default remains `core`; selecting the Coding Agent SDK host
  requires `PI_SESSION_HOST=coding-agent` until Task 17 changes that default.
- Task 19–20 are a separately deferred TypeScript Agent-control-plane
  milestone. They are not required to complete the Pi-for-DeepAgents
  replacement, and must be re-decided only after Tasks 16–18 are accepted.
- Never use broad staging commands that could capture the untracked `pi/`
  reference checkout or unrelated local review documents.
- Every task starts with failing tests, uses focused validation, runs precise
  Ruff/TypeScript checks and `git diff --check`, and ends with one atomic commit.
- Do not proceed past a gate with a failed or skipped required check.

## Milestone 4A — SDK feasibility and safe adapters

### Task 8.5: Prove the Pi Coding Agent SDK adapter boundary

**Files:**
- Modify: `package.json`
- Modify: `package-lock.json`
- Modify: `electron/pi-runtime/tsconfig.json`
- Create: `electron/pi-runtime/sdk-probe.ts`
- Create: `electron/test/pi-coding-agent-sdk-gate.test.js`
- Modify: `docs/plans/2026-08-08-pi-coding-agent-sdk-cutover.md`

**Step 1: Write the failing published-package gate**

Test the installed package, not `pi/`. Require exact version parity with
`pi-agent-core` and `pi-ai`, Node-engine compatibility, and public exports for
`AgentSession`, `createAgentSessionFromServices`, `SessionManager`,
`DefaultResourceLoader`, Skills, compaction, and tool-definition factories.

**Step 2: Prove the four adapter facts**

Using disposable directories and fake protocol endpoints, prove:

1. a model runtime can stream exclusively through the Python broker without
   reading Pi auth/model files or receiving a credential;
2. `noTools: "all"` plus custom tools exposes only Gateway-backed tools and no
   local read/write/bash operation;
3. a bounded trusted loader can reuse Pi prompt assembly, context files,
   templates, and declarative Skills while loading zero executable extensions,
   packages, or provider registrations;
4. native compaction and session-tree operations can run with
   `SessionManager.inMemory()` and emit enough normalized facts to restore from
   the platform journal.

**Step 3: Add the exact dependency and run the gate**

```powershell
npm install --save-exact @earendil-works/pi-coding-agent@0.83.0
npm run build:pi-runtime
node --test electron/test/pi-coding-agent-sdk-gate.test.js
npm run test:package-policy
git diff --check
```

Expected: all four facts pass, dependency source comes from root
`node_modules`, and no runtime read touches `pi/`, Pi auth/model files, or local
tool operations.

**Step 4: Record GO/NO-GO and commit**

```powershell
git add package.json package-lock.json electron/pi-runtime/sdk-probe.ts electron/test/pi-coding-agent-sdk-gate.test.js docs/plans/2026-08-08-pi-coding-agent-sdk-cutover.md
git commit -m "test(agent): prove pi coding agent sdk boundary"
```

Stop on NO-GO. The accepted Task 8 Pi Core host remains the rollback point.

**Task 8.5 acceptance record (2026-08-08): GO**

- The root published `@earendil-works/pi-coding-agent@0.83.0` is exact and
  matches the existing root `pi-agent-core` and `pi-ai` 0.83.0 packages;
  Node 24.15.0 satisfies the published `>=22.19.0` engine.
- Model boundary: the real `AgentSession` factory streamed through the
  existing Python-broker `agent.pi.runtime.v1` adapter with no credential
  value and no auth/model-file lookup.
- Tool boundary: `noTools: "all"` plus an explicit `gateway_read` allowlist
  exposed only the Gateway-backed custom tool; local read/write/edit/bash
  names were absent and the Gateway execution occurred once.
- Resource boundary: the real `DefaultResourceLoader` reused context,
  prompt-template, prompt-assembly, and declarative Skill APIs while the
  bounded disposable Workspace ignored the malicious extension/package and
  loaded zero executable extensions or provider registrations.
- Session boundary: public `compact` and `SessionManager.inMemory()` native
  compaction/tree operations produced normalized entry ids, parent ids,
  compaction facts, active leaf, and no Pi JSONL writes.
- Focused checks passed: `npm run build:pi-runtime`; SDK gate 2/2;
  `npm run test:package-policy` 7/7; `git diff --check`. Adjacent desktop
  regression passed 71 tests with one pre-existing historical isolated Spike
  skipped because its separate dependencies are not installed.
- Task 9 and all production host/adapters remain unstarted; this record is a
  feasibility gate only.

### Task 9: Implement platform model, tool, resource, and session adapters

**Files:**
- Create: `electron/pi-runtime/platform-model-runtime.ts`
- Create: `electron/pi-runtime/platform-tool-operations.ts`
- Create: `electron/pi-runtime/platform-resource-loader.ts`
- Create: `electron/pi-runtime/platform-session-store.ts`
- Modify: `electron/pi-runtime/session-runner.ts`
- Test: `electron/test/pi-coding-agent-adapters.test.js`
- Test: `server/tests/test_pi_sdk_adapter_contract.py`

**Step 1: Write contract tests**

Freeze the smallest adapter interfaces. Assert unknown methods/fields fail,
model requests reuse `agent.pi.runtime.v1`, custom tool names exactly match the
persisted projection, resource provenance has bounded canonical paths/digests,
and normalized session entries contain no hidden reasoning or secrets.

**Step 2: Implement the model adapter**

Implement only the `ModelRuntime` behavior used by `AgentSession`. Sampling
delegates to the existing Python broker stream. Auth/model discovery methods
return server-authoritative facts and never load `auth.json`, `models.json`,
environment credentials, or provider SDK credentials in Node.

**Step 3: Implement tool operations**

Reuse Pi tool definitions, prompt snippets, truncation, and edit-diff details,
but supply operations that serialize a `CanonicalToolInvocation` to Python.
Keep sequential execution. Missing projection, handler, approval, or Workspace
fact exposes zero tools or returns a structured fail-closed error.

**Step 4: Implement trusted resources and in-memory session persistence**

Wrap the Pi `ResourceLoader` surface. Permit only bounded context files,
platform append prompts, templates, and declarative Skills. Return empty
extension/package/provider-registration sets. Use `SessionManager.inMemory()`;
emit normalized entries and snapshot candidates to Python instead of writing
Pi JSONL.

**Step 5: Verify and commit**

```powershell
npm run build:pi-runtime
node --test electron/test/pi-coding-agent-adapters.test.js
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_sdk_adapter_contract.py server\tests\test_pi_model_broker.py server\tests\test_tool_platform_gateway.py -q
git diff --check
git add electron/pi-runtime server/tests/test_pi_sdk_adapter_contract.py
git commit -m "feat(agent): add secure pi coding agent adapters"
```

**Task 9 acceptance record (2026-08-09):** Implemented the four platform
adapters with strict unknown-field validation and fail-closed boundaries. The
model adapter delegates sampling through `agent.pi.runtime.v1` to the existing
Python broker and forwards no credential options; tool operations preserve the
persisted canonical projection and serialize sequential Gateway invocations;
resource loading is manifest-bounded with empty extensions/provider
registrations; session state uses only `SessionManager.inMemory()` and emits
normalized journal/snapshot facts without Pi JSONL, hidden reasoning, or
secrets. The published SDK `AgentSession` composition was exercised in the
adapter test. Verification: `npm run build:pi-runtime` passed; `node --test
electron/test/pi-coding-agent-adapters.test.js` passed 11 tests;
`C:\Users\JHJ\Desktop\finetune-platform\.venv\Scripts\python.exe -m pytest
server\tests\test_pi_sdk_adapter_contract.py server\tests\test_pi_model_broker.py
server\tests\test_tool_platform_gateway.py -q` passed 37 tests; `npm run
test:package-policy` passed 8 tests; `git diff --check` passed; the precise
credential-store/environment/child-process/local-tool and credential-forwarding
scan found 0 matches. Task 10 and production runtime cutover remain unstarted.

**Task 9 P0 remediation record (2026-08-09):** The session adapter now installs
a session-scoped observer over the published `SessionManager` append methods
(`appendMessage`, `appendCompaction`, model/thinking changes, custom/session
info/message entries, labels, and `branchWithSummary`) without reading private
SDK fields or writing JSONL. AgentSession receives the observed in-memory
manager, and the wrapper APIs reuse the same observation so each entry is
projected exactly once. The real AgentSession path now asserts user/assistant
journal entries and the focused native append/tree/compaction regression checks
snapshot digest changes from manager state. Updated verification: adapter Node
tests 11/11 passed; all other Task 9 required checks remained passing.

## Milestone 4B — Pi Coding Agent becomes the live Build host

### Task 10: Replace the Core-only turn host with `AgentSession`

**Files:**
- Create: `electron/pi-runtime/coding-agent-host.ts`
- Modify: `electron/main.js`
- Modify: `electron/pi-runtime/worker.ts`
- Modify: `electron/pi-runtime/turn-host.ts`
- Modify: `server/agent_runtime/pi_provider.py`
- Modify: `server/agent_runtime/websocket.py`
- Test: `electron/test/pi-coding-agent-host.test.js`
- Test: `electron/test/pi-runtime-bootstrap.test.js`
- Test: `server/tests/test_pi_coding_agent_host.py`
- Test: `server/tests/test_pi_runtime_websocket.py`

**Step 1: Characterize the accepted Task 8 behavior**

Freeze no-tool, read, approved write, approved command, result-ref,
steering/follow-up, cancellation, disconnect, and exact approval restore traces.

**Step 2: Create one `AgentSession` per active Build session**

Construct it through the accepted Task 8.5 factory path with
`SessionManager.inMemory()`, trusted resources, platform model runtime, and
Gateway tools. `coding-agent-host.ts` owns subscriptions and maps native SDK
events to existing runtime frames. It must not add a second Agent Core loop.

**Step 3: Preserve exact intervention and approval semantics**

Use `AgentSession.prompt(...streamingBehavior)`, native steering/follow-up,
`abort()`, and exact restored tool results. Accepted commands remain committed
before delivery. Old approvals and stale cancellations remain invalid.

**Step 4: Switch the worker behind a rollback flag**

Add `PI_SESSION_HOST=core|coding-agent`, defaulting to `core`. Explicit
`coding-agent` selection fails closed when the SDK or an adapter is unavailable.
No silent fallback is permitted.

**Step 5: Verify and commit**

```powershell
npm run build:pi-runtime
node --test electron/test/pi-coding-agent-host.test.js electron/test/pi-runtime-intervention.test.js electron/test/pi-runtime-worker.test.js
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_coding_agent_host.py server\tests\test_pi_durable_approval.py server\tests\test_pi_cancellation.py -q
git diff --check
git add electron/pi-runtime server/agent_runtime/pi_provider.py server/tests/test_pi_coding_agent_host.py
git commit -m "feat(agent): host pi build sessions with coding agent sdk"
```

**Task 10 acceptance record (2026-08-09; original commit `4180ee7` retained):**
Implemented the rollback-gated `CodingAgentHost`. Explicit
`PI_SESSION_HOST=coding-agent` creates one published SDK `AgentSession` through
`createAgentSessionFromServices`, backed by `SessionManager.inMemory()` and
the Task 9 model, Gateway-tool, bounded-resource, and observed session-store
adapters. Native SDK message/tool events map to the existing runtime lifecycle
frames; intervention delivery uses the public
`prompt(..., { streamingBehavior })` steering/follow-up queue and `abort()`.
Python commits queue/approval facts first and supplies a non-sensitive
adapter-facts marker; restored approvals append the exact persisted tool result
and continue without regenerating the tool call.

The review hardening keeps the default or invalid/incomplete path fail-closed:
`core` remains the Task 8 host, invalid host values never select a fallback,
and explicit coding-agent selection rejects missing SDK, model, projection,
Workspace, approval, or resource facts without invoking Core. Python's private
bootstrap DTO now carries the strict `session_host` choice; Electron main
validates it and passes only that validated choice in the minimal utility
process environment. Missing/invalid bootstrap host values reject before
forking. Host close, disconnect, and restore-wait cancellation dispose the SDK
session and platform observer exactly once, and every accepted queue command
emits `queue.accepted` before its matching `queue.consumed` event with durable
operation identity. Cancellation validates turn and nested operation
correlation and emits one failed terminal frame without a completed frame.
Inline, structured, result-ref, and tool-error restores use bounded,
deterministic ToolResultMessage content/details with the persisted tool call
identity and no regenerated invocation. Outbound transport rejection is
surfaced before completion. Python journals independently scoped lifecycle
adapter sequences in arrival order, while model/tool request facts remain
owned by their respective Python boundaries.

The SDK base prompt is intentionally used for Task 10; the persisted
`PI_BUILD_PROMPT` is not assigned to `agent.state.systemPrompt` because
`AgentSession.prompt()` resets that value. Formal platform prompt/resource/
Skills injection remains Task 11 work. Provider/model/secret, Workspace,
approval, Gateway, and Python journal/outbox authority remain on the Python
side; no credential value is placed in frames, adapter facts, CLI/query
strings, logs, database state, or Node environment state. Verification passed:
`npm run build:pi-runtime`; the combined Host/Core Node command 22/22;
bootstrap 3/3; Task 9 adapter suite 11/11; focused Python host/approval/
cancellation command 26/26; Python websocket suite 10/10;
`npm run test:package-policy` 8/8; precise Ruff; Python byte compilation;
`git diff --check`; and the changed-file secret/leakage scan with 0 runtime
credential-value matches. Task 11 has not started.

**Task 10 session-lifecycle follow-up (2026-08-09; this fix commit):**
The Coding Agent host is session-scoped: one published SDK `AgentSession`,
one in-memory `PlatformSessionStore`, and one append observer are reused for
all sequential turns with the same persisted `session_id` and immutable model,
tool, Workspace, approval, and resource facts. A completed turn releases only
its runner/tool adapter; `runtime.close_session`, disconnect, shutdown, and
failed composition perform exactly-once SDK/store disposal. The Worker keeps
strict per-session host selection, rejects cross-session or stale frames and
wrong close correlation, and closes every live coding-agent host before
reconnect. Core remains the default rollback path and explicit coding-agent
errors never fall back to Core.

Exact restore now constructs a ToolResultMessage from the protocol-canonical
`completed_at` timestamp, with strict UTC/calendar validation. Inline,
structured, result-reference, and tool-error replays preserve the persisted
tool identity/details/error flag, are journaled through the platform store, and
do not regenerate a tool call. Task 10's SDK base-prompt limitation remains:
the persisted Build prompt is not assigned to the resettable SDK state; formal
prompt/resources/Skills injection remains Task 11.

Follow-up verification passed: the combined Host/adapter/Core Worker Node
command ran 39/39; bootstrap ran 3/3; the extended Python host/approval/
cancellation/websocket command ran 36/36; package policy ran 8/8; precise
Ruff, Python byte compilation, `git diff --check`, and the changed-source
secret/leakage scan passed with 0 runtime credential-value matches. Task 11
has not started.

### Task 11: Enable native prompt engineering, context, templates, and Skills

**Files:**
- Modify: `electron/pi-runtime/platform-resource-loader.ts`
- Modify: `electron/pi-runtime/coding-agent-host.ts`
- Create: `server/agent_runtime/resource_manifest.py`
- Create: `server/tests/test_pi_resource_manifest.py`
- Create: `electron/test/pi-coding-agent-resources.test.js`
- Modify: `server/agent_session/AGENTS.md`

**Step 1: Define a trusted resource manifest**

The Python authority resolves Workspace-relative context files, platform prompt
appendices, templates, and Skills into a versioned manifest containing type,
canonical reference, digest, size, precedence, and trust origin. Reject
traversal, symlinks outside Workspace, executable resources, hidden credential
files, oversize files, duplicate identities, and unknown versions.

**Step 2: Feed the manifest into Pi's resource and prompt APIs**

Reuse Pi's default `buildSystemPrompt`, context formatting, template expansion,
`loadSkills`, and `formatSkillsForPrompt`. Do not maintain a copied platform
system prompt. Platform safety guidance is an append prompt with its own digest.

**Step 3: Keep executable resources disabled**

Prove extensions, packages, custom provider registration, native modules, and
project hooks are empty even when malicious files exist in the Workspace.

**Step 4: Verify and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_resource_manifest.py -q
npm run build:pi-runtime
node --test electron/test/pi-coding-agent-resources.test.js
git diff --check
git add electron/pi-runtime server/agent_runtime/resource_manifest.py server/tests/test_pi_resource_manifest.py server/agent_session/AGENTS.md
git commit -m "feat(agent): load trusted pi prompts and skills"
```

### Task 12: Adopt native compaction, retry, and session-tree behavior

**Files:**
- Modify: `electron/pi-runtime/coding-agent-host.ts`
- Modify: `electron/pi-runtime/platform-session-store.ts`
- Modify: `server/agent_runtime/contracts.py`
- Modify: `server/agent_runtime/protocol.py`
- Modify: `server/agent_runtime/unit_of_work.py`
- Modify: `server/agent_runtime/repository.py`
- Test: `electron/test/pi-coding-agent-compaction.test.js`
- Test: `server/tests/test_pi_session_tree_recovery.py`

**Step 1: Write native behavior and restart tests**

Cover automatic/manual compaction, retry exhaustion, branch/fork/tree changes,
snapshot-before-compaction, restart from compacted state, duplicate frame
delivery, corrupt/gapped state, and cancellation during compaction.

**Step 2: Persist normalized Pi session facts**

Version compaction and tree DTOs in `agent.pi.runtime.v1`. Commit transcript
entries, compaction summary references, active branch, model/thinking changes,
and resource-manifest digest through one UnitOfWork. Large content may use an
already-backed `ResultRef`; until a Python-authority upload seam exists,
oversized native content is rejected. Hidden reasoning and secrets are
redacted before persistence.

**Step 3: Restore an in-memory Pi session**

Rebuild `SessionManager.inMemory()` from the latest platform snapshot plus
journal tail. Never open or write a Pi JSONL file. Safe commands may replay;
unknown mutations remain manual-review.

**Step 4: Verify and commit**

```powershell
npm run build:pi-runtime
node --test electron/test/pi-coding-agent-compaction.test.js
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_session_tree_recovery.py server\tests\test_agent_runtime_recovery.py server\tests\test_agent_runtime_unit_of_work.py -q
git diff --check
git add electron/pi-runtime server/agent_runtime server/tests/test_pi_session_tree_recovery.py
git commit -m "feat(agent): persist pi session compaction and tree state"
```

**Task 12 follow-up acceptance record (2026-08-09; one atomic local commit, not pushed):**

Closed the two recovery-integrity gaps found in review. Python now recomputes
`PlatformSessionState` using sorted-key canonical JSON, `ensure_ascii=False`,
and UTF-8 SHA-256 before the repository/UoW write; the supplied digest is
constant-time compared and is never used as a snapshot digest. The protocol
and provider reject a mismatch with a stable, secret-free error before any
session-state journal, snapshot, or new outbox row. TypeScript uses the same
canonicalization for native events, and the golden fixture plus Unicode parity
test use a real digest.

Coding-agent restart recovery now rebuilds the current trusted resource
manifest through the existing Python Task 11 adapter-facts seam. It compares
the rebuilt digest with the durable state, attaches the verified model,
Workspace, approval, and resource facts only to the authenticated private
`runtime.restore` frame, and persists a safe restore payload without roots.
Missing, changed, or mismatched resources become `needs_manual_review` and do
not send `runtime.restore`; the empty-manifest restore path remains intact.

The ResultStore audit confirmed that Python `ManagedResultStore` can provide
opaque filesystem refs with integrity and authorization checks, but the current
PlatformSessionStore has no safe Python-authority upload/commit seam for native
large transcript content. Therefore Pi state admission now fails closed at the
65,536-byte inline limit before the native append, and never emits a fake or
unbacked `ResultRef`. A separately scoped upload/resolve protocol is required
before Pi state can persist larger recoverable content.

Verification passed:

- `npm run build:pi-runtime`.
- `node --test electron/test/pi-coding-agent-compaction.test.js`: 6 passed,
  0 failed.
- Affected real SDK host/store/resource/protocol command: 45 passed, 0 failed.
- Task 12 Python seam command (`test_pi_session_tree_recovery.py`,
  `test_pi_restart_recovery.py`, `test_agent_runtime_contracts.py`): 84 passed.
- Wave B recovery/UoW/prompt-admission command: 52 passed; Task 11 resource,
  adapter-facts, and ResultStore command: 56 collected, 55 passed, 1 skipped.
- Python protocol parity: 58 passed; TypeScript golden parity: 1 passed.
- Exact changed-file Ruff, `py_compile`, `git diff --check`, and the
  production sensitive-value/path scan passed. No dependency or lockfile was
  changed. An initial aggregate pytest invocation was stopped after its
  fixed-time prompt fixture blocked; the split commands above are the final
  evidence, after making that existing test clock-relative.

Limitations and rollback boundary: resource roots remain private to the
authenticated local restore frame; they are not persisted in SQLite/session
state/public DTOs/renderer payloads. Pi state larger than the inline limit is
currently rejected until a scoped authoritative artifact-upload seam exists.
This follow-up does not add a migration, Pi JSONL dependency, second recovery
or lease mechanism, or any Task 13 behavior, and does not touch DeepAgents,
Train/Hybrid, the client protocol, or the untracked `pi/` checkout. Revert the
single follow-up commit recorded in the handoff to restore the prior Task 12
behavior; the prior Core/DeepAgents rollback paths and SQLite schema remain
intact.

**Main-thread integration record (2026-08-09):** Task 12 was integrated into
`master` as `1e05711` followed by the integrity remediation `a681630`. The
main-thread Python Pi/Wave B/UnitOfWork/ResultStore/application suite passed
309 tests with one Windows executable-mode case skipped. The complete Electron
desktop suite passed 119 tests with one historical isolated-spike case skipped.
The Pi TypeScript build, precise changed-file Ruff and Python byte compilation,
`git diff --check`, and the production sensitive-value scan passed. No client
files changed, so the client build was not part of this Task 12 acceptance.
Rollback requires reverting `a681630` and then `1e05711`; persisted journal and
snapshot facts remain readable, while sessions containing native state larger
than 65,536 bytes continue to fail closed until an authoritative artifact
upload/resolve seam is delivered.

### Task 13: Retire duplicate Goal, Phase, WorkUnit, and subagent control for Pi

**Files:**
- Modify: `server/agent_session/background_task_manager.py`
- Modify: `server/agent_session/runtime_contract.py`
- Modify: `server/agent_session/goal_planner.py`
- Modify: `server/agent_session/phase_controller.py`
- Modify: `server/agent_session/phase_tool_router.py`
- Modify: `server/agent_session/subagent_orchestrator.py`
- Modify: `server/agent_session/async_subagents.py`
- Test: `server/tests/test_pi_single_session_authority.py`
- Test: `server/tests/test_pi_legacy_orchestration_readonly.py`

**Step 1: Prove the current duplicate activation fails**

Add tests showing that a new Pi Build session must not call the bounded Goal
Planner, compile phase tool projections, create typed WorkUnits, or expose
legacy async-subagent decision tools.

**Step 2: Gate legacy orchestration by runtime provider**

DeepAgents sessions retain existing behavior until removal. Pi sessions use Pi
prompt/Skill planning and the Gateway tool projection only. Historical
Goal/Phase/WorkUnit facts remain readable and immutable; caller metadata cannot
reactivate them.

**Step 3: Do not add replacement subagents**

Remove delegation tools from new Pi Build catalogs. Record subagents as
deferred until an immutable-scope Pi-native design exists.

**Step 4: Verify and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_single_session_authority.py server\tests\test_pi_legacy_orchestration_readonly.py server\tests\test_agent_goal_plan.py server\tests\test_agent_phase_controller.py -q
.\.venv\Scripts\python.exe -m ruff check server\agent_session server\tests\test_pi_single_session_authority.py server\tests\test_pi_legacy_orchestration_readonly.py
git diff --check
git add server/agent_session server/tests/test_pi_single_session_authority.py server/tests/test_pi_legacy_orchestration_readonly.py
git commit -m "refactor(agent): make pi session the build control authority"
```

**Main-thread integration record (2026-08-10):** Task 13 was integrated into
`master` as `dd79c06`, followed by the fail-closed recovery correction
`4532289`. New Pi Build prompts already branched before the legacy bounded Goal
Planner; this task froze that production boundary and closed the remaining
secondary entrypoints. Detached prompt dispatch, restart recovery, execution
and phase event replay, WorkUnit reconciliation, and async-subagent recovery
now refuse legacy control whenever the persisted runtime provider is Pi or
invalid. Historical Goal/Phase/WorkUnit/subtask facts remain queryable and are
not rewritten.

Pi runtime contracts no longer carry legacy phase/WorkUnit authority or
delegation prompts/catalog entries, and the DeepAgents factory still rejects
an explicit Pi contract. The Pi Gateway ignores historical
`phase_tool_projection` and no longer accepts the caller-oriented
`pi_allowed_tools` fallback; only the server-owned Pi/Gateway projection or the
safe read-only default can select tools. DeepAgents sessions retain their
existing Goal, Phase, WorkUnit, and subagent behavior. No Pi-native subagent
replacement was introduced.

Main-thread verification passed:

- Task 13 authority/readonly tests: 17 passed.
- Goal/Phase/WorkUnit plus Pi recovery and managed-tool suite: 130 passed.
- All `test_pi_*.py`: 240 passed, 2 skipped. The skips are the existing Windows
  link-capability and TypeScript parity-compiler cases.
- DeepAgents rollback, Goal/Phase/WorkUnit, subagent, permission, and tool
  binding suite: 284 passed.
- Exact changed-file Ruff, Python byte compilation, and `git diff --check`
  passed.

No frontend, Electron, Docker, or full backend suite was run because Task 13
changes only the server-side Agent/Pi authority boundary. No dependency or
lockfile changed, nothing was pushed, and the untracked `pi/` checkout and
`docs/performance-review-2026-08-08.md` were not staged. Rollback requires
reverting `4532289` and then `dd79c06`; Task 12 journal, snapshot, compaction,
session-tree, lease, approval, and resource-manifest facts remain unchanged.

## Milestone 5 — Client protocol, Workbench, and default cutover

### Task 14: Implement the incompatible `agent.client.v2` boundary

**Files:**
- Create: `server/agent_runtime/client_protocol.py`
- Create: `server/agent_runtime/client_gateway.py`
- Create: `server/api/agent_client.py`
- Create: `server/core/migrations/020_agent_client_protocol.sql`
- Create: `server/agent_runtime/fixtures/agent.client.v2.golden.json`
- Modify: `server/agent_runtime/repository.py`
- Modify: `server/apps/routers.py`
- Create: `client/src/services/agentClientApi.ts`
- Create: `client/src/agent/protocol/piClientProtocol.ts`
- Create: `client/src/agent/transport/piClientTransport.ts`
- Test: `server/tests/test_agent_client_protocol.py`
- Test: `server/tests/test_agent_client_websocket.py`
- Test: `client/src/test/piClientProtocol.test.ts`

Do not modify `server/agent_runtime/websocket.py` in this task. It is the
loopback-only, Runtime-Token-authenticated `agent.pi.runtime.v1` Worker
transport. `agent.client.v2` is a separate public product boundary with a
different peer, credential, rate limit, lifecycle, and eventual owner.

**Step 1: Write failing cross-language contract tests**

Create a single shared golden fixture covering client hello, heartbeat, ordered
batch acknowledgement, resync, command envelopes, authoritative snapshots,
ordered event batches, command receipts, backpressure, and terminal frames.
Commands cover session creation/binding, prompt, approval, steering,
follow-up, cancellation, branch, compaction, and diagnostics.

Python and TypeScript must accept and reject the same valid and invalid cases.
Enforce UTF-8 byte limits before JSON parsing, safe integers, UTC timestamps,
exact user/Session/Workspace correlation, and credential/private-path
redaction. Unknown versions, frame types, command kinds, and fields fail
closed.

**Step 2: Add the durable client command boundary**

Write migration tests first, then add `agent_client_tickets` and
`agent_client_commands`. Store only ticket digests and exact identity/scope
facts. Persist command id, idempotency key, payload digest, state, and a bounded
public receipt.

Reuse `agent_runtime_workbench_projection` as the authoritative snapshot and
the retained `agent_runtime_public_outbox` sequence as the client-safe append
log. Existing outbox delivery status is publisher bookkeeping, not client ACK
authority. Reconnect must be able to read previously delivered rows by
sequence; do not create a second event journal.

**Step 3: Add a one-time WebSocket ticket**

Add an authenticated REST endpoint that issues a short-lived, single-use
ticket for either an existing Session or a Build-session creation intent. The
browser sends the opaque ticket in the WebSocket subprotocol header alongside
`agent.client.v2`; never place JWTs, Runtime Tokens, or tickets in a URL. Reject
replay, expiry, cross-user, cross-Session, and cross-Workspace use, and
rate-limit ticket issue and connection attempts.

**Step 4: Implement the Python client gateway**

Mount a new `api.agent_client` router through `server/apps/routers.py`. Keep the
router thin; `client_gateway.py` owns connection state, command dispatch,
bounded queues, and resync. Dispatch to existing Session, Pi, approval,
intervention, cancellation, tree, compaction, and diagnostics services rather
than reimplementing their state machines.

For every command, validate scope, durably begin or recover its receipt, invoke
the existing idempotent domain operation with the same command id, commit the
domain fact, durably complete the receipt, and only then acknowledge. A crash
after domain commit but before acknowledgement must not apply the operation
twice. A creation-intent connection may create one Session and then becomes
permanently bound to that Session and Workspace for its socket generation.

**Step 5: Add ordered delivery, acknowledgement, and resync**

Send one authoritative snapshot followed by bounded ordered event batches.
Track an in-memory per-connection acknowledgement window for backpressure, but
never treat it as domain authority. A gap, invalid cursor, queue overflow, or
projection digest mismatch stops incremental delivery and requires a full
snapshot resync. Reject stale socket generations and close slow consumers with
a stable recoverable diagnostic.

**Step 6: Implement the strict client protocol and transport**

`piClientProtocol.ts` mirrors Python validation. `piClientTransport.ts` obtains
a ticket through `agentClientApi.ts`, owns one WebSocket generation, sends
commands with stable idempotency keys, applies bounded reconnect backoff, and
exposes snapshot/batch/receipt callbacks. It does not yet replace
`agentTransport.ts` or switch the Workbench; that occurs in Task 15 so the old
SSE path remains a tested rollback until UI parity.

**Step 7: Run focused and compatibility verification**

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_agent_client_protocol.py server\tests\test_agent_client_websocket.py server\tests\test_agent_runtime_unit_of_work.py server\tests\test_agent_session_auth_optional.py server\tests\test_application_profiles.py -q
Set-Location client
cmd /c npx vitest run src/test/piClientProtocol.test.ts
cmd /c npm run typecheck
Set-Location ..
git diff --check
git add server/agent_runtime/client_protocol.py server/agent_runtime/client_gateway.py server/agent_runtime/repository.py server/agent_runtime/fixtures/agent.client.v2.golden.json server/api/agent_client.py server/apps/routers.py server/core/migrations/020_agent_client_protocol.sql client/src/services/agentClientApi.ts client/src/agent/protocol/piClientProtocol.ts client/src/agent/transport/piClientTransport.ts server/tests/test_agent_client_protocol.py server/tests/test_agent_client_websocket.py client/src/test/piClientProtocol.test.ts
git commit -m "feat(agent): add agent client v2 protocol"
```

**Main-thread integration record (2026-08-10):** Task 14 was integrated into
`master` as merge commit `1a6fe99`, bringing in `e481bb1` (protocol, durable
command ledger, one-time ticket, gateway, ordered delivery/ACK/resync, strict
TypeScript transport) and `29c3abf` (cross-restart creation idempotency,
per-sequence projection digests, snapshot cursor reset, Origin/rate-limit/
timeout hardening, migration `021`). The public `agent.client.v2` boundary is
fully separate from the loopback-only `agent.pi.runtime.v1` Worker transport
per ADR-0019; the legacy Agent SSE path remains intact as the tested rollback
until Task 16 acceptance.

Merge-time verification on `master` passed:

- Plan backend suite (protocol, WebSocket, unit-of-work, optional-auth,
  application profiles): 99 passed.
- Security batch regression (phase0, comprehensive, code executor, workspace
  file manager, file routes): 91 passed.
- Frontend Vitest (protocol + transport): 10 passed; `tsc --noEmit` clean;
  `npm run build` passed within bundle budgets.
- `git diff --check` clean.

Three merge blockers were resolved during integration:

- The uncommitted security hardening batch on `master` (host-execution
  fail-closed, sandbox path escapes, bounded uploads, FileManager traversal)
  was verified and committed separately as `ce96375` before merging.
- `client/node_modules` was reinstalled cleanly (`npm ci`), unblocking Vitest,
  typecheck, and build for the first time in this task.
- Migration bookkeeping now compares `source_path` case-normalized
  (`server/core/storage.py`); re-applying non-idempotent migrations through a
  differently-cased checkout path (e.g. `C:\` vs `c:\`) no longer crashes
  startup with `no such column: workflow_id`.

Two test isolation defects were fixed rather than waved through: the
optional-auth prompt test now stubs saved cloud provider credentials instead
of depending on host secure storage, and the transport ordering test now
establishes the protocol-required snapshot baseline before expecting
serialized incremental delivery.

Known follow-up (Task 14.5): `session.branch` and `session.compact` commands
are defined in the protocol, but the Python Pi Provider does not yet expose
the native operations; they currently return `service_unavailable` and must be
wired before Task 15 surfaces those controls.

**Task 14.5 acceptance record (2026-08-10):** The Python Pi Provider now
exposes `branch_session` and `compact_session` behind the public
`agent.client.v2` boundary; the gateway no longer returns
`branch_service_unavailable` / `compaction_service_unavailable`. Two new
`agent.pi.runtime.v1` frame types (`runtime.navigate_tree`,
`runtime.compact`) and their `NavigateTreeCommand` / `CompactionCommand`
contracts are versioned in the protocol, golden fixture (27 → 29 frames), and
TypeScript decoder with exact-key validation. The Electron worker routes
maintenance frames to the coding-agent host's `applySessionMaintenance` only
when the session is live and settled, and rejects them on the Core-only path.

Both operations are durably idempotent: the operation id, frame id, and
command id are derived from a stable digest of `(session_id, frame type,
idempotency key)`, and the digested payload excludes the volatile
`requested_at` timestamp (mirroring the steering queue's identity pattern) so
a replay or a restarted-provider retry matches the original digest instead of
raising `RuntimeIdentityConflict`. The committed fact is authoritative; the
frame may be resent on replay so a crash between commit and send never loses
the command. A fail-closed `_settled_session` gate rejects missing sessions,
sessions with no committed turn, in-flight turns, and interrupted sessions
before any durable write, and an unschedulable worker fails closed without a
dangling accepted command.

Verification passed:

- `test_pi_provider_branch_compaction.py`: 7 passed (branch/compact accept,
  idempotent replay, fail-closed gates, invalid input, worker-unavailable,
  gateway no longer `service_unavailable`).
- `test_pi_runtime_protocol.py`: 62 passed (golden parity 27 → 29 frames).
- Regression: `test_pi_steering_queue.py`, `test_agent_client_protocol.py`,
  `test_agent_client_websocket.py`, `test_pi_cancellation.py`: 53 passed.
- Node golden parity `electron/test/pi-runtime-protocol.test.js`: 1 passed.
- Exact changed-file Ruff, `py_compile`, and `git diff --check` passed.
- `npm run build:pi-runtime` reports only pre-existing errors from missing
  `@earendil-works/pi-ai` / `pi-agent-core` packages and `sdk-probe.ts`
  implicit-any; the changed `protocol.ts`, `worker.ts`, and
  `coding-agent-host.ts` compile cleanly.

No dependency or lockfile changed; the untracked `pi/` checkout and
`docs/performance-review-2026-08-08.md` were not staged. Task 15 may now
surface branch/compaction controls in the Workbench.

### Task 15: Rebuild the Workbench around Pi session semantics

**Files:**
- Modify: `client/src/agent/workbench/AgentWorkbenchPage.tsx`
- Modify: `client/src/agent/workbench/AgentWorkbenchShell.tsx`
- Modify: `client/src/agent/workbench/AgentWorkbenchRoute.tsx`
- Create: `client/src/agent/runtime/piWorkbenchRuntime.ts`
- Create: `client/src/agent/runtime/usePiWorkbench.ts`
- Create: `client/src/agent/components/PiSessionTimeline.tsx`
- Create: `client/src/agent/components/PiContextStatus.tsx`
- Create: `client/src/agent/components/PiSessionTree.tsx`
- Create: `client/src/agent/components/PiConnectionRecovery.tsx`
- Test: `client/src/test/PiBuildWorkbench.test.tsx`
- Test: `client/src/test/PiBuildApproval.test.tsx`
- Test: `client/src/test/PiBuildSteering.test.tsx`
- Test: `client/src/test/PiBuildReconnect.test.tsx`

**Step 1: Write reducer and reconnection failure tests**

Freeze Pi Workbench fixtures for initial snapshot, ordered batches, duplicate
batches, sequence gaps, command receipt replay, stale socket generations,
approval resume, steering/follow-up queues, cancellation, tree restore,
compaction, terminal delivery, and full resync. Assert that a batch is
acknowledged only after the reducer commits it.

**Step 2: Build a new Pi reducer and hook**

Do not keep extending the SSE-shaped `agentRuntime.ts`. Build a Pi-native state
model around authoritative snapshots, cursor/generation, Goal and context,
active turn, tool invocations, approvals, intervention queues, mutation/diff
evidence, compaction, session tree, recovery state, and terminal delivery.

`usePiWorkbench.ts` owns the active Session connection and deterministic command
receipts. Ignore frames from stale generations. On gaps or digest mismatch,
freeze incremental rendering, request a full resync, replace state from the
snapshot, then resume.

**Step 3: Rebuild the Workbench composition**

Show prompt/resource/Skill provenance, context usage and compaction, queued
steering/follow-up, approvals, tool progress, diffs/evidence, retry state,
session tree/branch, cancellation, recovery diagnostics, and terminal delivery.
Do not expose hidden reasoning, absolute private paths, or secrets.

The task composer sends prompt, approval, steering, follow-up, cancel, branch,
and compaction commands through the single active `agent.client.v2` connection.
Session listing and ticket creation may remain authenticated REST operations;
there is no second active event stream for a Pi Build Session.

**Step 4: Switch the Pi Build route, but retain rollback code**

Route Pi Build sessions to `usePiWorkbench` and the new components. Keep the
legacy `agentTransport.ts`, SSE decoder, and server SSE endpoints dormant and
covered until Task 16 acceptance. Do not mix SSE events into the Pi reducer and
do not silently fall back to SSE when the WebSocket fails.

**Step 5: Verify behavior, accessibility, performance, and bundle size**

```powershell
Set-Location client
cmd /c npx vitest run src/test/piClientProtocol.test.ts src/test/PiBuildWorkbench.test.tsx src/test/PiBuildApproval.test.tsx src/test/PiBuildSteering.test.tsx src/test/PiBuildReconnect.test.tsx
cmd /c npm run lint
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
git diff --check
git add client/src/agent/workbench client/src/agent/runtime/piWorkbenchRuntime.ts client/src/agent/runtime/usePiWorkbench.ts client/src/agent/components/PiSessionTimeline.tsx client/src/agent/components/PiContextStatus.tsx client/src/agent/components/PiSessionTree.tsx client/src/agent/components/PiConnectionRecovery.tsx client/src/test/PiBuildWorkbench.test.tsx client/src/test/PiBuildApproval.test.tsx client/src/test/PiBuildSteering.test.tsx client/src/test/PiBuildReconnect.test.tsx
git commit -m "feat(agent): rebuild workbench for pi sessions"
```

### Task 16A: Static Pi SDK architecture gate — complete

`scripts/check_pi_sdk_architecture.py` and
`server/tests/test_pi_sdk_architecture.py` are complete as a focused structural
gate. They detect the documented import, transport, renderer-authority, SDK
host, and exact-package-pin violations, but are not product acceptance and do
not establish desktop, recovery, security, failure-injection, or
backup/restore evidence.

### Task 16B: Stabilize the baseline and synchronize acceptance facts

Repair deterministic Pi regressions before running the product gate, keep the
projection authority fail-closed, and make plans/matrices/subtree guidance
match the integrated Task 15 source. Freeze an explicit baseline suite; do not
use a substring `-k` expression because names such as `api_` accidentally
select unrelated Cloud AI tests.

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_cancellation.py server\tests\test_pi_durable_approval.py server\tests\test_pi_steering_queue.py server\tests\test_agent_client_workbench_projection.py server\tests\test_agent_client_websocket.py server\tests\test_agent_runtime_unit_of_work.py -q
```

Task 16B does not create the Task 16C acceptance artifacts, change CI, run the
clean-desktop gate, clear state, remove SSE, or remove DeepAgents.

### Task 16C: Run automated SDK parity, recovery, and security acceptance

**Files:**
- Create: `docs/acceptance/pi-coding-agent-sdk-cutover.md`
- Create: `server/tests/test_pi_sdk_acceptance.py`
- Create: `server/tests/test_agent_client_v2_acceptance.py`
- Create: `electron/test/pi-coding-agent-product.test.js`
- Modify: `scripts/check_pi_sdk_architecture.py`
- Modify: `.github/workflows/ci.yml`

**Step 1: Build the acceptance matrix**

Run automated contract and fixture acceptance with
`PI_SESSION_HOST=coding-agent` explicitly set. Cover trusted
prompt/context/template/Skill loading; no-tool/read/write/command turns;
approval reject/approve/restart; mutation rollback/unknown outcome;
compaction/retry/tree restore; steering/follow-up/cancel; client reconnect;
multi-session isolation; corrupt DB/protocol/resource input; Worker crash; and
large result references. Do not treat a Core-host run as SDK-host acceptance.

Add public-client failure injection for ticket expiry/replay/cross-owner use,
invalid subprotocol, duplicate commands, a crash between domain commit and
command acknowledgement, duplicate and missing event batches, stale socket
generations, reconnect races, slow-consumer backpressure, projection digest
mismatch, authoritative resync, and terminal-state replay. Verify that the
renderer never receives JWTs, Runtime Tokens, ticket digests, provider secrets,
or absolute private paths.

**Step 2: Integrate the existing architecture gate into CI**

Reuse `scripts/check_pi_sdk_architecture.py` and its focused tests from Task
16A as blocking CI gates; do not recreate them. Fail CI if production Pi Build
imports DeepAgents/LangGraph, activates
Goal/Phase/WorkUnit/subagent control, calls direct Pi local operations, loads Pi
credential/JSONL authority, or enables executable resources. Require the pinned
SDK and Gateway adapters. Also fail if public client code imports or mounts the
private `agent.pi.runtime.v1` Worker router, if the renderer uses the internal
Runtime Token, or if Pi Build has more than one live client event transport.

**Step 3: Run required acceptance**

```powershell
$env:PI_SESSION_HOST = "coding-agent"
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_sdk_acceptance.py server\tests\test_agent_client_v2_acceptance.py -q
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_cancellation.py server\tests\test_pi_durable_approval.py server\tests\test_pi_steering_queue.py server\tests\test_agent_client_workbench_projection.py server\tests\test_agent_client_websocket.py server\tests\test_agent_runtime_unit_of_work.py -q
npm run build:pi-runtime
node --test electron/test/pi-coding-agent-sdk-gate.test.js electron/test/pi-coding-agent-product.test.js
Set-Location client
cmd /c npx vitest run
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
.\.venv\Scripts\python.exe scripts\check_pi_sdk_architecture.py
git diff --check
```

Any required failure blocks cutover. Record exact package/runtime versions,
commands, test counts, and skipped cases. This automated gate is not a real
model or clean-desktop acceptance claim.

**Step 4: Commit evidence**

```powershell
git add docs/acceptance/pi-coding-agent-sdk-cutover.md server/tests/test_pi_sdk_acceptance.py server/tests/test_agent_client_v2_acceptance.py electron/test/pi-coding-agent-product.test.js scripts/check_pi_sdk_architecture.py .github/workflows/ci.yml
git commit -m "test(agent): accept pi coding agent sdk host"
```

### Task 16D: Run real Windows desktop, model, and failure-injection acceptance

Run the Task 16 matrix with `PI_SESSION_HOST=coding-agent` against a real
Windows desktop product: configured local and disposable hosted model paths,
the supervised Worker, two isolated sessions, permission restart,
cancellation, process crash/restart, public transport failure injection, and
renderer/log redaction. Run `npm run test:desktop`, then record a clean
Windows-user-data-root smoke with the exact runtime versions, test counts,
skips, logs, and artifacts. A focused green suite is not a substitute for this
gate.

### Task 16E: Rehearse backup and restore before destructive cutover

On a disposable production-shaped database, stop Agent writers/listeners and
prove the Task 17 backup manifest, read-only integrity verification, scoped
clear/restore, matching-Git rollback, and preservation of unrelated Workspace,
training, model, dataset, RAG, and user data. This rehearsal is required before
Task 17 but must not clear real user state.

### Task 17: Switch the Pi session-host default to Coding Agent SDK, clear legacy Agent state, and remove Agent SSE

**Files:**
- Modify: `server/agent_session/runtime_contract.py`
- Modify: `server/agent_session/repository.py`
- Modify: `server/agent_runtime/pi_provider.py`
- Modify: `server/api/agent_sessions.py`
- Modify: `electron/pi-runtime/worker.ts`
- Modify: `client/src/agent/workbench/AgentWorkbenchRoute.tsx`
- Modify: `client/src/agent/transport/agentTransport.ts`
- Modify: `client/src/AGENTS.md`
- Delete: `client/src/utils/agentSessionStream.ts`
- Modify: `server/.env.example`
- Create: `server/scripts/backup_and_clear_legacy_agent_state.py`
- Test: `server/tests/test_pi_sdk_default_cutover.py`
- Test: `client/src/test/PiBuildNoLegacyTransport.test.tsx`
- Modify: `docs/adr/0015-replace-deepagents-with-pi-runtime.md`
- Modify: `docs/adr/0017-adopt-pi-coding-agent-sdk-as-build-session-host.md`

**Step 1: Back up and clear**

Stop Agent writers, create a timestamped SQLite backup and manifest, clear old
Agent sessions/checkpoints/runtime bindings only, and preserve Workspace,
training, model, dataset, RAG, and user data. Make dry-run mandatory before
apply. Refuse apply while Agent prompts, runtime connections, client sockets,
or writer leases are active. Verify the backup by opening it read-only and
checking its manifest before deleting any row.

**Step 2: Change the SDK host default and remove the legacy transport closure**

Task 15D already switched the Pi Build renderer to Pi Workbench and public
`agent.client.v2`, but it did not change the private session-host default:
`server/agent_runtime/pi_provider.py` and `electron/pi-runtime/worker.ts`
currently default `PI_SESSION_HOST` to `core`. Change both defaults to
`coding-agent`, make missing SDK/runtime facts fail session creation with a safe
diagnostic, and remove the Core host as a runtime fallback. Keep a
Git/database rollback point, not a runtime dual-mode switch.

Atomically make `agent.client.v2` the only Pi Build product transport. Remove
the Agent Session SSE endpoints and query-token URL path, then remove the
complete production legacy frontend closure: begin from
`AgentWorkbenchRoute.tsx`, use a production import-closure inventory to fix the
exact `AgentWorkbenchPage`, `useAgentWorkbench`, `agentTransport`, and SSE
decoder deletion/modification set, and prove no legacy branch remains
reachable. Do not remove unrelated Training or evaluation SSE. A WebSocket
failure is visible and recoverable; it never activates a legacy transport.

Do not delete backend DeepAgents/LangGraph files in Task 17. Their consumer
inventory and dependency/runtime removal remain Task 18A/18B work.

**Step 3: Accept ADRs and verify**

Mark ADR-0015 and ADR-0017 Accepted only after Task 16 evidence. Run clean
desktop create/prompt/approval/restart/cancel/deliver smoke on the cleared DB.

```powershell
.\.venv\Scripts\python.exe -m pytest server\tests\test_pi_sdk_default_cutover.py server\tests\test_agent_client_v2_acceptance.py -q
npm run test:desktop
Set-Location client
cmd /c npx vitest run src/test/PiBuildNoLegacyTransport.test.tsx src/test/PiBuildReconnect.test.tsx
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
git diff --check
git add server/agent_session/runtime_contract.py server/agent_session/repository.py server/agent_runtime/pi_provider.py server/api/agent_sessions.py server/.env.example electron/pi-runtime/worker.ts client/src/agent/workbench/AgentWorkbenchRoute.tsx client/src/agent/transport/agentTransport.ts client/src/AGENTS.md client/src/test/PiBuildNoLegacyTransport.test.tsx server/scripts/backup_and_clear_legacy_agent_state.py server/tests/test_pi_sdk_default_cutover.py docs/adr/0015-replace-deepagents-with-pi-runtime.md docs/adr/0017-adopt-pi-coding-agent-sdk-as-build-session-host.md
git add -u client/src/agent client/src/utils/agentSessionStream.ts
git commit -m "feat(agent): default to coding agent sdk and remove legacy transport"
```

### Task 18A: Inventory and decouple non-Build DeepAgents consumers

Before deleting any DeepAgents dependency or legacy runtime file, produce a
tracked production reachability inventory. In particular, Cloud Chat currently
uses `DeepAgentsProjectChatRunner` through `server/api/cloud_chat.py`; this and
any other non-Pi consumer must be migrated or explicitly retained behind a
separate supported boundary. Task 18A does not remove packages, LangGraph, or
Cloud Chat behavior.

### Task 18B: Remove proven-unreachable Agent legacy runtime slices

**Files:**
- Delete: `server/agent_session/deepagents_runtime.py`
- Delete: `server/agent_session/deepagents_events.py`
- Delete: `server/agent_session/deepagents_checkpoint.py`
- Delete: DeepAgents-only tests and manifests identified by the architecture inventory
- Create: `docs/acceptance/pi-legacy-runtime-removal-inventory.md`
- Modify: `server/agent_session/runtime_factory.py`
- Modify: `pyproject.toml`
- Modify: `uv.lock`
- Modify: generated `server/requirements*.txt` through `uv export`
- Modify: `README.md`
- Modify: `README_EN.md`
- Modify: `AGENTS.md`
- Modify: `client/src/AGENTS.md`
- Modify: `server/agent_session/AGENTS.md`
- Modify: `docs/architecture-reference.md`

**Step 1: Remove one dependency slice at a time**

Generate a tracked architecture inventory before deleting anything. Delete
production DeepAgents/LangGraph paths first. Delete inactive
Goal/Phase/WorkUnit and legacy async-subagent execution code only after imports,
application assembly, migrations, historical read APIs, and acceptance fixtures
prove that no live consumer remains. Preserve the smallest read-only DTO and
projection compatibility needed to inspect backups and historical evidence;
historical compatibility must never reactivate execution.

**Step 2: Regenerate dependencies**

Use `uv lock` and `uv export`; never edit generated requirements manually.
Regenerate every tracked requirements profile whose source extra changed, not
only the all-in-one profile. Run `uv sync --frozen --extra all --extra dev`
after lock generation to prove the lock is installable.
Update docs to describe Pi Coding Agent SDK and the remaining Python capability
plane accurately, including root `AGENTS.md`, subtree guidance, README badges,
architecture reference, dependency profiles, and accepted/superseded ADRs.

**Step 3: Run full acceptance and commit**

```powershell
uv lock
uv export --extra all --no-dev --no-hashes --format requirements-txt -o server/requirements.txt
uv export --extra agent --extra rag --extra cua --extra modelhub --extra model-ops --no-dev --no-hashes --format requirements-txt -o server/requirements-api.txt
uv export --extra training --extra gpu --no-dev --no-hashes --format requirements-txt -o server/requirements-training.txt
uv export --extra inference --no-dev --no-hashes --format requirements-txt -o server/requirements-inference.txt
uv sync --frozen --extra all --extra dev
.\.venv\Scripts\python.exe -m pytest server\tests -m "not integration and not e2e" -q
npm run test:desktop
Set-Location client
cmd /c npx vitest run
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
.\.venv\Scripts\python.exe scripts\check_pi_sdk_architecture.py
git diff --check
git add -u server/agent_session server/tests
git add pyproject.toml uv.lock server/requirements.txt server/requirements-api.txt server/requirements-training.txt server/requirements-inference.txt README.md README_EN.md AGENTS.md client/src/AGENTS.md server/agent_session/AGENTS.md docs/architecture-reference.md docs/acceptance/pi-legacy-runtime-removal-inventory.md
git commit -m "refactor(agent): remove legacy agent runtimes"
```

## Deferred milestone — reconsider TypeScript Agent-store ownership after Tasks 16–18

Tasks 19–20 are intentionally outside the Pi-for-DeepAgents replacement
critical path. They require durable Python/TypeScript replay parity, an
exclusive writer lease, and a second irreversible ownership handoff. Re-open
this milestone only after Tasks 16–18 have complete acceptance evidence and a
fresh cost/benefit decision.

### Task 19 (deferred): Add the TypeScript Agent store behind an exclusive-writer lease

**Files:**
- Create: `electron/pi-runtime/store/schema.ts`
- Create: `electron/pi-runtime/store/reducer.ts`
- Create: `electron/pi-runtime/store/repository.ts`
- Create: `electron/pi-runtime/store/writer-lease.ts`
- Create: `electron/test/pi-agent-store.test.js`
- Create: `server/tests/fixtures/pi_agent_store_parity.json`
- Create: `server/core/migrations/021_agent_typescript_writer_lease.sql`
- Modify: `docs/adr/0016-migrate-agent-control-plane-to-typescript.md`

**Step 1: Prove read-only replay parity**

Replay shared snapshots, gaps, duplicates, approvals, interventions,
cancellation, compaction/tree facts, and unknown mutations through Python and
TypeScript. Include `agent.client.v2` command receipts, ticket scope facts,
public event cursors, projection digests, and terminal replay. Require
byte-equivalent normalized state before enabling any TypeScript write path.

**Step 2: Implement the exclusive writer**

Add migrations, journal, snapshots, outbox, idempotency, failure injection, and
a process-bound writer lease. The second writer and unsafe stale-owner recovery
must fail closed. Use the repository's shared ordered SQL migration files; do
not introduce a second schema lineage. Test writes only on disposable database
copies. Python remains the sole production Agent writer throughout Task 19;
the TypeScript writer is feature-gated and cannot open the live database.

**Step 3: Verify and commit**

```powershell
npm run build:pi-runtime
node --test electron/test/pi-agent-store.test.js
.\.venv\Scripts\python.exe -m pytest server\tests\test_agent_runtime_unit_of_work.py server\tests\test_agent_runtime_recovery.py -q
git diff --check
git add electron/pi-runtime/store electron/test/pi-agent-store.test.js server/tests/fixtures/pi_agent_store_parity.json server/core/migrations/021_agent_typescript_writer_lease.sql docs/adr/0016-migrate-agent-control-plane-to-typescript.md
git commit -m "feat(agent): add exclusive typescript agent store"
```

### Task 20 (deferred): Transfer the live Agent host and `agent.client.v2` to TypeScript

**Files:**
- Modify: `electron/pi-runtime/coding-agent-host.ts`
- Modify: `electron/pi-runtime/worker.ts`
- Modify: `electron/main.js`
- Modify: `electron/preload.js`
- Modify: `server/apps/routers.py`
- Modify: `server/api/agent_client.py`
- Create: `server/agent_runtime/capability_service.py`
- Delete: Python Agent runtime writers proven unused by inventory
- Create: `electron/test/pi-agent-host-cutover.test.js`
- Create: `docs/acceptance/pi-agent-host-typescript-cutover.md`
- Modify: `docs/adr/0016-migrate-agent-control-plane-to-typescript.md`

**Step 1: Freeze Python capability-service contracts**

TypeScript may call authenticated, versioned services for model sampling,
canonical tool execution, Workspace authorization, policy decisions, resources,
and artifacts. Python validates every request independently. No credential or
unrestricted path crosses the boundary. Reuse `agent.pi.runtime.v1` for the
already-frozen model/tool operation path. Add only missing narrow capability
operations; do not create a second general RPC surface.

**Step 2: Perform the exclusive handoff**

Stop Python Agent and client-protocol writes, reject new tickets, drain or close
public sockets, back up the database, acquire the TypeScript writer lease, and
replay/verify state. Only then start the TypeScript `agent.client.v2` listener
and expose its loopback endpoint to the renderer through narrow Electron IPC.
The renderer still obtains a short-lived ticket from authenticated Python REST.
At handoff, Python signs a one-time capability ticket with a process-scoped
private key; the TypeScript host validates it with the corresponding public key
and atomically consumes its identifier in the TypeScript-owned replay ledger.
The public ticket wire remains opaque and unchanged. The signing key, JWTs, and
Runtime Tokens never enter TypeScript, the renderer, a command line, or the
Agent database.

The TypeScript host reuses the exact Task 14 `agent.client.v2` fixture and
semantics; there is no v3 protocol and no simultaneous Python listener. Session
creation intent, command receipts, event batches, snapshots, acknowledgements,
resync, and backpressure move as one ownership unit. Do not run both writers or
both public WebSocket listeners. Remove Python writers only after the live
smoke passes.

Electron is the supported product host after this transfer. A web-only Agent
profile without a supervised TypeScript host must fail closed as unavailable;
it must not silently restart the Python listener or a legacy transport.

**Step 3: Run final acceptance**

```powershell
npm run build:pi-runtime
node --test electron/test/pi-agent-host-cutover.test.js
npm run test:desktop
.\.venv\Scripts\python.exe -m pytest server\tests -m "not integration and not e2e" -q
Set-Location client
cmd /c npx vitest run
cmd /c npm run typecheck
cmd /c npm run build
Set-Location ..
npm run test:runtime-pack
npm run test:package-policy
.\.venv\Scripts\python.exe scripts\check_pi_sdk_architecture.py
git diff --check
```

Record clean Windows install/start/restart/approval/mutation/compaction/
steering/delivery/data-retention evidence. Mark ADR-0016 Accepted only when all
required checks pass. Also verify endpoint discovery, one-time-ticket consume,
old-listener refusal, writer-lease exclusivity, rollback ordering, and Python
capability-process restart while the TypeScript host remains fail-closed.

**Step 4: Commit**

```powershell
git add -u server/agent_runtime
git add electron/pi-runtime/coding-agent-host.ts electron/pi-runtime/worker.ts electron/pi-runtime/store electron/main.js electron/preload.js electron/test/pi-agent-host-cutover.test.js server/apps/routers.py server/api/agent_client.py server/agent_runtime/capability_service.py docs/acceptance/pi-agent-host-typescript-cutover.md docs/adr/0016-migrate-agent-control-plane-to-typescript.md
git commit -m "refactor(agent): cut over to the typescript pi host"
```

## Final rollback policy

- Tasks 14–15 preserve the legacy Agent SSE implementation only as dormant
  rollback code. Pi Build never silently falls back to SSE or DeepAgents.
- Task 16 acceptance is the last gate before destructive state clearing and
  transport removal.
- Task 17 creates the default-cutover database backup and Git rollback point.
- Rolling back Task 17 stops all Agent writers/listeners, restores the verified
  backup and matching Git revision, then restarts the old stack. It is not a
  runtime toggle.
- Task 18 removal is reverted only from that rollback point, never through a
  mixed runtime.
- Before Task 20, Python remains the sole Agent-store writer.
- Task 20 stops the Python client listener and writer, backs up, acquires the
  TypeScript lease, verifies replay, then opens the TypeScript listener. A
  rollback closes TypeScript first, releases/verifies its lease, restores the
  backup and Python ownership, and only then reopens Python traffic.
- The untracked `pi/` checkout is never part of rollback or release artifacts.

## Deferred work

- Train/Hybrid Agent migration;
- subagents and delegated child sessions;
- arbitrary Pi extensions/packages/provider registration;
- parallel tool execution;
- task-level Git worktrees;
- Docker/WSL/remote sandbox providers;
- public extension ecosystem;
- automatic Trace-to-Train selection.
