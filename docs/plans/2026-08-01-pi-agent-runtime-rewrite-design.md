# Pi Agent Runtime Rewrite Design

**Date:** 2026-08-01

**Status:** Proposed; Phase 0 feasibility passed, final parity and cutover acceptance remain pending

**Scope:** Build Agent only; Train/Hybrid are temporarily disabled in the Workbench

## 1. Decision summary

Finetune Platform will replace the current DeepAgents/LangGraph execution stack with a Pi-based Agent runtime. This is an Agent-subsystem rewrite, not a compatibility wrapper around the existing graph.

The rewrite keeps the platform capabilities that already express product policy and durable business state:

- Workspace registration and path authorization;
- Canonical Tool Registry, Tool Policy, Tool Gateway, and controlled Build tools;
- Goal Plan, deterministic phase routing, typed WorkUnits, and failure budgets;
- Agent approval records, diff/verification evidence, and artifact limits;
- model/provider configuration, local inference, and Electron process supervision.

The rewrite replaces:

- `DeepAgentsSessionRunner` and `create_deep_agent` graph assembly;
- LangGraph checkpoints and DeepAgents-specific resume semantics;
- DeepAgents event mapping and built-in tool adaptation;
- the current Agent SSE command/event split;
- the existing Workbench Agent transport/store where it encodes the old protocol;
- old Agent sessions and checkpoints at final cutover.

Pi's low-level `@earendil-works/pi-agent-core` loop is the upstream execution kernel. Pi Coding Agent, Pi Server, Pi JSONL sessions, project extensions, and the unfinished durable AgentHarness are not adopted as product authorities.

The replacement has two horizons. The first horizon replaces DeepAgents while Python remains the Agent control-plane authority. Only after that cutover and dependency removal pass acceptance does a second horizon gradually move the Agent-only session host to TypeScript. Python continues to own model/provider access, Canonical Tool Gateway execution, Workspace policy, training, inference, RAG, and GPU services. The two languages never write the authoritative Agent journal concurrently.

## 2. Confirmed product constraints

- Personal/local-first product; optimize for one developer and one desktop machine.
- Build is the only task mode exposed during migration.
- All new Build sessions use Pi after cutover; no per-user compatibility matrix.
- Train/Hybrid task creation is disabled, but the standalone training platform remains intact.
- The current Build model/provider selection is reused.
- Frontend/backend Agent protocol is replaced directly; no SSE compatibility shim.
- Old Agent sessions are cleared at cutover after a recoverable local database backup.
- Steering is a durable queue consumed only at safe turn/tool-batch boundaries.
- Follow-up is queued for the next completed turn.
- Runtime state uses append-only events plus periodic snapshots.
- Large textual output uses bounded text plus workspace-scoped artifact references.
- Sandbox execution is abstracted first; stronger sandbox providers are connected later.
- Agent-modified files must eventually be restored through a new durable mutation ledger; the existing coding-diff evidence is not sufficient and is not treated as a restore mechanism.
- Local traces are recorded by default and require manual selection before any training use.

## 3. Alternatives

### A. Keep DeepAgents and add a Pi-inspired host

Rejected. It preserves the compatibility burden and does not achieve the requested replacement.

### B. Add Pi as a second provider beside DeepAgents indefinitely

Rejected as the final architecture. A short-lived internal fallback is allowed only until cutover acceptance; two loops never run for one session.

### C. Rewrite the whole Agent product in TypeScript around Pi Coding Agent

Rejected as an immediate rewrite. It would discard the existing Tool Gateway, approval, Workspace, training, model, and SQLite control planes. A later Agent-only TypeScript control-plane migration is permitted by ADR-0016, but only after the Pi replacement, through parity-tested slices and an exclusive-writer handoff.

### D. Python control plane plus a Pi Node runtime sidecar

Preferred pending the Phase 0 Spike. The platform remains authoritative for durable state and authority. The Pi process owns only model/tool iteration inside a bounded run.

### 3.1 Phase 0 go/no-go gate

Production implementation starts only after an executable Windows Spike proves all four facts:

1. Python-brokered model deltas drive Pi text and tool calls without provider secrets in Node.
2. A pending canonical invocation survives Node restart and resumes exactly once after approval without asking the model to regenerate the call.
3. Multiple tool calls remain deterministic and non-duplicated with Pi configured for sequential execution.
4. A supported Electron utility process loads the pinned Pi package, receives a process-scoped token safely, stops, and restarts under the existing packaging policy.

