# Pi Runtime Feasibility Spike

**Scope:** Task 0 only — no production runtime, default-provider, session, or ADR changes.

## Decision

**GO for the four Task 0 integration facts with the isolated Electron 39.1.0 Spike dependency.** The three Pi-loop proofs and the real Windows utility-process proof pass with no skipped tests.

**NO-GO for the repository's existing Electron 28.3.3 as a Pi runtime.** Its embedded Node is 18.18.2, which does not satisfy Pi's `>=22.19.0` engine. The root Electron dependency was not changed; the supported result is explicitly scoped to the isolated Spike dependency.

The main thread independently reviewed the recovery and Electron proofs and reran all four gates with zero skips. Task 0 is therefore accepted and Task 1 may begin. This acceptance does not authorize a production cutover, an ADR status change, or use of Electron 28 for Pi.

ADR-0015 remains **Proposed** and ADR-0011 remains **Accepted**.

## Pinned upstream and runtime evidence

| Item | Evidence |
|---|---|
| Pi source commit | `583f153d502aa8e958eefdb9af0fbd3344e68f95` |
| Pi package | `@earendil-works/pi-agent-core` `0.83.0` |
| Pi AI package | `@earendil-works/pi-ai` `0.83.0` |
| Pi Node engine | `>=22.19.0` |
| Host Node used for Pi tests | `v24.15.0` |
| npm used for the Spike | `11.12.1` |
| Existing root Electron | `28.3.3`, embedded Node `18.18.2`, engine check **failed** |
| Isolated Spike Electron | `39.1.0`, embedded Node `22.21.1`, engine check **passed** |
| Isolated dependency location | `experiments/pi-runtime-spike/package.json`; root `package.json` unchanged |
| Low-level loop | `Agent.prompt()` and `Agent.continue()` delegate to Pi's low-level loop |
| Continuation restriction | Pi rejects continuation from an empty context or a last `assistant` message; recovery appends a matching `toolResult` first |
| Tool execution | Pi defaults to `parallel`; the worker sets `toolExecution: "sequential"` explicitly |
| Durable harness boundary | Pi documents provider streams as non-resumable and requires host-owned dependency recreation and durable-boundary recovery |

The source reference is the read-only `pi` tree supplied under `C:\Users\JHJ\Desktop\finetune-platform\pi`.

### Upstream line evidence

- `packages/agent/src/agent.ts:210-230` constructs `Agent` and defaults `toolExecution` to `"parallel"`; the Spike overrides it.
- `packages/agent/src/agent.ts:398-423` delegates prompt and continuation runs to the low-level loop.
- `packages/agent/src/agent-loop.ts:64-76` rejects continuation from an empty context or an assistant message.
- `packages/agent/src/agent-loop.ts:418-486` selects and executes the sequential tool batch one call at a time.
- `packages/agent/src/types.ts:18-42` defines the `StreamFn` and tool-execution contracts; `:494-513` defines the stream event protocol.
- `packages/agent/docs/durable-harness.md:134-142` says provider streams are not resumable; `:158-180` requires stable queue/tool IDs at durable boundaries.

## Proof 1 — Python-shaped broker model stream

`experiments/pi-runtime-spike/src/worker.ts` instantiates the actual Pi `Agent` and supplies a custom `streamFn`. The worker sends JSON `model.request` frames containing normalized context and only an `apiKeyPresent` boolean. `fake-python-broker.ts` replies with Pi `AssistantMessageEventStream`-shaped frames: text start/delta/end, a tool-call start/delta/end, and final messages. The tool is a real Pi `AgentTool` adapter; its execution returns only after a `tool.result` frame.

The test asserts streamed text, a canonical tool invocation, two model requests, and a final tool-result turn. It also asserts that the worker environment and model frames contain no provider secret. The fake broker owns a test-only secret and the secret is absent from all worker frames.

## Proof 2 — exact approval recovery after Node termination

The first Node process uses the real Pi loop to produce `invocation-approval` and waits for the canonical result. The broker persists the first request's user message and the completed assistant message containing the original tool call. The Node process is terminated before approval.

A fresh Node process is attached to the same broker, receives the persisted `[user, assistant(toolCall)]` context, and reconstructs that context in the real Pi `Agent`. It does not ask the model to regenerate the tool call. After approval, the broker executes the canonical ID once; a duplicate approval emits a duplicate result frame but cannot execute again. The restarted worker injects exactly one `toolResult` with the original `toolCallId` and calls the supported `Agent.continue()` boundary. The next model request contains the original assistant tool call plus that unique tool result, and the turn ends with `turn.complete`.

