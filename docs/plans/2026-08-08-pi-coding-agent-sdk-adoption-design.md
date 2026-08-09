# Pi Coding Agent SDK Adoption Design

## Status

Validated direction for the post-Task-8 Build runtime. Implementation remains
gated by Task 8.5 and ADR-0017 remains Proposed until the acceptance matrix
passes.

## Requirements

### Product requirements

- Build is the only Agent mode during migration; Train/Hybrid Agent creation
  remains disabled.
- Reuse Pi Coding Agent's `AgentSession`, native system-prompt assembly,
  project-context loading, prompt templates, Skills, compaction, retry,
  steering/follow-up, and session-tree behavior.
- Remove DeepAgents/LangGraph and the platform's duplicate Goal/Phase/WorkUnit
  runtime after parity is proven.
- Keep the existing Workbench approval, diff, evidence, recovery, and local
  desktop experience.

### Non-functional requirements

- Local single-user operation remains the default and requires no Redis,
  PostgreSQL, or remote sandbox.
- RPO is zero for acknowledged commands and approval decisions. A committed
  mutating invocation is never automatically replayed after an unknown outcome.
- Exactly one process owns authoritative Agent writes. Shadow replay may read;
  Python and TypeScript never write the same Agent state concurrently.
- Provider credentials never enter Electron renderer, runtime frames, Pi
  settings/auth files, command lines, logs, public events, or persisted session
  content.
- Missing model, Workspace, policy, runtime, tool, or protocol facts fail
  closed. Explicit Pi selection never falls back to DeepAgents.
- One supervised Pi worker remains sufficient for the personal desktop product.
  Queue, tool-result, and large-output bounds remain explicit and tested.
- Windows packaging uses the pinned Node/Electron runtime already proven by the
  Pi utility-process acceptance tests.

## Alternatives

### Continue with Pi Core plus platform-owned session features

This is the current Task 1–8 implementation. It preserves maximum platform
control, but requires rebuilding prompt engineering, resource discovery,
Skills, compaction, retry, session trees, and many lifecycle details already
maintained upstream. Rejected as the long-term target.

### Adopt Pi Coding Agent wholesale

This would enable its local tools, auth/model storage, JSONL sessions,
extensions, packages, and CLI assumptions. It has the smallest adapter surface
but creates competing security and durability authorities. Rejected.

### Adopt the SDK behavioral host with platform capability adapters

Recommended. Pi Coding Agent owns live Build Session behavior. Python remains
the authority for providers, canonical tools, Workspace policy, approvals,
artifacts, training, inference, RAG, and GPU coordination. Pi's public SDK is
used directly; no upstream source is copied.

## Target architecture

```mermaid
flowchart TD
    UI["Electron Workbench"] --> CLIENT["Public agent.client.v2"]
    CLIENT --> PYCLIENT["Python Client Gateway during Tasks 14–19"]
    PYCLIENT --> STORE["Python single-writer Agent journal · snapshots · outbox"]
    STORE --> HOST["Supervised TypeScript Pi Host"]
    HOST --> SESSION["Pi Coding Agent AgentSession"]
    SESSION --> RES["Trusted Resource Adapter"]
    RES --> PROMPT["Pi prompt assembly · context · templates · Skills"]
    SESSION --> CMP["Pi compaction · retry · session tree"]
    SESSION --> MODEL["Platform ModelRuntime Adapter"]
    SESSION --> TOOLS["Pi ToolDefinitions with platform operations"]
    MODEL --> PYMODEL["Python Model Broker"]
    TOOLS --> GATEWAY["Python Canonical Tool Gateway"]
    GATEWAY --> POLICY["Workspace · policy · HITL · mutation ledger"]
    PYMODEL --> CAP["Models · secrets · cloud/local inference"]
    POLICY --> CAP2["Files · commands · artifacts · tests"]
```