A failure is a design input, not permission to mock around the missing behavior. This gate passed on 2026-08-02 in commits `91ede1e` and `683d98e`; exact evidence is recorded in `docs/acceptance/pi-runtime-feasibility-spike.md`. ADR-0015 remains Proposed until the final parity gate also passes.

## 4. Target architecture

The diagram below is the first cutover architecture through DeepAgents removal:

```mermaid
flowchart TD
    UI["Electron Workbench"] <-->|"agent.client.v2 WebSocket"| API["Python Agent Control Plane"]
    API --> STORE["SQLite event journal + snapshots"]
    API --> ORCH["Goal Plan · Phase · WorkUnit"]
    API --> APPROVAL["Durable approval service"]
    API --> GATEWAY["Canonical Tool Gateway"]
    API <-->|"agent.pi.runtime.v1 WebSocket"| PI["Pi Node Runtime"]
    PI --> LOOP["pi-agent-core Agent Loop"]
    PI -->|"model.sample"| API
    PI -->|"tool.invoke"| API
    GATEWAY --> ENV["ExecutionEnvironmentProvider"]
    ENV --> LOCAL["Local workspace runtime"]
    ENV -.-> SANDBOX["Future sandbox/worktree runtime"]
    API --> TRACE["Local trace candidates"]
```

### 4.1 Process model

The Python API exposes an authenticated loopback WebSocket endpoint. The Pi runtime connects as a supervised worker and registers its protocol/runtime capabilities. Electron supervises API, training worker, inference service, and Pi runtime as separate processes.

Development may launch the same Pi worker with Node directly. The Phase 0 Spike proved Electron 39.1.0 / embedded Node 22.21.1 can load and run Pi 0.83.0 in a Windows utility process, survive stop/restart, and keep the token value outside the renderer. The current Electron 28.3.3 / Node 18.18.2 baseline is explicitly unsupported by Pi and must be upgraded before production worker integration. No renderer code can connect directly to the Pi worker.

### 4.2 First-cutover authority boundaries

| Concern | Authority |
|---|---|
| next model/tool iteration | Pi loop |
| selected model and provider secrets | Python model broker |
| active tool catalog | phase/work-unit projection compiled by Python |
| tool input validation and execution | Canonical Tool Gateway |
| approval and trust | Python approval service |
| Workspace and file authority | Workspace/path policy |
| session status and terminal state | Agent state machine |
| Goal Plan, Phase, WorkUnit | platform orchestration |
| transcript, journal, snapshots | platform SQLite |
| UI projection | canonical Agent events |

Pi never receives provider API keys, arbitrary host paths, executable tool handlers, or permission authority.

### 4.3 Post-replacement control-plane horizon

After the Pi replacement is accepted, the long-term boundary becomes:

```mermaid
flowchart TD
    UI["Electron Workbench"] <-->|"agent.client.v2"| HOST["TypeScript Agent Host"]
    HOST --> STORE["Agent SQLite journal · snapshots · outbox"]
    HOST --> PI["pi-agent-core loop"]
    HOST --> ORCH["Goal · Phase · WorkUnit reducers"]
    HOST <-->|"agent.platform.service.v1"| PY["Python Capability Plane"]
    PY --> MODEL["Model/provider broker"]
    PY --> TOOL["Canonical Tool Gateway"]
    PY --> WORKSPACE["Workspace · policy · artifacts"]
    PY --> AI["Training · inference · RAG · GPU"]
```

This is not a second runtime running beside the Python Agent host. Migration permits read-only shadow reduction, then transfers an exclusive Agent-store writer lease. Before transfer Python writes Agent state; after transfer TypeScript writes Agent state. Python capability services remain independently validating authorities for every requested operation.

## 5. Runtime protocol

Two protocols are separate even though both use WebSocket.

### 5.1 Internal protocol: `agent.pi.runtime.v1`

The Pi worker connects to an internal loopback endpoint and authenticates with a Python-generated, process-scoped runtime token. Electron receives the token only as a child-process launch secret and never persists, logs, or exposes it to the renderer. Python is the sole token issuer and verifier. Frames are strict JSON objects with:

```text
schema_version, frame_id, correlation_id, session_id,
operation_id, sequence, type, sent_at, payload
```

Unknown fields and unknown frame types fail closed. Maximum control-frame size is 1 MiB. Large results are never embedded in frames.

Commands from Python include:

- `runtime.start_turn`
- `runtime.cancel`
- `runtime.enqueue_steering`
- `runtime.enqueue_followup`
- `runtime.resolve_approval`
- `runtime.restore`
- `runtime.close_session`

Requests from Pi include:

- `model.sample`
- `tool.invoke`
- `runtime.snapshot_candidate`
- `runtime.heartbeat`

