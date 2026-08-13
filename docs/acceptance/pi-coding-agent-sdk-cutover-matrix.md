# Pi Coding Agent SDK cutover inventory and acceptance matrix

Status: Task 16A architecture inventory only (2026-08-13). This document is
not Task 16 product acceptance, does not change CI, and does not authorize the
Task 17 state clear or Task 18 removal.

## Gate order

The required order is:

1. finish and integrate the strict public Workbench projection repair;
2. complete Task 15D with reliable Pi Build identity and the persisted
   session-bound permission `part_id`;
3. run all Task 16 parity, recovery, security, failure-injection, desktop, and
   backup/restore acceptance on the integrated product;
4. only after every blocking Task 16 row passes, enter Task 17 to back up and
   clear legacy Agent state and remove Agent SSE;
5. Task 18 removal remains a later, independently reviewed change.

Focused checks in this worktree prove only the checker contract. They are not a
clean-desktop run, a release test, or production acceptance.

## Current production architecture inventory

This inventory is derived from the source at baseline
`4fbd7970c10571e9bccce584ffb6c2ecde528cba`, not from the plan's completion
records.

| Boundary | Current source facts | Classification / cutover implication |
|---|---|---|
| Pi Build selection | `server/agent_session/runtime_contract.py` resolves persisted `runtime_provider`, permits Pi only for Build, removes legacy orchestration controls and subagents; `server/agent_runtime/pi_provider.py` validates the same persisted facts. | Python remains session/provider authority. Pi is explicit and fail-closed; the default host selector is still `core` unless `PI_SESSION_HOST=coding-agent`. |
| Create / execute / restore | `server/agent_runtime/pi_provider.py` journals before private delivery; `electron/pi-runtime/worker.ts` selects one `CodingAgentHost` per session; `coding-agent-host.ts` composes the published `AgentSession`; `platform-session-store.ts` uses in-memory SDK state and normalized platform persistence facts. | The SDK host exists behind the private Worker boundary. Platform SQLite journal/snapshot facts remain authoritative; Pi JSONL is not the product store. |
| Public client | `server/api/agent_client.py` issues authenticated, short-lived one-time tickets and accepts `agent.client.v2`; `server/agent_runtime/client_gateway.py` owns public connection/command delivery; `server/apps/routers.py` mounts `api.agent_client`. | Public REST ticket + WebSocket is separate from the Worker protocol. Tickets are sent in the subprotocol, not a URL. |
| Private Worker | `server/agent_runtime/websocket.py` registers loopback bootstrap and `agent.pi.runtime.v1` WebSocket routes through `_register_internal_runtime_transport` in `server/apps/routers.py`. | Private process-scoped Runtime Token boundary. It must never be imported by public client or renderer code. |
| Legacy Agent SSE | `server/api/agent_sessions.py` still mounts global and per-session `text/event-stream` endpoints; `client/src/agent/transport/agentTransport.ts` still constructs `EventSource`. | Active legacy product path and dormant rollback substrate before Task 15D/Task 17. Its mere presence is allowed; it must not be composed with Pi Build or used as WebSocket fallback. |
| Workbench route | `client/src/agent/workbench/AgentWorkbenchRoute.tsx` still renders the legacy `AgentWorkbenchPage`. Pi reducer/controller/hook and `piClientTransport.ts` exist but are not selected by this production route. | Task 15D is not complete at this baseline. There is not yet a production Pi Build route on which to claim one-WebSocket acceptance. |
| Electron IPC | `electron/main.js` supervises the Pi utility process using a validated minimal environment; `electron/preload.js` exposes only narrow desktop runtime APIs and does not expose Pi bootstrap credentials. | Renderer must continue to receive no Runtime Token, ticket digest, provider secret, JWT, or absolute private path. |
| DeepAgents / LangGraph | `server/agent_session/service.py`, legacy runtime files, startup checkpoint cleanup, and rollback APIs still exist. Task 13 guards explicit Pi sessions from those execution paths. | Legacy runtime is retained for rollback and historical compatibility. Production Pi entrypoints must not import or instantiate it; deletion is Task 18, not Task 16A. |
| Goal / Phase / WorkUnit / subagent | The components remain in `server/agent_session`, while the Pi runtime contract projects no legacy orchestration or subagents and rejects Pi subagent sessions. | Historical and non-Pi behavior is allowed. New Pi Build activation is blocking. |
| SDK dependency | Root `package.json` and `package-lock.json` pin `pi-coding-agent`, `pi-agent-core`, and `pi-ai` to exact `0.83.0`. | Any range, missing direct pin, lock mismatch, or version drift is blocking. |

## Static checker contract

Run from any directory with the script path, or pass `--root`. Default mode
returns 0 only when no findings exist. `--report-only` prints the identical
inventory/findings but returns 0, so a baseline violation can be recorded
without weakening or deleting its rule.

```powershell
python scripts/check_pi_sdk_architecture.py
python scripts/check_pi_sdk_architecture.py --report-only
```