The test therefore proves same-invocation result delivery to the restarted Pi, no model tool-call regeneration, no duplicate tool execution, and completion of the resumed turn. It does not claim crash-atomic SQLite or UnitOfWork behavior; those remain later design work.

## Proof 3 — sequential ordering and duplicate frames

The broker returns two tool calls in one assistant message. The worker sets `toolExecution: "sequential"`; the second invocation is not observed until the first result is delivered. The broker sends duplicate `tool.result` frames for both calls. The worker ignores duplicate result frames, while the broker idempotency ledger records each canonical invocation exactly once. The recorded invocation and execution sequences are `first_tool`, then `second_tool`.

## Proof 4 — Windows Electron utility process

`electron/test/pi-utility-process-spike.test.js` selects the isolated Electron 39.1.0 binary without changing the root dependency, creates a real `utilityProcess.fork()` child, and dynamically loads the pinned Pi packages in that child. The child reports `process.versions.node`, `process.versions.electron`, Pi's `engines.node`, and the computed engine result. It instantiates `Agent`, supplies a minimal real `AssistantMessageEventStream`, runs a no-tool `agent.prompt()`, and reports a completed `agent_end` turn.

The parent passes a process-scoped token to the utility child, verifies receipt without printing the value, kills the child, and repeats the full launch. Both runs report utility exit. The same Electron entry creates a real hidden `BrowserWindow` with `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`, and a real preload. A renderer `executeJavaScript` probe reports no `process` or `require`, no token property on the exposed bridge, and `rendererCanReadToken: false`. The public result contains only booleans and versions; the test rejects the token in stdout and stderr.

The existing root Electron 28.3.3 was also forced through the same test and correctly failed the engine gate with embedded Node 18.18.2. That failure is recorded rather than masked by the isolated supported version.

## Commands and exact evidence

Run from the repository root on Windows:

```powershell
Set-Location experiments\pi-runtime-spike
cmd /c npm install --no-package-lock
cmd /c npm test
Set-Location ..\..
cmd /c node --test electron/test/pi-utility-process-spike.test.js
git diff --check
```

The exact fix-run evidence was:

```text
cmd /c npm test
Test Files  3 passed (3)
Tests       3 passed (3)
```

```text
pi-utility-spike-evidence={"piPackageVersion":"0.83.0","piNodeEngine":">=22.19.0","embeddedNodeVersion":"22.21.1","embeddedElectronVersion":"39.1.0","nodeEngineSatisfied":true,"realAgentNoToolTurn":true,"agentToolExecution":"sequential","utilityExited":true,"rendererProbeLoaded":true,"rendererCanReadToken":false,"rendererProcessType":"undefined","rendererRequireType":"undefined"}
pi-utility-spike-evidence={"piPackageVersion":"0.83.0","piNodeEngine":">=22.19.0","embeddedNodeVersion":"22.21.1","embeddedElectronVersion":"39.1.0","nodeEngineSatisfied":true,"realAgentNoToolTurn":true,"agentToolExecution":"sequential","utilityExited":true,"rendererProbeLoaded":true,"rendererCanReadToken":false,"rendererProcessType":"undefined","rendererRequireType":"undefined"}
✔ Windows Electron utility process runs pinned Pi Agent, checks Node engines, exits, restarts, and hardens renderer access
ℹ tests 1
ℹ pass 1
ℹ fail 0
ℹ skipped 0
```

For the existing root Electron, the same command was intentionally forced with `FINETUNE_ELECTRON_BINARY` and produced this negative evidence before failing the support assertion:

```text
embeddedNodeVersion":"18.18.2","embeddedElectronVersion":"28.3.3","nodeEngineSatisfied":false
AssertionError: The input did not match /^22\./ (actual: 18.18.2)
```

`git diff --check` exited successfully with no whitespace errors. Git emitted only its Windows CRLF-normalization warnings for the edited LF files. Electron's `utilityProcess.fork()`/`process.parentPort` boundary is the installed API exercised by the test; see the [official utility-process documentation](https://www.electronjs.org/docs/latest/api/utility-process).

## Limitations and follow-up

- The broker is a TypeScript test double emitting Python-shaped frames; it is not a Python process or a production WebSocket. Task 1 must prove the versioned Python protocol and token verifier.
- Durable recovery still needs crash-atomic persistence, lease/ledger semantics, and a production serializer. The Spike proves the Pi boundary and exact invocation identity only.
- The supported Electron result is isolated to Electron 39.1.0 until the product makes an explicit runtime-version decision. Do not treat the existing root Electron 28.3.3 as Pi-supported.
- No Pi source was copied into production code, no root Electron version was changed, no default runtime was changed, no session was cleaned, and no runtime behavior was changed.
