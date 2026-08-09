# ADR-0018: Use durable Pi recovery and session-scoped prompt leases

- Status: Proposed
- Date: 2026-08-09

## Context

Pi Build turns already persist commands, model requests, tool invocations, approvals, queue entries, journal events, snapshots, and public outbox facts in SQLite. However, API startup still treats most executor-bound sessions as lost and moves them to `needs_manual_review`, even when a valid Pi snapshot and non-terminal start command exist. Prompt admission is separately protected by an in-process lock, so two API processes can both accept work for one Agent Session.

The personal desktop product must remain SQLite-first and low-operations. Python remains the only Agent-store writer and the authority for provider/model/secrets, policy, Workspace authorization, and Tool Gateway execution.

## Decision

Adopt two independent durable mechanisms:

1. A Pi recovery coordinator classifies active Pi turns from committed journal, snapshot, invocation, approval, queue, and binding facts. It claims a deterministic recovery operation, waits for an authenticated compatible Worker, sends `runtime.restore`, and resumes only when the snapshot is complete and no mutating invocation has an unknown outcome. Missing, corrupt, incompatible, or unsafe facts fail closed to `needs_manual_review`.
2. A session-scoped prompt lease uses SQLite `BEGIN IMMEDIATE` compare-and-swap. One live lease may own a Session prompt. Lease acquisition happens before scheduling execution; renew/release/reclaim are durable and idempotent. Process-local locks remain only as an optimization, never as correctness authority.

Both mechanisms use bounded leases, UTC timestamps, stable owner/operation identifiers, and append durable evidence before Worker delivery. They do not introduce Redis, a second Agent loop, or dual Python/TypeScript writers.

## Alternatives rejected

- **Always mark running sessions for manual review:** safe but discards the already implemented Pi restore protocol and gives poor desktop restart behavior.
- **Rebuild state from in-memory tasks:** cannot survive process exit and is incorrect with multiple API processes.
- **Add Redis or a separate queue now:** unnecessary operational cost for a single-user desktop product.
- **Replay unknown mutating tools automatically:** can duplicate external side effects and is therefore prohibited.

## Consequences

- Restart recovery becomes evidence-based rather than status-based.
- Cross-process duplicate prompts are rejected or deduplicated by SQLite.
- Recovery and prompt ownership require explicit observability and expiry handling.
- DeepAgents remains the default/rollback runtime until the later Pi cutover acceptance gate.
