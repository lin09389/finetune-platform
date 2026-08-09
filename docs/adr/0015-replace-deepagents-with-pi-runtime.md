# ADR-0015: Replace DeepAgents with a Pi-Based Build Runtime

## Status

Proposed

## Context

The platform has completed a canonical Tool Platform, deterministic Goal Plan and phase routing, and durable typed WorkUnit orchestration. DeepAgents now acts mainly as the model/tool iteration engine behind those platform-owned boundaries.

The project is personal, local-first, and not yet published. It therefore has no external Agent-session compatibility requirement. Maintaining DeepAgents/LangGraph adapters, checkpoints, built-in tool exclusions, event translation, and resume semantics creates more complexity than replacing the remaining loop boundary.

The local Pi repository exposes a small, tested model/tool loop with steering, follow-up, cancellation, tool hooks, deterministic tool-result ordering, and a custom model stream function. Tasks 1–8 proved that boundary. Subsequent review found that the published Pi Coding Agent SDK also exposes mature prompt/resource/Skill/compaction/session behavior that can be reused without adopting Pi Server or surrendering platform capability authority; ADR-0017 governs that refinement.

## Proposed Decision

Evaluate `@earendil-works/pi-agent-core` as the Build Agent's model/tool iteration kernel, then adopt it and remove DeepAgents/LangGraph only after the feasibility and parity gates below pass.

Run Pi in a supervised Node sidecar. For this ADR's replacement cutover, keep the Python platform authoritative for session lifecycle, Workspace authority, model/provider access, tool policy and execution, approvals, Goal Plan, Phase, WorkUnits, persistence, and public events.

A later Agent-only TypeScript control-plane migration is governed separately by ADR-0016. It is not part of accepting this ADR and cannot begin before DeepAgents removal. Python remains the long-term capability plane for models, tools, Workspace policy, training, inference, RAG, and GPU work.

Use two versioned bidirectional WebSocket protocols:

- `agent.pi.runtime.v1` between Python and the Pi worker;
- `agent.client.v2` initially between Python and Workbench, then between the
  TypeScript Agent host and Workbench only after ADR-0016's exclusive handoff.

Use append-only SQLite runtime events plus periodic snapshots. Do not use Pi JSONL sessions as a second fact source.

All Pi tools are generated adapters over the Canonical Tool Gateway. Pi built-in filesystem, shell, extension, and package execution paths are disabled in production.

The first and final migrated product mode is Build. Train/Hybrid task creation is temporarily disabled. Old Agent sessions and LangGraph checkpoints are backed up and cleared at final cutover. No frontend or session compatibility shim is retained after Task 17; Tasks 14–16 may keep dormant rollback code until acceptance.

## Consequences

### Positive

- Removes DeepAgents built-in tool and checkpoint coupling.
- Gives the product direct control of the loop protocol and recovery semantics.
- Reuses the completed policy, approval, phase, WorkUnit, and evidence foundations.
- Enables durable steering/follow-up and a cleaner Workbench protocol.
- Reduces long-term runtime dependency surface to a small Pi kernel plus platform adapters.

### Negative

- Requires a cross-language runtime protocol and supervised Node process.
- Durable approval resume and crash recovery must be implemented by the platform.
- The Workbench transport/store and Agent API change incompatibly.
- Electron must move from version 28 to a supported release with a compatible Node runtime.
- Train/Hybrid Agent modes are temporarily unavailable.

### Neutral

- Standalone training, inference, datasets, models, RAG, and Workspace features remain.
- The platform remains a deterministic orchestrator, not a second model planner.
- Task-level worktrees and stronger sandbox providers remain separate follow-up work.

## Alternatives Considered

### Keep DeepAgents permanently behind AgentRuntimeProvider

Rejected because it retains the exact adapter and checkpoint burden this rewrite is intended to remove.

### Use Pi Coding Agent and Pi Server wholesale

Rejected because their session, extension, permission, and transport assumptions do not match the platform's security and durability boundaries; Pi Server is experimental.

ADR-0017 does not reverse the rejection of wholesale adoption. It proposes the
published Pi Coding Agent SDK as a behavioral host with platform model, tool,
resource, and persistence adapters; local operations, credentials, JSONL
authority, unrestricted extensions, packages, and Pi Server remain excluded.

### Port Pi's loop to Python

Rejected because it creates an untracked fork of the algorithm and forfeits upstream tests and fixes.

### Rewrite the whole control plane in TypeScript immediately

Rejected because it couples this runtime replacement to mature Tool Gateway, Workspace, training, model, and durability capabilities. ADR-0016 permits a later gradual migration of the Agent-only host while retaining those Python services.

## Conditional Supersession

- This ADR does not supersede ADR-0011 while its status is Proposed.
- After acceptance and final cutover, it will supersede ADR-0011's production-loop decision and the DeepAgents runtime-ownership clauses of ADR-0012.
- Does not supersede ADR-0012's platform-owned orchestration decision.
- Does not supersede ADR-0013's typed WorkUnit contracts and authority rules.

## Guardrails

- A session is bound to exactly one runtime.
- Pi cannot execute tools or access provider secrets directly.
- Accepted commands are persisted before acknowledgement.
- Mutating tools with unknown outcomes are never automatically replayed.
- Unknown protocol frames, tools, capabilities, and missing facts fail closed.
- No old session is resumed through the new runtime.
- DeepAgents is removed only after the recorded acceptance matrix passes.
- Pi starts with `toolExecution: "sequential"`; parallel tool execution is a separately evaluated future optimization.
- The high-risk Spike must prove model streaming, exact approval resume after a Node restart, multi-tool ordering without duplicate execution, and Windows Electron utility-process loading before production implementation begins.
- Runtime events, public projections, approval/outbox facts, and session status changes commit through one platform unit of work.
- File restoration requires a durable mutation ledger; coding-diff evidence alone is not a restore mechanism.
- ADR-0011 remains Accepted until the final acceptance record authorizes this ADR to become Accepted.
- ADR-0016 remains Proposed and post-cutover; accepting this ADR does not transfer Agent journal ownership to TypeScript.
- ADR-0017 supersedes this ADR's Pi Core-only session-host detail if its SDK gate passes; the provider/tool/security and single-writer guardrails remain in force.
- ADR-0019 governs the separate public `agent.client.v2` and private
  `agent.pi.runtime.v1` transport boundaries.

## References

- `docs/plans/2026-08-01-pi-agent-runtime-rewrite-design.md`
- `docs/plans/2026-08-01-pi-agent-runtime-rewrite.md`
- `docs/adr/0001-agent-session-as-primary-agent-runtime.md`
- `docs/adr/0012-platform-owned-orchestration-around-deepagents.md`
- `docs/adr/0013-use-typed-work-units-for-controlled-build-orchestration.md`
- `docs/adr/0016-migrate-agent-control-plane-to-typescript.md`
- `docs/adr/0017-adopt-pi-coding-agent-sdk-as-build-session-host.md`
- `docs/adr/0019-separate-public-agent-client-and-private-pi-worker-transports.md`
- `pi/packages/agent/src/agent-loop.ts`
- `pi/packages/coding-agent/src/core/sdk.ts`
