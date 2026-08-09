# ADR-0016: Gradually Migrate the Agent Control Plane to TypeScript

## Status

Proposed

## Context

The Pi runtime replacement now has strict cross-language contracts, an atomic Python runtime journal, a supervised Electron utility worker, and a real TypeScript Pi session runner. Task 3C proves that the TypeScript runtime can consume Python-brokered model streams without provider credentials.

Keeping every Agent lifecycle concern in Python forever would leave a permanent split between the Pi loop and its session host. Rewriting the whole platform in TypeScript would discard mature Python capabilities for models, tools, Workspace policy, training, inference, RAG, and GPU coordination. Migrating while both languages write the same Agent state would create an unsafe dual authority.

## Proposed Decision

Complete the Pi-for-DeepAgents replacement first. After DeepAgents removal is accepted, migrate only the Agent control plane to TypeScript in independently reversible slices:

1. reducer and protocol parity as a read-only shadow;
2. Agent-only journal, snapshots, and outbox behind an exclusive-writer lease;
3. session host, runtime binding, queues, cancellation, and approval orchestration;
4. Pi Coding Agent session entries, trusted resource manifests, compaction, retry, and tree state;
5. `agent.client.v2` termination and final Agent-host cutover.

Python remains the capability plane for provider/model access, Canonical Tool Gateway execution, Workspace/path authorization, policy evaluation, artifacts, training, inference, RAG, and GPU work. TypeScript calls those capabilities through a strict, versioned, authenticated internal protocol. Provider credentials and unrestricted host paths do not enter the TypeScript Agent host.

The Agent journal has exactly one authoritative writer. Read-only shadow replay is allowed; dual writes are forbidden. Writer transfer requires a stopped old host, timestamped backup, exclusive lease acquisition, deterministic replay verification, and a recorded rollback point.

## Consequences

### Positive

- Pi loop, Pi Coding Agent session behavior, and long-term Agent host share one language and runtime model.
- Electron supervision, Workbench protocol, queues, and streaming can converge without porting AI/GPU services.
- Cross-language surface shrinks to explicit capability-service contracts.
- Replay parity and exclusive ownership make the migration measurable and reversible.

### Negative

- There are two major cutovers: DeepAgents to Pi, then Python Agent host to TypeScript.
- A TypeScript SQLite durability layer and failure-injection suite must match existing Python semantics.
- Python/TypeScript schema and reducer parity add temporary maintenance cost.
- Operations must enforce writer leases and ordered rollback rather than starting both hosts.

## Alternatives Considered

### Keep the Agent control plane in Python permanently

Valid and supported through Task 15, but rejected as the long-term target because the Pi loop, client protocol, and live session host would remain split across runtimes.

### Rewrite the whole platform in TypeScript now

Rejected. It couples the Pi replacement to unrelated training, inference, RAG, GPU, Workspace, and tool-service rewrites and removes proven rollback boundaries.

### Allow Python and TypeScript to dual-write during migration

Rejected. Ordering, idempotency, terminal status, approval, and outbox facts would no longer have a single authority.

## Guardrails

- Tasks 16–20 do not begin before Task 15 acceptance.
- The Python Agent host remains production authority until the explicit Task 20 handoff.
- No TypeScript shadow component may mutate the production Agent database.
- The exclusive-writer lease fails closed across process restart and stale-owner recovery.
- Every migrated reducer passes shared golden fixtures and differential replay.
- Python capability services validate identity, Workspace, policy, and payloads independently; TypeScript caller metadata never grants authority.
- Secrets remain in the narrowest owning process and never cross renderer/public protocols.
- Train/Hybrid migration is a separate decision.

## Relationship to Other ADRs

- Depends on ADR-0015 being accepted and its DeepAgents removal being complete.
- Does not change ADR-0015's Pi loop choice.
- Preserves ADR-0012's separation between platform capability authority and model tool choice, but ADR-0017 retires its active Goal/Phase/WorkUnit control for new Pi Build sessions.
- Preserves historical ADR-0013 facts as read-only migration data; it does not port typed WorkUnit authority to the TypeScript Pi host.
- Depends on the SDK boundary and resource restrictions in ADR-0017.
- Preserves ADR-0019's public/private transport split. Task 20 transfers the
  public listener together with the exclusive Agent-store writer; it does not
  move or merge the private Pi Worker protocol.
- This ADR becomes Accepted only after Task 20 acceptance evidence is recorded.

## References

- `docs/plans/2026-08-01-pi-agent-runtime-rewrite.md`
- `docs/plans/2026-08-01-pi-agent-runtime-rewrite-design.md`
- `docs/adr/0015-replace-deepagents-with-pi-runtime.md`
- `docs/adr/0017-adopt-pi-coding-agent-sdk-as-build-session-host.md`
- `docs/adr/0019-separate-public-agent-client-and-private-pi-worker-transports.md`
