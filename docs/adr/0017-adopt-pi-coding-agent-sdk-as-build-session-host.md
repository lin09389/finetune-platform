# ADR-0017: Adopt Pi Coding Agent SDK as the Build Session Host

## Status

Proposed

> Partially superseded by [ADR-0020](0020-use-native-pi-model-providers-with-python-granted-credentials.md)
> (2026-08-16): the model-broker clauses — provider/model sampling through the
> Python Model Broker and credentials never crossing into the Pi worker — are
> replaced by native model providers with Python-granted session credentials.
> Session, journal, tool, and approval authority decisions stand.

## Context

Tasks 1–8 of the Pi rewrite proved a secure, durable Pi Core integration with
Python-authoritative model access, canonical tools, approvals, mutation
recovery, steering, follow-up, and cancellation. Continuing with Pi Core alone
would require the project to independently rebuild the higher-level session,
prompt, Skill, compaction, retry, and tree features already exposed by the Pi
Coding Agent SDK.

The project is personal, local-first, and not yet published. It can simplify
the architecture without preserving old Agent-session compatibility, but it
must not weaken Workspace isolation, approval, secret, or durable recovery
boundaries.

## Decision

Adopt pinned `@earendil-works/pi-coding-agent` public SDK APIs as the sole live
Build Session behavior host after Task 8.5 passes.

Reuse `AgentSession`, Pi system-prompt assembly, trusted resource loading,
prompt templates, Skills, compaction, retry, steering/follow-up, and
session-tree semantics. Do not copy or fork upstream source.

Replace Pi capability boundaries with platform adapters:

- provider/model sampling goes through the Python Model Broker;
- all tools go through the Canonical Tool Gateway and existing HITL/mutation
  ledger;
- Pi local filesystem/Bash operations are disabled;
- Pi auth/model credential files are disabled;
- Pi JSONL is not an authoritative store;
- arbitrary extensions, packages, provider registration, and executable
  project hooks are disabled.

New Pi Build sessions do not activate the platform Goal Planner, Phase
Controller, typed WorkUnit orchestrator, or legacy async-subagent decision
tools. Historical facts remain readable until final session clearing.

## Consequences

### Positive

- Reuses the strongest maintained parts of the Pi product rather than
  reimplementing them locally.
- Removes two large duplication surfaces: DeepAgents adapters and the
  platform-owned session/planning stack created around DeepAgents.
- Keeps model credentials, filesystem/process authority, approvals, and ML
  capabilities inside existing platform boundaries.
- Aligns the long-term Agent host with TypeScript without rewriting training,
  inference, RAG, Workspace, or GPU services.

### Negative

- The project depends on a larger Pi package and more of its public SDK
  compatibility surface.
- A custom model-runtime, resource, tool-operation, and persistence adapter
  suite is required.
- Pi SDK upgrades require contract and clean-desktop acceptance testing.
- Existing Goal/Phase/WorkUnit code becomes migration debt until removal.

### Neutral

- Build remains the only migrated Agent mode.
- Python remains the capability plane.
- Parallel Pi tool execution and subagents remain deferred.

## Alternatives Considered

### Keep Pi Core only

Rejected as the long-term target because it requires local reimplementation of
Pi Coding Agent session behavior.

### Adopt Pi Coding Agent wholesale

Rejected because local operations, credential storage, JSONL authority, and
unrestricted extensions would bypass platform security and durability.

### Keep DeepAgents and use Pi only as reference

Rejected by ADR-0015 and the completed Pi feasibility/runtime work.

## Guardrails

- Task 8.5 is a hard gate and must use the published package, not the untracked
  `pi/` checkout as a runtime dependency.
- One session has one live host and one durable writer.
- Explicit Pi selection never falls back to DeepAgents.
- Provider credentials never cross into the Pi worker.
- Production tools are Gateway adapters only; missing adapters project zero
  tools.
- Resource loading is declarative, provenance-tracked, bounded, and
  non-executable.
- A failed or unknown mutation is never automatically replayed.
- ADR-0015 and ADR-0016 remain Proposed until their respective acceptance
  gates; this ADR supersedes ADR-0015's rejection of the Pi Coding Agent SDK
  and ADR-0016's requirement to port Goal/Phase/WorkUnit orchestration.
- ADR-0019 governs the Workbench connection and keeps it separate from the
  private Pi Worker transport used by this SDK host.

## References

- `docs/plans/2026-08-08-pi-coding-agent-sdk-adoption-design.md`
- `docs/plans/2026-08-08-pi-coding-agent-sdk-cutover.md`
- `docs/plans/2026-08-01-pi-agent-runtime-rewrite.md`
- `docs/adr/0015-replace-deepagents-with-pi-runtime.md`
- `docs/adr/0016-migrate-agent-control-plane-to-typescript.md`
- `docs/adr/0019-separate-public-agent-client-and-private-pi-worker-transports.md`
- `pi/packages/coding-agent/src/index.ts`
- `pi/packages/coding-agent/src/core/sdk.ts`