| Rule | Blocking condition | Structural scope |
|---|---|---|
| `PI001` | Production Pi entrypoint imports DeepAgents or LangGraph. | Python Pi provider/private Worker entrypoints; tests/docs/dormant runtime files excluded. |
| `PI002` | Production Pi entrypoint or SDK host imports/activates Goal, Phase, WorkUnit, or legacy subagent control. | Explicit Python imports and TypeScript call expressions. |
| `PI003` | Public client imports the private Worker router/protocol. | Public Python client router, gateway, and protocol modules; absolute, relative, and `from agent_runtime import websocket/protocol` forms are resolved. |
| `PI004` | Renderer code handles Runtime Token, stored ticket digest, or provider secret identifiers. | Known Pi renderer roots and the production local-import closure reachable from them or `AgentWorkbenchRoute.tsx`, limited to production TS/TSX under `client/src/agent`; tests/stories/specs and dormant legacy owners are excluded. Comments and string-only deny lists are ignored. |
| `PI005` | A Pi renderer dependency constructs `EventSource` or directly imports the legacy stream transport. | The same bounded local-import closure as `PI004`; type-only imports and the dormant legacy transport module itself do not activate the rule. |
| `PI006` | One rendered composition mounts Pi and legacy event owners together. | JSX component ownership propagated through the bounded import graph and evaluated per return expression/top-level conditional branch. Separate Pi/legacy route branches are allowed; this is not a general TypeScript control-flow proof. |
| `PI007` | Pi host calls direct local operations, file-backed Pi sessions, credential/model authority, or executable resource/provider loaders. | Production `electron/pi-runtime/*.ts`; comments, explanatory strings, fail-closed method definitions, and SDK probe are excluded. Literal `readFileSync` authority-file calls and loader call expressions remain blocking. |
| `PI008` | Root Pi packages are missing, ranged, mismatched, or not exactly `0.83.0` in manifests/lock. | Parsed `package.json` and `package-lock.json` root/direct package records. |

Every finding is deterministic and prints rule id, repository-relative file,
line, and reason. The checker does not inspect the untracked `pi/` reference
checkout and does not modify files.

## Task 16 acceptance matrix

`Existing evidence` means a focused test or implementation seam exists in the
current checkout. It does not mean the row has been executed or accepted in
this Task 16A worktree.