Events from Pi include turn/message/tool/queue lifecycle facts. Every accepted command is journaled before its acknowledgement is returned.

### 5.2 Client protocol: `agent.client.v2`

Workbench obtains a short-lived, single-use WebSocket ticket over authenticated REST, then opens one multiplexed socket. Commands and events share the connection:

- prompt, interrupt, approve/reject, steering, follow-up;
- authoritative session snapshot;
- ordered event batches and acknowledgements;
- reconnect with last applied sequence;
- resync when the requested sequence is outside retention.

REST remains for Workspace/model/settings discovery. Agent execution no longer uses EventSource/SSE.

## 6. Model bridge

Pi receives a custom `streamFn`. It sends canonical model requests to Python, which uses the existing model/provider selection and returns normalized streaming events. This keeps secrets, local inference routing, provider retries, and usage accounting in the existing control plane.

The bridge must support:

- text deltas;
- tool-call start/delta/end;
- reasoning metadata only when the provider safely exposes it;
- token/usage facts;
- cancellation and provider timeout;
- strict association between tool-call IDs and results.

The first release uses the same model selected for the Build session. Pi's provider catalog is not a second model registry.

## 7. Tool execution and approval

Pi receives generated tool schemas from the canonical registry. Generated `AgentTool.execute()` implementations do not touch the filesystem or spawn processes. They send `tool.invoke` to Python.

The first production-capable bridge fixes Pi to `toolExecution: "sequential"`. Parallel calls are not enabled until ordering, cancellation, approval, idempotency, and result association have a separate acceptance suite.

The Tool Gateway remains the only execution path:

```text
Pi tool call
→ canonical name resolution
→ strict input validation
→ phase/work-unit projection
→ policy decision
→ approval suspension if required
→ execution environment dispatch
→ result validation/redaction
→ canonical tool result
```

For `ask`, Python persists the invocation and moves the session to `waiting_approval`. The Pi promise may wait while the process is alive. After a crash, Python restores the exact stable invocation; approval resumes that invocation at most once without asking the model to generate it again.

Non-idempotent invocations are never automatically replayed. Read-only retry-safe tools may retry only with the same idempotency key and a persisted proof that execution did not complete.

## 8. Session journal and recovery

SQLite remains the sole fact source. A new `AgentRuntimeUnitOfWork` commits the accepted runtime command, runtime journal rows, session status, approval/outbox facts, and public projection rows in one transaction. Broadcasters consume the outbox only after commit; they never create the authoritative event. New runtime tables store:

- runtime bindings and negotiated capabilities;
- append-only runtime operations/events;
- periodic reduced snapshots;
- steering/follow-up queue entries and consumption facts;
- model request lifecycle;
- tool invocation lifecycle and approval association.

Public Agent events and parts remain separate projections used by Workbench. Pi JSONL storage is not used.

Recovery defaults:

| Interrupted state | Recovery |
|---|---|
| provider stream | mark interrupted; do not auto-retry |
| assistant message durably stored | continue from stored message |
| read-only retry-safe tool with no completion | bounded retry |
| mutating tool with unknown outcome | manual review; never replay |
| approval requested before execution | restore same pending invocation |
| steering accepted but not consumed | restore queue entry |
| consumed steering | consumption ID prevents replay |

Snapshots are acceleration structures, not independent truth. Replay always starts after the snapshot's journal sequence.

### 8.1 Mutation ledger and restoration

Before any write/edit operation, the platform records a mutation intent containing the canonical workspace-relative path, pre-image hash, bounded pre-image backup reference, invocation ID, and session ID. Successful completion records the post-image hash and verification evidence. Restoration:

- is scoped to mutations owned by one session;
- compares the current hash with the recorded post-image before overwriting;
- refuses concurrent or external changes and moves the session to manual review;
- restores in reverse mutation order;
- records restoration approval, result, and new hash in the same journal;
- never relies on Pi messages, LangGraph checkpoints, or a rendered diff.

Binary or oversized pre-images use a managed workspace artifact store with explicit limits. If a safe backup cannot be created, the mutation is denied before execution.

### 8.2 Large tool results

Canonical tool results carry bounded inline text plus an optional `result_ref`. A managed read-result tool resolves only session-owned references, enforces size/range limits, and returns redacted text. Pi never receives an unrestricted virtual filesystem or host path through a result reference.

## 9. Goal Plan, Phase, and WorkUnit

The existing deterministic orchestration remains, but all DeepAgents-specific adapters are removed.

