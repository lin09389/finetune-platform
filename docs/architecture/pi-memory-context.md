# Pi memory context — Phase F

Phase F makes existing memory available to Pi Build without transferring
permission, storage ownership, or instruction authority to Node. The source
of truth is `server/agent_runtime/memory_context.py`, the runtime UnitOfWork,
and `electron/pi-runtime/platform-memory-context.ts`.

## Ownership and scope

Python reads the current session's persisted `metadata.user_id` and
`metadata.workspace.id`. It does not accept a memory owner from the prompt,
Node, or renderer. Missing scope produces an empty `unscoped` snapshot.
User names must already be canonical lowercase file namespaces; there is
no lossy sanitization, case folding, default user, agent, or organization
fallback. The normal memory-service initializer is not called because it
can create default memory files.

Only five existing files under that user's `memories` directory are read:

| File | Required scope |
| --- | --- |
| `preferences.md`, `user.md` | Same user; absent Workspace tag means user-wide |
| `facts.md`, `project.md`, `projects.md` | Same user and exact `metadata.workspace_id` in sidecar |

An explicit different Workspace excludes every file, including preferences.
Malformed sidecars are excluded, not repaired. The integration never writes
source files or creates a missing namespace. It reuses the existing lexical
memory scorer, not a second retrieval engine or vector database.

## Bounded selection

- At most five 65,536-byte source reads and five 8,192-byte sidecar reads.
- No arbitrary directory traversal or caller-supplied filename.
- Reject observed symlinks/reparse points in every path component. Opened
  file device/inode and type must match the checked regular file. This is
  defense in depth, not an OS sandbox against a malicious concurrent host
  filesystem administrator.
- Exclude whole sources matching common credential assignments (including
  quoted keys), Bearer tokens, private keys, or selected absolute host-path
  patterns before excerpting. This is not a universal secret classifier.
- At most four snippets, 1,024 UTF-8 bytes each; total at most
  `min(4096, max(0, (contextWindow - maxTokens) // 8))` bytes. Bytes are a
  conservative allocation, not an optimistic bytes/4 token estimate.
- Selection is sorted by score and filename. Source filenames, paths, and
  sidecars are not transmitted. Only bounded text is admitted.

The cap reserves only this auxiliary payload; it does not claim the complete
conversation always fits the model context. Existing request hygiene and
native context management continue to apply.

## Admission and recovery

1. `PiRuntimeProvider.start_turn` selects memory before command admission.
2. The UnitOfWork rechecks owner/Workspace inside the transaction and writes
   the immutable per-turn image to `agent_runtime_memory_snapshots`, alongside
   the operation and journal event. Failure rolls the whole transaction back.
3. The durable command contains only schema/digest/count/byte count/status.
   The full image is carried only in authenticated private worker facts.
4. Recovery reads the exact image by session and turn, validates its digest,
   durable marker, and current owner/Workspace, then enriches the outgoing
   private restore frame. It never searches the source again.
5. Duplicate admission revalidates stored JSON, digest, and exact content.
   Missing/corrupt admitted images fail closed. Pre-F commands without a
   memory marker keep their original no-memory behavior.

Source edits/deletion affect the next newly admitted turn, not retries or
approval/restart continuation. Snapshots are Python-owned SQLite data and
cascade with session deletion; Phase F adds no background retention job.

## SDK boundary and trust

The Node host validates the exact memory shape, byte counts, digest, and
session/turn/Workspace correlation. At the native model-request boundary it
adds a synthetic **user** message labeled as untrusted reference data, before
the existing conversation. It does not modify system policy, resource
manifests, tools, or the SDK's persisted messages. Tool-call/result adjacency
is preserved. Native retries reuse the same admitted image.

Native compaction requests do not receive raw memory. On settle the host
drops the raw memory field from the retained maintenance turn. A later
restore receives the exact admitted image again from Python.

Low-trust labeling is not a proof of model immunity to prompt injection.
The model can quote or act on retrieved information, just as it can with
other user data. Gateway authorization/approval remains the action boundary.
The hygiene tests prove that the integration itself does not copy raw memory
into public events, journals, or SDK history; they do not promise that a
model's generated answer can never mention it.

## Deliberately unchanged

No automatic memory writing/consolidation, semantic/vector retrieval, new
memory UI, Node filesystem memory store, dependency upgrade, Docker/headless
host, or persistence-owner migration. `agent.client.v2` and the private v1
frame schema/golden fixtures are unchanged; memory uses optional validated
adapter facts. Phase D's native grep blocker and Task 16D's
`WAIVED / DEFERRED — NOT PASS` status remain unchanged.

Evidence: `docs/acceptance/pi-memory-phase-f-2026-08-27.md`.