| Area | Required acceptance | Existing evidence | Remaining gap / required command | Dependencies | Owner | Blocking |
|---|---|---|---|---|---|---|
| SDK package parity | Published SDK exports, exact 0.83.0 parity, compatible Node/Electron, no use of untracked `pi/`. | `electron/test/pi-coding-agent-sdk-gate.test.js`; exact root pins; `PI008`. | Run `npm run build:pi-runtime` and `node --test electron/test/pi-coding-agent-sdk-gate.test.js` on the integrated Task 15D baseline and record versions/counts. | Installed root Node dependencies; supported Node/Electron runtime. | Task 16 product acceptance | Yes |
| Model parity and secret boundary | Hosted/local streams use Python broker; no credential reaches Node/renderer/logs. | `test_pi_model_broker.py`, adapter contract tests, `platform-model-runtime.ts`, `PI004`/`PI007`. | Real hosted and local model smoke plus payload/log inspection and failure injection. | Configured local model and one test cloud provider; redacted disposable credentials. | Backend + desktop acceptance | Yes |
| Prompt/resources/Skills | Trusted context/template/Skill provenance and digest; executable extensions/packages/providers stay disabled. | `test_pi_resource_manifest.py`, `pi-coding-agent-resources.test.js`, `platform-resource-loader.ts`, `PI007`. | Run native product prompts with allowed and malicious Workspace resources; record loaded/ignored facts. | Disposable Workspace and installed SDK. | SDK host acceptance | Yes |
| Tool parity | No-tool, read, approved write, approved command, result refs, diff/evidence delivery. | `test_pi_no_tool_turn.py`, `test_pi_read_only_build.py`, `test_pi_mutating_tools.py`, `test_pi_managed_execute.py`, `test_pi_result_reference.py`, host/adapter Node tests. | Integrated end-to-end product flows and exact public projection verification. | Python capability services, Worker, disposable Workspace. | Agent product acceptance | Yes |
| Approval recovery | Reject/approve, crash/restart at pending and committed boundaries, exact result without re-execution. | `test_pi_durable_approval.py`, `test_pi_coding_agent_host.py`, host/worker Node restore tests. | Run Worker-process kill/restart with real persisted permission `part_id` through the Task 15D UI. | Projection repair and Task 15D route. | Recovery acceptance | Yes |
| Mutation outcomes | Roll back known mutation; unknown outcome becomes manual review and is never replayed. | `test_agent_mutation_restore.py`, `test_pi_mutation_unknown_outcome.py`, `test_pi_command_unknown_outcome.py`. | Integrated filesystem/command failure injection and post-restart evidence audit. | Disposable Workspace and mutation ledger. | Recovery/security acceptance | Yes |
| Native session behavior | Compaction, retry exhaustion, branch/tree restore, large result reference, corrupt/gapped state refusal. | `test_pi_session_tree_recovery.py`, `test_pi_restart_recovery.py`, `pi-coding-agent-compaction.test.js`. | Integrated Worker crash during compaction/retry/tree change and large-result product delivery. | Installed SDK, SQLite copy, Worker. | SDK/recovery acceptance | Yes |
| Steering lifecycle | Steering, follow-up, cancellation, stale operation rejection, terminal replay. | `test_pi_steering_queue.py`, `test_pi_followup_queue.py`, `test_pi_cancellation.py`, intervention Node tests. | Exercise through the single public socket after Task 15D and verify terminal replay after reconnect. | Task 15D UI and public projection. | Public-client acceptance | Yes |
| Public ticket security | Expiry, replay, cross-owner/session/workspace, invalid subprotocol/origin, no URL credential. | `test_agent_client_websocket.py`, `test_agent_client_protocol.py`, separate routers; `PI003`/`PI004`. | Run complete Task 16 failure matrix and inspect logs/renderer payloads. | Authenticated test users and disposable SQLite. | Public-client security | Yes |
| Command durability | Duplicate command/idempotency, crash after domain commit before receipt, no double apply. | Client gateway/repository tests exist in `test_agent_client_websocket.py`. | Add/run product-shaped crash injection across process restart and compare authoritative receipt/domain facts. | Disposable SQLite and controllable process boundary. | Public-client recovery | Yes |
| Ordered delivery | Duplicate/missing batches, stale generations, reconnect race, slow-consumer backpressure, digest mismatch, authoritative resync, terminal replay. | Protocol/WebSocket tests plus Pi reducer/controller and reconnect tests. | Run Python + Vitest failure suite on integrated v2 projection; then browser/desktop socket tests. | Projection repair, Task 15D route, client dependencies. | Public-client + frontend acceptance | Yes |
| Single client transport | A Pi Build uses one `agent.client.v2` WebSocket and never activates SSE fallback. | `PI005`/`PI006`; Pi transport has WebSocket reconnect; legacy EventSource remains isolated. | Task 15D must switch production routing, then inspect network/process behavior under WebSocket failure. Current baseline cannot satisfy this row. | Projection repair and Task 15D. | Frontend product acceptance | Yes |
| Multi-session isolation | No cross-session frames, approvals, commands, reconnect state, or Worker host reuse. | Pi provider/Worker/client gateway focused tests. | Concurrent clean-desktop sessions with injected stale/cross-scope frames. | Two disposable sessions/Workspaces. | Product recovery/security | Yes |
| Architecture absence | No production legacy runtime/control imports; no private/public crossing; no local/credential/JSONL/executable authority; exact pins. | `scripts/check_pi_sdk_architecture.py` and its 29 focused tests, including bounded renderer import closure and branch-aware composition fixtures. | Run default checker after all Task 15D integration changes. Any finding blocks; do not use `--report-only` for acceptance. The scanner is a targeted structural guard, not a complete TypeScript control-flow analyzer. | Python 3.11 only. | Architecture gate owner | Yes |
| Electron IPC and utility process | Clean Windows startup/shutdown/restart; validated minimal environment; renderer sees no private authority. | `desktop-ipc.test.js`, `pi-runtime-bootstrap.test.js`, `pi-utility-process-baseline.test.js`, package/runtime policy tests. | `npm run test:desktop`, runtime/package policy, then installed clean-desktop smoke with process/log capture. | Windows, packaged runtime/node modules. | Desktop acceptance | Yes |
| Clean desktop product smoke | Create Pi Build, prompt, approval, restart, cancel, compact/branch, deliver evidence with no secret/path disclosure. | Component-focused pieces exist; no Task 16 acceptance artifact exists. | Run on a clean Windows user-data root and record exact versions, commands, counts, skips, artifacts, and limitations. | Integrated projection + Task 15D; clean runtime pack and model. | Release acceptance | Yes |
| Backup / restore | Verified read-only backup, manifest/integrity, restore to matching Git revision; no unrelated Workspace/training/model/dataset/RAG/user loss. | General SQLite backup facilities exist; Task 17 script is not in scope/current baseline. | Before Task 17, rehearse backup/restore on a disposable production-shaped DB; record checksums, row scopes, stop/start ordering, and rollback result. | Quiesced Agent writers/listeners; disposable database copy. | Task 16/17 release owner | Yes |

## Commands reserved for full Task 16 acceptance

These are listed for the later gate and were intentionally not run by Task
16A:

```powershell
python -m pytest server/tests -k "pi_ or agent_client_v2" -q
npm run test:desktop
cd client
npx vitest run
npm run typecheck
npm run build
cd ..
python scripts/check_pi_sdk_architecture.py
```

The later acceptance record must give exact test counts, failures/skips,
package/runtime versions, clean-desktop evidence, backup/restore evidence, and
known limitations. A focused green subset must never be summarized as
production acceptance.