`agent.client.v2` is never mounted on the private loopback
`agent.pi.runtime.v1` Worker router. During Tasks 14–19 Python terminates the
public client connection and remains the sole Agent-store writer. Task 20 moves
the same protocol and store ownership together to the TypeScript host after
stopping Python; it does not run two listeners or two writers.

## Ownership boundaries

Pi Coding Agent owns live prompt assembly, active tool names, turn execution,
steering/follow-up drain points, retry, compaction decisions, and in-memory
session-tree operations. It does not own provider credentials, unrestricted
host paths, process spawning, approval authority, or durable application state.

The platform initially keeps SQLite as the sole durable fact source. Pi
`SessionManager.inMemory()` is used behind a persistence adapter; normalized Pi
session entries and snapshot candidates are committed through the existing
runtime UnitOfWork. Pi JSONL is disabled. Task 19 proves a TypeScript store only
against disposable databases; Task 20 may transfer the same live Agent store
behind an exclusive-writer lease, but it does not introduce a second store.

Python owns provider/model resolution and streams through `model_broker.py`.
The SDK receives a model-runtime adapter that implements sampling over
`agent.pi.runtime.v1` and has no credential-loading path. Python also owns the
Canonical Tool Gateway. Pi-native tool definitions, truncation, diff details,
and prompt guidance may be reused, but every operation delegates to the
Gateway. `createLocalBashOperations` and direct local file operations are never
used in production.

## Resource and extension policy

The trusted resource adapter may load the Pi default system prompt,
Workspace-scoped `AGENTS.md` context, platform-curated append prompts, prompt
templates, and declarative Skills. Resource provenance and content digests are
persisted with the session snapshot.

Arbitrary extensions, packages, provider registration, native code, and
project-supplied executable hooks are disabled at the adapter boundary. A
future extension feature requires a separate capability manifest, trust UI,
and isolation decision; it is not implicitly enabled by adopting the SDK.

## Orchestration simplification

New Pi Build sessions stop activating the platform Goal Planner, Phase
Controller, typed WorkUnit orchestrator, and legacy async-subagent tools. These
components solved limitations of the previous DeepAgents integration but would
duplicate Pi session planning and create competing control flow.

Existing facts remain readable for audit and rollback until final session
clearing. Planning becomes a Pi prompt/Skill concern, not a second model loop.
No replacement subagent system is introduced during cutover. If delegation is
later needed, it must be a Pi-native, bounded tool whose child session has an
immutable scope and no nested delegation.

## Failure and rollback model

- SDK import, version, Node-engine, or adapter mismatch: fail Task 8.5; retain
  the accepted Task 8 Pi Core path.
- Resource diagnostic or untrusted executable resource: expose a safe
  diagnostic and project no affected resource; never silently execute it.
- Model broker unavailable: journal terminal/retry facts through the existing
  boundary; Pi receives no provider secret or fallback credential.
- Tool/approval unknown outcome: keep the existing manual-review semantics.
- Host restart: restore from the platform snapshot/journal, rebuild an in-memory
  Pi session, and replay only safe accepted commands.
- During Tasks 14–15, rollback restores the accepted Task 13 Python-hosted SDK
  authority and legacy Agent SSE revision; it does not select Pi Core or
  DeepAgents for an explicit Pi Session. Task 17 and later rollback uses the
  matching preserved Git revision and verified database backup.
- During writer transfer, stop the old writer, back up, acquire the exclusive
  lease, replay/verify, then start the new writer. Dual writers are forbidden.

## Acceptance summary

The cutover is accepted only when a clean Windows desktop run proves native Pi
prompt/Skill loading, compaction/restart, read/write/command approval, mutation
restore, steering/follow-up, cancellation, diff/evidence delivery, and secret
non-disclosure. Architecture inventory must show no production DeepAgents,
LangGraph, platform Goal/Phase/WorkUnit activation, direct Pi local operations,
Pi credential store, Pi JSONL authority, or unrestricted extension loading.