- Goal Plan still uses the current Build model through the bounded planner call.
- Phase Controller compiles the allowed canonical tools for the next safe boundary.
- Each parent or child WorkUnit starts a bounded Pi turn with an immutable scope.
- Explore/Review children remain read-only until worktrees are implemented.
- The existing maximum child concurrency remains two.
- Every WorkUnit failure uses Goal Plan `max_phase_retries`.
- Steering is consumed only at WorkUnit/turn boundaries.
- A runtime crash cannot widen WorkUnit scope or tool authority.

## 10. Frontend rewrite boundary

The Workbench runtime and transport are rewritten around `agent.client.v2`. Visual components may be reused only when they consume the new runtime-agnostic projection.

Required UX:

- one durable task timeline rather than raw runtime events;
- immediate streamed output with reconnect/resume indication;
- explicit queued steering and follow-up state;
- one approval card for one canonical invocation;
- clear phase and WorkUnit progress;
- file mutations, diff, tests, and final verification shown as evidence;
- Pi/DeepAgents implementation names hidden from normal product UI.

## 11. Cutover and deletion policy

This project has no published compatibility obligation. Final cutover therefore performs a clean break:

1. stop Agent runtime services;
2. create a timestamped local backup of the application and LangGraph databases;
3. clear Agent sessions, parts, events, subtasks, runtime journals, and LangGraph checkpoints;
4. preserve users, Workspaces, models, datasets, training records, outputs, and project files;
5. only after the full acceptance matrix, make Pi the default and only Build runtime;
6. reject Train/Hybrid task creation with an explicit temporary-unavailable response;
7. remove DeepAgents/LangGraph dependencies and old code after acceptance.

## 12. Non-functional requirements

- **Durability:** accepted prompt/steering/follow-up/approval commands have RPO 0.
- **Recovery:** API or Pi runtime restart returns active sessions to a safe state within 30 seconds.
- **Ordering:** session journal sequence is monotonic; duplicate frames and reconnects are idempotent.
- **Security:** loopback only, authenticated runtime worker, strict schemas, no secrets or absolute paths in public events.
- **Backpressure:** bounded command/event queues; overload returns an explicit retryable error.
- **Performance:** local protocol overhead below 100 ms p95 excluding model/tool execution; streaming remains incremental.
- **Limits:** execute output remains bounded at 500,000 bytes; UI text remains bounded by existing limits; larger content uses safe artifact references.
- **Observability:** every turn, model request, tool invocation, approval, reconnect, and recovery has correlation IDs and safe metrics.
- **Rollback during development:** Pi remains an opt-in test provider until acceptance. Before final database cutover, `AGENT_RUNTIME_PROVIDER=deepagents` remains the production default.

## 13. Failure modes

| Failure | Required behavior |
|---|---|
| Pi worker unavailable | Build creation fails explicitly; no silent DeepAgents fallback after final cutover |
| WebSocket disconnect | journal retained; reconnect and capability renegotiation |
| model stream interrupted | append interrupted event; do not invent assistant completion |
| duplicate tool request | same invocation ID returns stored result or pending state |
| unknown tool/schema | deny before execution |
| approval after cancellation | reject as stale |
| mutating tool outcome unknown | `needs_manual_review` |
| event gap in Workbench | authoritative snapshot plus replay |
| snapshot corrupt | discard snapshot and replay journal |
| Pi protocol version mismatch | fail startup with actionable diagnostics |

## 14. Acceptance boundary

DeepAgents can be deleted only when Pi passes:

- controlled Build read/write/execute/test golden paths;
- approval before execution and restart-safe exact resume;
- empty/blocked tool projections exposing zero tools;
- Goal Plan → Phase → WorkUnit → Review → Deliver;
- cancellation, steering, follow-up, runtime restart, and API restart;
- diff coverage and final verification gates;
- model-provider and local-inference test matrix;
- Workbench reconnect, snapshot, event deduplication, and stale-response tests;
- Electron start/stop/restart/package-policy tests;
- security checks for paths, secrets, frame limits, and tool bypass;
- fixed Agent Eval scenarios at or above the current DeepAgents baseline.
- the Phase 0 Spike: Python model streaming, exact approval resume after Node restart, sequential multi-tool ordering without duplicates, and Windows Electron utility-process loading;
- mutation ledger restoration with concurrent-change refusal;
- atomic runtime UnitOfWork/outbox crash tests;
- managed `result_ref` retrieval and authorization tests;
- a repository-wide production import inventory proving every DeepAgents/LangGraph consumer has been replaced or explicitly retained for a non-Agent concern.

ADR-0015 moves from Proposed to Accepted only after these facts are recorded. ADR-0011 remains Accepted until that same cutover change.
