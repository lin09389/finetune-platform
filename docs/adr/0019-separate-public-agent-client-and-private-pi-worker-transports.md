# ADR-0019: Separate the public Agent client and private Pi Worker transports

## Status

Accepted

> Narrowed by [ADR-0020](0020-use-native-pi-model-providers-with-python-granted-credentials.md)
> (2026-08-16): the private transport still carries model frames, but the
> model.sample/delta/completion path is dormant — native model calls execute
> in the worker and only the session-scoped `model.grant` credential frame
> crosses the boundary.

**Date:** 2026-08-10

## Context

The product needs one bidirectional `agent.client.v2` connection for the
Workbench: task commands, approvals, steering, follow-up, cancellation,
ordered events, acknowledgements, backpressure, reconnect, and authoritative
resync.

The repository already has `server/agent_runtime/websocket.py`, but that route
is a loopback-only `agent.pi.runtime.v1` transport between Python and the
supervised TypeScript Pi Worker. It authenticates a process binding with a
Runtime Token and carries model/tool/runtime frames. A browser client has a
different trust boundary, identity, payload surface, lifecycle, and eventual
owner. Reusing the private route would expose internal credentials and couple
renderer behavior to Worker protocol semantics.

Python is the sole Agent-store writer through Task 19. Task 20 may transfer the
Agent journal and live client listener to TypeScript, but Python remains the
authority for user authentication, Workspace policy, providers, tools,
approvals, secrets, artifacts, and ML capabilities.

## Decision

Use two independent versioned WebSocket boundaries:

- `agent.pi.runtime.v1` remains a private loopback Python-to-Pi-Worker channel.
  It accepts only a process-scoped Runtime Token and is never reachable or
  imported by renderer transport code.
- `agent.client.v2` is the public Workbench protocol. It initially terminates
  in a separate Python client gateway and later moves, unchanged, to the
  TypeScript Agent host together with exclusive Agent-store ownership.

The browser obtains a short-lived, single-use, scope-bound ticket through an
authenticated REST request. It presents that opaque ticket in the WebSocket
subprotocol header, never in a URL. Tickets are stored only as digests and are
bound to user plus either an existing Session or a Build-session creation
intent for one Workspace.

`agent.client.v2` uses the existing durable runtime projection and retained
public outbox sequence as its snapshot and append-log facts. It adds a durable
command receipt ledger for cross-command idempotency. A command is acknowledged
only after the authoritative domain mutation and receipt are committed. Client
event acknowledgements are flow-control cursors, not domain authority.

Tasks 14–15 keep the old Agent SSE code only as dormant rollback code. Task 16
must pass parity, security, recovery, backpressure, and clean-desktop acceptance
before Task 17 clears legacy Agent state and removes Agent SSE. There is no
silent WebSocket-to-SSE or Pi-to-DeepAgents fallback.

Task 20 transfers the public listener and Agent writer as one ownership unit:
stop Python traffic, back up and replay-verify, acquire the TypeScript writer
lease, then start the TypeScript listener. Python and TypeScript never listen
for the public protocol or write the Agent store concurrently.

At that handoff the external ticket shape does not change. Authenticated Python
REST signs a short-lived one-time capability ticket with a process-scoped
private key; TypeScript validates it with the public key and atomically consumes
its identifier in the TypeScript-owned replay ledger. The private signing key
never leaves Python, and Python no longer writes the ticket table after the
handoff.

## Consequences

### Positive

- Renderer clients cannot obtain or reuse Pi Worker Runtime Tokens.
- Public protocol evolution does not destabilize model/tool Worker transport.
- The same strict client fixtures survive the later Python-to-TypeScript host
  transfer.
- Durable command receipts make retry after acknowledgement loss idempotent.
- Snapshot plus ordered batches provide deterministic gap recovery and bounded
  backpressure.

### Negative

- Tasks 14–19 temporarily maintain two WebSocket implementations with distinct
  purposes.
- Ticket issuance, replay prevention, command receipts, and failure injection
  add SQLite schema and tests.
- Task 20 must coordinate listener ownership as well as writer ownership.

### Neutral

- Authenticated REST remains responsible for issuing connection tickets and
  may continue to list Sessions.
- Training and evaluation SSE are unaffected; only the Agent product transport
  is replaced.
- Train/Hybrid Agent migration remains deferred.

## Failure modes and mitigations

- **Ticket theft or replay:** short expiry, single-use digest, exact identity
  and scope binding, rate limiting, and redacted handshake logs.
- **Command applied but acknowledgement lost:** stable command id plus durable
  receipt and idempotent domain operation return the prior public receipt.
- **Event gap or projection mismatch:** stop incremental application and send an
  authoritative snapshot before resuming.
- **Slow renderer:** bounded unacknowledged window, explicit backpressure frame,
  stable close code, and reconnect/resync.
- **Stale socket writes:** connection generation and Session scope reject old
  commands after reconnect or Session rebinding.
- **Dual listener or dual writer during Task 20:** exclusive lease, ordered stop
  and start, endpoint health guard, and rollback that stops TypeScript before
  restoring Python.

## Alternatives considered

### Reuse `server/agent_runtime/websocket.py`

Rejected. It mixes browser and Worker trust domains, risks Runtime Token
exposure, and couples two unrelated protocols and lifecycle owners.

### Add bidirectional commands to the existing Agent SSE route

Rejected. SSE cannot provide the chosen single bidirectional connection,
command acknowledgement, or bounded two-way backpressure without a second
transport.

### Wait and implement the client protocol only after the TypeScript store move

Rejected. It combines the Workbench rewrite, public protocol, database writer
transfer, and host cutover into one destructive change with no accepted Python
reference implementation.

## References

- `docs/plans/2026-08-08-pi-coding-agent-sdk-adoption-design.md`
- `docs/plans/2026-08-08-pi-coding-agent-sdk-cutover.md`
- `docs/adr/0015-replace-deepagents-with-pi-runtime.md`
- `docs/adr/0016-migrate-agent-control-plane-to-typescript.md`
- `server/agent_runtime/websocket.py`
- `server/api/agent_sessions.py`
- `client/src/agent/transport/agentTransport.ts`
