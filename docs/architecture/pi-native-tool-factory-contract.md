# Pi Native Tool Factory Contract — SDK 0.83.0 (Phase D / D1–D5)

Executable evidence: `electron/test/pi-native-tool-factory-contract.test.js`
(11 tests against the installed `@earendil-works/pi-coding-agent@0.83.0`; no
node_modules edits, no SDK mocks; custom `operations` objects exercise the
SDK's own public injection seam). Production migration evidence is in
`electron/test/pi-native-tool-migration.test.js` (19 tests across the four
delegable families, the blocked grep boundary, and Gateway identity).

## Phase D status

**PARTIAL — BLOCKED BY PINNED SDK OPERATIONS SEAM (grep only).** The read,
ls, find, write, edit, and bash factories have Gateway-backed definitions in
the Phase D adapter. The pinned grep factory is deliberately not wired: its
`GrepOperations` seam covers context reads but not matching, so it still
resolves/spawns local ripgrep. `workspace.grep` therefore remains the
projection-driven Python Gateway definition. Task 16D remains
**WAIVED / DEFERRED — NOT PASS**; this document does not authorize Phase E–I.

## Fact table

| Tool | Native factory | Operations completeness | Safe to wire to the Gateway | Blocking reason |
|------|----------------|-------------------------|-----------------------------|-----------------|
| read | `createReadToolDefinition` | complete — `access` / `readFile` (+ optional `detectImageMimeType`, omitted by the adapter) | yes | — |
| ls | `createLsToolDefinition` | complete — `exists` / `stat` / `readdir` | yes | — |
| find | `createFindToolDefinition` | complete — `exists` / `glob`; when `glob` is provided the `ensureTool("fd", true)` + `spawn(fdPath)` default branch is unreachable | yes | — |
| write | `createWriteToolDefinition` | complete — `writeFile` / `mkdir` (nested parents go through `mkdir`) | yes | — |
| edit | `createEditToolDefinition` | complete — `access` / `readFile` / `writeFile`; native execute owns multi-edit application, `diff`, `patch`, `firstChangedLine`; adapter commits the complete content through Gateway `workspace.write_file` | yes | — |
| bash | `createBashToolDefinition` | complete — `exec(command, cwd, {onData, signal, timeout, env})`; adapter clamps timeout to 1–3600 seconds, ignores `env`, pre-bounds output, and maps Gateway exit/cancel/approval results; with custom `exec` no local shell is spawned | yes (must pass `exposeSessionEnvironment: false`) | — |
| grep | `createGrepToolDefinition` | **incomplete** — the seam covers only `isDirectory` / `readFile` (context-line reads). Matching itself ALWAYS runs `ensureTool("rg", true)` + `spawn(rgPath, …)` locally, before and independent of custom operations | **no** | **BLOCKED BY PINNED SDK OPERATIONS SEAM** |

## grep blocking evidence (runtime, not regex-only)

With custom `GrepOperations` returning a different virtual content model,
grepping for a needle that exists only on the real disk still matches it, and
a needle that exists only in the operations model never matches: matching ran
locally via rg against the real filesystem. `ensureTool("rg", true)` also
resolves/downloads rg before any operations call (`PI_OFFLINE=1` in tests
keeps the probe hermetic; the unavailable-branch error names ripgrep).
Consequence per the Phase D stop rule: the grep factory is not wired to
production, the existing Python Gateway-backed `workspace.grep` stays, and a
guard test must prevent accidental wiring.

`electron/test/pi-native-tool-migration.test.js` additionally proves that a
projection containing `workspace.grep` produces no native adapter definition;
the canonical definition remains projection-driven. The architecture checker
(`PI007`) scans both the production adapter and the excluded `sdk-probe.ts`,
and its standard mode fails on a synthetic future
`createGrepToolDefinition` reference (no broad allowlist or regex-only
approval).

## Cross-cutting facts the adapter (D2) must respect

1. **Windows virtual paths**: `resolveToCwd('/virtual-ws', 'f.txt')` yields
   `C:\virtual-ws\f.txt` (drive + backslashes); bash passes `cwd` through as
   the literal virtual string. The adapter must convert every absolute
   virtual form back to the strict `/workspace/…` Gateway path and fail
   closed on any other shape (UNC, drive roots, traversal, dot segments).
2. **Budgets**: the private transport inline budget (65,536 B) is larger than
   every native truncation cap (50 KB / 2,000 lines / grep 100 matches), so
   native truncation stays observable inside a single bounded result — except
   Gateway `result_ref` fallbacks (output JSON > 64 KB), which adapters must
   fail closed on rather than fabricating content.
3. **bash env hygiene**: `resolveSpawnContext` copies the whole shell
   environment into `options.env`; with `exposeSessionEnvironment: false`
   the PI_* session keys are absent. The adapter ignores `env` entirely —
   the Gateway command boundary owns environment policy.
4. **bash output accumulator**: on native truncation the SDK persists full
   output to a LOCAL temp file and embeds the absolute `fullOutputPath` in
   the result text. The bash adapter must pre-bound what it feeds `onData`
   so the accumulator never truncates (no host-path leak into model-visible
   content or public frames).
5. **bash exit codes**: the native tool reports non-zero exits as a thrown
   error (`Command exited with code N` with accumulated output); the Gateway
   returns exit codes as structured output. The adapter maps Gateway results
   onto the native behavior.
6. **Abort semantics**: read/ls reject immediately on abort; edit throws
   inside its mutation queue; bash forwards the `AbortSignal` to `exec`;
   find/grep attach listeners around their (unwired) default backends.

## Phase D closure evidence

- `679f282` fixed the exact-restore failure. The original defect was not an
  `initialize()` deadlock: native `write` called the Python Gateway with a
  synthetic `native-op-1`, while the restored SDK assistant tool call carried
  the real model id `call-write-1`. The protocol correctly rejected the
  mismatch before `host.restore()` entered the second worker. A narrow
  `AsyncLocalStorage` wrapper now carries the SDK `ToolDefinition.execute`
  `toolCallId` through the id-free operations seam; platform-internal
  `workspace.read_result` retains its separate identity. The product restore
  test also filters worker B's frames by its restore operation, so stale
  worker-A `turn.started` frames cannot mask a protocol failure.
- Edit was enabled by `00b3faa` after a real red test. Its SDK-computed whole
  file, native diff/patch/firstChangedLine, no-match, path, approval, abort,
  and model-call identity paths are covered by the Gateway-backed tests.
- Bash was enabled by `245c2a2` after a real red test. Its command, bounded
  timeout, hidden session environment, pre-bounded output, approval, nonzero
  exit, abort, and model-call identity paths are covered; no Node shell or
  child process is used by the adapter.
- Grep boundary tests and the checker regression were added by `77cd4bc`.

The untracked handover file `phase-d-handover-2026-08-23.md` was a diagnostic
snapshot, not a tracked source of truth. Its §5 suspicion that `initialize()`
was hanging is superseded by the `679f282` identity finding above; the current
code and tests are authoritative. The main worktree's user-owned untracked
handover was not edited from this worktree.
