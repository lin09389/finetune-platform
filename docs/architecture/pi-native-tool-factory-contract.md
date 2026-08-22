# Pi Native Tool Factory Contract — SDK 0.83.0 (Phase D / D1)

Executable evidence: `electron/test/pi-native-tool-factory-contract.test.js`
(11 tests against the installed `@earendil-works/pi-coding-agent@0.83.0`; no
node_modules edits, no SDK mocks; custom `operations` objects exercise the
SDK's own public injection seam).

## Fact table

| Tool | Native factory | Operations completeness | Safe to wire to the Gateway | Blocking reason |
|------|----------------|-------------------------|-----------------------------|-----------------|
| read | `createReadToolDefinition` | complete — `access` / `readFile` (+ optional `detectImageMimeType`, omitted by the adapter) | yes | — |
| ls | `createLsToolDefinition` | complete — `exists` / `stat` / `readdir` | yes | — |
| find | `createFindToolDefinition` | complete — `exists` / `glob`; when `glob` is provided the `ensureTool("fd", true)` + `spawn(fdPath)` default branch is unreachable | yes | — |
| write | `createWriteToolDefinition` | complete — `writeFile` / `mkdir` (nested parents go through `mkdir`) | yes | — |
| edit | `createEditToolDefinition` | complete — `access` / `readFile` / `writeFile`; native execute owns multi-edit application, `diff`, `patch`, `firstChangedLine` | yes | — |
| bash | `createBashToolDefinition` | complete — `exec(command, cwd, {onData, signal, timeout, env})`; with custom `exec` no local shell is spawned; `createLocalBashOperations` exists but stays unwired | yes (must pass `exposeSessionEnvironment: false`) | — |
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
