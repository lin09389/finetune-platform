# ADR-0021: Agent Coding Workbench and Workspace Git policy

Status: Accepted for local development preview
Date: 2026-08-19

## Context

Task 17 made the Coding Agent SDK the only Pi Build host and removed the
legacy Agent SSE/frontend transport closure. The remaining Pi page exposes a
safe runtime but does not provide a conversation-driven coding workflow or a
live repository review surface.

The new product surface needs durable visible assistant text, task history,
explicit plans, real Git state, policy-gated mutations, and recovery without
creating a second agent loop or weakening the public/private boundary.

## Decision

### Runtime and public data

- Retain `agent.client.v2` as the single public real-time transport.
- Retain `agent.pi.workbench.projection.v2` and its fixed timeline envelope.
- Add independently versioned, exact-field public event payloads.
- Persist sanitized history in the existing journal/public outbox and expose
  it through an authorized read-only paging endpoint.
- Visible assistant text originates in Coding Agent SDK events, crosses the
  private runtime protocol as bounded facts, and is revalidated/sanitized by
  Python before becoming public.
- Final messages are identified by a durable `final_message_id`; the client
  does not guess from ordering or status text.

### Git authority and policy

- A Workspace-scoped Python `WorkspaceGitService` is the sole Git authority
  for the UI, typed Agent tools, approvals, and audit records.
- Clients submit Workspace IDs and repository-relative POSIX paths. Python
  resolves the registered canonical root and rejects absolute paths, `.git`
  internals, escaping links, and arbitrary working directories.
- Read output, diffs, file counts, and subprocess duration are bounded.
- Safe read, stage/unstage, branch creation, and clean branch switching may be
  automatic. Commit defaults to approval. Dirty branch switching, branch
  deletion, discard, recovery restore, and a commit containing pre-existing
  staged work always require approval.
- No generic reset, hard reset, amend, rebase, merge, cherry-pick, remote Git,
  or PR operation is part of the first release.

### Command and recovery boundary

- The generic command runner is not treated as a filesystem sandbox.
- Direct Git write verbs are rejected in favor of typed operations. Approved
  generic commands receive before/after Git fingerprints; undeclared ref or
  index changes disable automatic commit and require manual review.
- Destructive typed operations create bounded, checksummed recovery points in
  managed app data. Recovery never uses `git stash`, never silently widens its
  path scope, and creates a reverse recovery point before restoring.

### UI composition

- `/agent/*` is an immersive, desktop-first three-panel application.
- The task rail is service-authoritative, the centre feed is public-event
  authoritative, and the Review Dock is real-working-tree authoritative.
- Local storage is limited to safe view preferences and drafts.
- The first Terminal surface renders bounded command events and is not an
  interactive PTY.

## Consequences

- The public protocol remains fail-closed and avoids a risky projection v3
  migration.
- Long history and Git review use authenticated REST reads but no additional
  real-time transport.
- Git actions are more constrained than a raw terminal, but share one policy
  and recovery implementation across UI and Agent tools.
- Task 16D is explicitly waived/deferred, so this decision is accepted only
  for local development preview until the missing real-environment evidence is
  completed or separately accepted.
