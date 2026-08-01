# Pi Runtime Feasibility Spike

**Scope:** Task 0 only — no production runtime, default-provider, Electron, session, or ADR changes.

## Decision

**Go for the four Task 0 feasibility facts in this Windows run.** The three Pi-loop proofs and the actual Electron utility-process proof pass. The exact Electron command from the linked worktree initially skipped because that worktree has no root `node_modules`; the same test then passed with the existing repository Electron 28 binary supplied through `FINETUNE_ELECTRON_BINARY`. A clean checkout with root dependencies installed must run the exact command before treating the desktop gate as independently reproducible.

This is not permission to start Task 1. ADR-0015 remains **Proposed** and ADR-0011 remains **Accepted**.

## Pinned upstream evidence

| Item | Evidence |
|---|---|
| Pi source commit | `583f153d502aa8e958eefdb9af0fbd3344e68f95` |
| Pi package | `@earendil-works/pi-agent-core` `0.83.0` |
| Pi AI package | `@earendil-works/pi-ai` `0.83.0` |
| Node engine | `>=22.19.0` |
| Runtime Node used by the Spike | `v24.15.0` |
| npm used for the Spike | `11.12.1` |
| Low-level loop | `Agent.prompt()` delegates to `runAgentLoop()` in `packages/agent/src/agent.ts` / `agent-loop.ts` |
| Continuation restriction | `agentLoopContinue()` rejects an empty context and rejects a last `assistant` message; it is not used for approval recovery |
| Default tool execution | `Agent` defaults to `parallel`; the worker sets `toolExecution: "sequential"` explicitly |
| Hooks | `beforeToolCall` runs after validation and can block; `afterToolCall` runs after execution; the Spike uses generated remote `AgentTool.execute()` adapters |
| Durable harness boundary | Pi documents provider streams as non-resumable and requires host-owned dependency recreation and durable-boundary recovery |
| Electron baseline | Repository dependency resolves to `28.3.3`; no Electron upgrade was made |

The source reference is the read-only `pi` tree supplied under `C:\Users\JHJ\Desktop\finetune-platform\pi`.

### Upstream line evidence

- `packages/agent/src/agent.ts:210-230` constructs `Agent` and defaults `toolExecution` to `"parallel"`; the Spike overrides it.
- `packages/agent/src/agent.ts:398-423` delegates prompt and continuation runs to the low-level loop.
- `packages/agent/src/agent-loop.ts:64-76` rejects `agentLoopContinue()` from an assistant message.
- `packages/agent/src/agent-loop.ts:418-486` selects and executes the sequential tool batch one call at a time.
- `packages/agent/src/types.ts:18-42` defines the `StreamFn` and tool-execution contracts; `:494-513` defines the stream event protocol.
- `packages/agent/docs/durable-harness.md:134-142` says provider streams are not resumable and unfinished provider/tool work is marked interrupted or retried only when explicitly safe; `:158-180` requires stable queue/tool IDs at durable boundaries.

## Proof 1 — Python-shaped broker model stream

`experiments/pi-runtime-spike/src/worker.ts` instantiates the actual Pi `Agent` and supplies a custom `streamFn`. The worker sends only JSON `model.request` frames containing normalized context and an `apiKeyPresent` boolean. `fake-python-broker.ts` replies with Pi `AssistantMessageEventStream`-shaped frames: text start/delta/end, a tool-call start/delta/end, and final messages. The tool is a real Pi `AgentTool` adapter; its execution returns only after a `tool.result` frame.

The test asserts streamed text, a canonical tool invocation, two model requests, and a final tool-result turn. It also asserts that the worker environment and model frame contain no provider secret. The fake broker owns a test-only secret and the secret is absent from all worker frames.

## Proof 2 — exact approval recovery after Node termination

The first Node process uses the Pi loop to produce `invocation-approval` and then waits for the canonical result. The broker records that invocation before approval and does not execute it. The Node process is terminated. A fresh Node process receives only `restore_invocation` for the persisted canonical invocation; it acknowledges `modelRegenerationRequested: false` and does not issue a model request. Approving the same ID twice produces one ledger execution and one execution ID.

This deliberately does not call `agentLoopContinue()` after an assistant message. Pi's upstream contract rejects that shape, and the durable-harness guidance says provider streams are not resumable. The post-restart action is therefore the platform-owned canonical invocation/result boundary, which is the required design adjustment for a real implementation.

## Proof 3 — sequential ordering and duplicate frames

The broker returns two tool calls in one assistant message. The worker sets `toolExecution: "sequential"`; the second invocation is not observed until the first result is delivered. The broker sends duplicate `tool.result` frames for both calls. The worker ignores duplicate result frames, while the broker idempotency ledger records each canonical invocation exactly once. The recorded invocation and execution sequences are `first_tool`, then `second_tool`.

## Proof 4 — Windows Electron utility process

`electron/test/pi-utility-process-spike.test.js` launches the installed Electron binary, creates a real `utilityProcess.fork()` child, dynamically imports the pinned `@earendil-works/pi-agent-core` `0.83.0` package in that child, passes a process-scoped token through the child environment, exchanges a parent-port message, kills the utility process, and repeats the full launch. The public message contains only `tokenReceived`, `piLoaded`, and `piPackageVersion`; the token is not written to stdout/stderr or the renderer-like public object. The test skips on non-Windows or when the pinned local package/Electron binary is unavailable; a skipped run is not acceptance of this gate.

## Commands and evidence

Run from the repository root on Windows:

```powershell
Set-Location experiments\pi-runtime-spike
cmd /c npm install --no-package-lock
cmd /c npm test
Set-Location ..\..
cmd /c node --test electron/test/pi-utility-process-spike.test.js
git diff --check
```

The committed package pins Pi `0.83.0`; `npm install --no-package-lock` is a local verification setup command and its ignored `node_modules` is not committed. The exact observed evidence was:

```text
Node=v24.15.0
npm=11.12.1
Pi agent package=0.83.0
Pi AI package=0.83.0
Pi commit=583f153d502aa8e958eefdb9af0fbd3344e68f95
Electron package=28.3.3
```

```text
cmd /c npm test
Test Files  3 passed (3)
Tests       3 passed (3)
```

The exact Electron command from this linked worktree reported `1 skipped` because `electron\dist\electron.exe` is not installed under the worktree root. With the existing unmodified Electron 28.3.3 binary from the main project supplied as `FINETUNE_ELECTRON_BINARY`, the same test reported:

```text
1 passed
0 failed
0 skipped
```

`git diff --check` produced no output and exited successfully. Electron's `utilityProcess.fork()`/`process.parentPort` boundary is the installed API exercised by the test; see the [official utility-process documentation](https://www.electronjs.org/docs/latest/api/utility-process).

## Limitations and follow-up

- The broker is a TypeScript test double emitting Python-shaped frames; it is not a Python process or a production WebSocket. Task 1 must prove the versioned Python protocol and token verifier.
- The approval proof validates the crucial exact-invocation boundary and no model regeneration, but it does not claim durable SQLite or crash-atomic UnitOfWork behavior; those belong to Tasks 1–2.
- The Electron proof requires a Windows run with Electron and the pinned Pi package installed. If the utility process cannot load the pinned package or restart cleanly, stop and redesign before Task 1.
- No Pi source was copied into production code, no Electron version was changed, and no runtime behavior was changed.
