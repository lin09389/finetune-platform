# Pi Recovery and Prompt Admission Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make Pi Build turns safely recover after API/Worker restart and prevent concurrent prompts for one Session across API processes.

**Architecture:** SQLite remains the authoritative event, snapshot, and ownership store. A Pi-specific recovery coordinator consumes committed facts and sends a deterministic `runtime.restore`; a separate prompt lease repository uses `BEGIN IMMEDIATE` CAS before any background task is scheduled. The tracks intentionally do not share production files except at final main-thread integration.

**Tech Stack:** Python 3.11, FastAPI lifespan, SQLite/WAL, `agent.pi.runtime.v1`, pytest, Electron Pi Worker tests.

---

## Non-functional requirements

- Python is the sole provider/model/secret and Agent-store authority.
- Commit recovery/admission facts before Worker or background-task delivery.
- Explicit Pi never silently falls back to DeepAgents.
- Unknown mutating-tool outcomes never replay automatically.
- Unknown schema/version/correlation, missing snapshots, expired authorization, or incompatible Worker fail closed.
- No Redis/PostgreSQL, dependency changes, frontend rewrite, Train/Hybrid migration, or DeepAgents deletion.

### Task A: Durable Pi restart recovery coordinator

**Owned files:**

- Create: `server/agent_runtime/recovery.py`
- Modify: `server/agent_runtime/pi_provider.py`
- Modify: `server/agent_runtime/websocket.py`
- Modify: `server/apps/lifespan.py`
- Modify: `server/agent_session/services/recovery_service.py`
- Test: `server/tests/test_pi_restart_recovery.py`
- Test as needed: existing `server/tests/test_pi_*recovery*.py`, `test_pi_cancellation.py`, `test_pi_durable_approval.py`

**Do not modify:** `server/core/migrations/*`, `server/agent_session/repository.py`, `background_task_manager.py`, request DTOs, client files.

1. Write failing tests that create a Pi Build turn in one provider instance, commit a snapshot/journal, discard the API/provider, connect a compatible Worker to a new instance, and require exactly one `runtime.restore` before continued execution.
2. Add failure tests for no snapshot, digest/sequence mismatch, terminal turn, incompatible Worker, unresolved approval, unknown mutating invocation, duplicated recovery attempts, and recovery timeout.
3. Implement a pure classifier returning `recoverable`, `wait_for_worker`, `manual_review`, or `terminal`, with stable reason codes and no transport side effects.
4. Implement a coordinator that durably accepts a deterministic recovery operation before sending restore, deduplicates concurrent coordinators through existing runtime operation/idempotency constraints, and journals every transition.
5. Change startup reconciliation only for explicit Pi Build sessions: preserve them in `recovering` while the bounded coordinator runs. Keep DeepAgents and non-Pi recovery behavior unchanged.
6. On safe failure, persist `needs_manual_review`, a sanitized reason code, and a user-visible next action. Never include transcript content, secrets, or absolute private paths.
7. Run focused Pi recovery/cancellation/approval/provider tests, Ruff, `py_compile`, and `git diff --check`; commit one or more atomic commits.

### Task B: Cross-process Session prompt admission lease

**Owned files:**

- Create: `server/core/migrations/019_agent_prompt_leases.sql`
- Modify: migration checksum/consistency tests only if required by the existing runner
- Modify: `server/agent_session/repository.py`
- Modify: `server/agent_session/services/background_task_manager.py`
- Modify: `server/agent_session/session_state_machine.py`
- Modify only if evidence requires an additive idempotency field: `server/agent_session/models.py`, `server/api/agent_sessions.py`
- Test: `server/tests/test_agent_prompt_admission.py`

**Do not modify:** Pi provider/WebSocket/lifespan/recovery files, Electron, client, DeepAgents tool execution.

1. Write failing two-repository/two-service tests against the same SQLite database proving concurrent prompt starts currently both pass the in-process guard.
2. Add migration `agent_prompt_leases` with `session_id` uniqueness, prompt/command id, owner instance, state, acquired/renewed/expires timestamps, payload digest, and bounded attempt. Index only reclaim/expiry queries.
3. Implement repository methods using one `BEGIN IMMEDIATE` transaction: acquire, renew, release, inspect, and reclaim-expired. Same command/payload is idempotent; same key with a different payload fails closed; a live competing owner receives a stable busy result.
4. Acquire before writing `active_prompt_id` or scheduling a task. If scheduling fails, release/terminalize durably. Renew during long execution and release on completed/failed/interrupted/cancelled/manual-review paths.
5. Keep the current in-process dictionaries/locks only for local task handles. `_is_active_prompt` must verify durable ownership, not metadata alone.
6. Test process crash simulation, expired lease takeover, late old-owner completion, simultaneous `BEGIN IMMEDIATE` contention, cancellation, restart, and ordinary DeepAgents/Pi prompt flows.
7. Run prompt/session/state-machine/recovery tests, Ruff, `py_compile`, and `git diff --check`; commit atomically.

### Main-thread integration and acceptance

1. Review both commit chains for file-boundary violations and unsafe state transitions.
2. Merge Task A then Task B. Resolve only deliberate integration at the Session recovery/admission boundary.
3. Add or extend a cross-track test: a restarted Pi Session first reclaims/validates prompt ownership, then emits one restore; an old owner cannot emit a terminal update afterward.
4. Run Pi runtime, Agent Session, permission, cancellation, approval, migration, application profile, Electron desktop, typecheck, and production-build checks.
5. Record limitations truthfully. Do not accept Pi default cutover or remove DeepAgents in this wave.

## Completion record

- Task B prompt admission lease: `76e15ec`.
- Task A Pi restart recovery: `9c65c28`.
- Main-thread integration found and closed the cross-track admission race: a recovering active Session rejects a different prompt even after its prior process lease expires, while an exact stable-command retry remains idempotent and is never replayed.
- Direct Wave B integration suite: 104 passed; broader Pi and integration suite: 270 passed, 1 historical resource-manifest case skipped.
- Electron desktop suite: 113 passed, 1 historical spike skipped. Client typecheck, production build, and bundle budget passed.
- Pi remains explicit and Build-only; this wave does not change the default runtime, remove DeepAgents, migrate Train/Hybrid, or rewrite the client protocol.
