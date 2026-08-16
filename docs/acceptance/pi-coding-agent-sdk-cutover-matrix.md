# Pi Coding Agent SDK cutover inventory and acceptance matrix

Status: Task 16B baseline synchronization (2026-08-15). Task 16A is complete
as a static architecture gate; Task 16 product acceptance remains incomplete.
This document does not authorize the Task 17 state clear or Task 18 removal.

## Gate order

The required order is:

1. Task 15A–15E are integrated: Pi Build identity, the persisted
   session-bound permission `part_id`, and the production Pi Workbench/public
   `agent.client.v2` route are the current source facts; the private
   `PI_SESSION_HOST` default is still `core`;
2. complete Task 16B baseline repairs and run the deterministic baseline suite;
3. run all Task 16C automated parity/security/CI, Task 16D real-desktop/model/
   failure-injection, and Task 16E backup/restore acceptance on the integrated
   product;
4. only after every blocking Task 16 row passes, enter Task 17 to back up and
   clear legacy Agent state and remove Agent SSE;
5. Task 18A inventories and decouples non-Build DeepAgents consumers before
   Task 18B removes only proven-unreachable Agent runtime slices.

Focused checks in this worktree prove only the checker contract. They are not a
clean-desktop run, a release test, or production acceptance.

## Current production architecture inventory

This inventory is derived from the integrated Task 15 source baseline
`70e33ca801a8cfd607c256a4a3962b05a0488c49`, not from stale plan completion
records.

| Boundary | Current source facts | Classification / cutover implication |
|---|---|---|
| Pi Build selection | `server/agent_session/runtime_contract.py` resolves persisted `runtime_provider`, permits Pi only for Build, removes legacy orchestration controls and subagents; `AgentWorkbenchRoute.tsx` routes an identified Pi Build to Pi Workbench/public `agent.client.v2`. | Task 15D switched the public renderer route, not the private host default. Python remains session/provider authority; Pi is explicit and fail-closed and never silently falls back to DeepAgents. |
| Create / execute / restore | `server/agent_runtime/pi_provider.py::_session_host()` and `electron/pi-runtime/worker.ts::sessionHostFromEnvironment()` allow `core|coding-agent` and both default to `core`; explicit `PI_SESSION_HOST=coding-agent` selects one `CodingAgentHost` per session, which composes the published `AgentSession`. | The Coding Agent SDK host exists behind the private Worker boundary but is not the current default. Task 16C/16D must run it explicitly and record that fact; Task 17 changes the default. Platform SQLite journal/snapshot facts remain authoritative; Pi JSONL is not the product store. |
| Public client | `server/api/agent_client.py` issues authenticated, short-lived one-time tickets and accepts `agent.client.v2`; `server/agent_runtime/client_gateway.py` owns public connection/command delivery; `server/apps/routers.py` mounts `api.agent_client`. | Public REST ticket + WebSocket is separate from the Worker protocol. Tickets are sent in the subprotocol, not a URL. |
| Private Worker | `server/agent_runtime/websocket.py` registers loopback bootstrap and `agent.pi.runtime.v1` WebSocket routes through `_register_internal_runtime_transport` in `server/apps/routers.py`. | Private process-scoped Runtime Token boundary. It must never be imported by public client or renderer code. |
| Legacy Agent SSE | `server/api/agent_sessions.py` still mounts global and per-session `text/event-stream` endpoints; `client/src/agent/transport/agentTransport.ts` still constructs `EventSource`. | Legacy rollback/legacy-session reachability remains until Task 17. It must not be composed with Pi Build or used as a WebSocket fallback; Training and evaluation SSE are outside this cutover. |
| Workbench route | `client/src/agent/workbench/AgentWorkbenchRoute.tsx` classifies persisted Pi Build identity and renders `PiAgentWorkbench`; legacy sessions retain their explicit legacy branch. | Task 15D production routing is integrated. Task 16 must now prove the one-WebSocket behavior, failure handling, and clean-desktop product evidence rather than infer them from source. |
| Electron IPC | `electron/main.js` supervises the Pi utility process using a validated minimal environment; `electron/preload.js` exposes only narrow desktop runtime APIs and does not expose Pi bootstrap credentials. | Renderer must continue to receive no Runtime Token, ticket digest, provider secret, JWT, or absolute private path. |
| DeepAgents / LangGraph | `server/agent_session/service.py`, legacy runtime files, startup checkpoint cleanup, and rollback APIs still exist; `server/api/cloud_chat.py` also instantiates `DeepAgentsProjectChatRunner`. Task 13 guards explicit Pi sessions from Build execution paths. | Legacy runtime is retained for rollback/historical compatibility and Cloud Chat is an active non-Build consumer. Task 18A must inventory and decouple/explicitly retain every consumer before Task 18B removes dependencies. |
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
| `PI007` | Pi host calls direct local operations, file-backed Pi sessions, executable resource/provider loaders, or registers a model provider outside `native-model-runtime.ts`; the native grant module itself must not touch the filesystem, log, or persist. | Production `electron/pi-runtime/*.ts`; comments, explanatory strings, fail-closed method definitions, and SDK probe are excluded. Literal `readFileSync` authority-file calls and loader call expressions remain blocking. Data-form `registerProvider` inside `native-model-runtime.ts` is the single sanctioned seam (ADR-0020). |
| `PI008` | Root Pi packages are missing, ranged, mismatched, or not exactly `0.83.0` in manifests/lock. | Parsed `package.json` and `package-lock.json` root/direct package records. |

Every finding is deterministic and prints rule id, repository-relative file,
line, and reason. The checker does not inspect the untracked `pi/` reference
checkout and does not modify files.

## Task 16 acceptance matrix

`Existing evidence` means a focused test or implementation seam exists in the
current checkout. It does not mean the row has been executed or accepted in
Task 16C–16E.

| Area | Required acceptance | Existing evidence | Remaining gap / required command | Dependencies | Owner | Blocking |
|---|---|---|---|---|---|---|
| SDK package parity | Published SDK exports, exact 0.83.0 parity, compatible Node/Electron, no use of untracked `pi/`. | `electron/test/pi-coding-agent-sdk-gate.test.js`; exact root pins; `PI008`. | Run `npm run build:pi-runtime` and `node --test electron/test/pi-coding-agent-sdk-gate.test.js`; all SDK-host fixtures/product tests must explicitly set `PI_SESSION_HOST=coding-agent` and record versions/counts. | Installed root Node dependencies; supported Node/Electron runtime. | Task 16 product acceptance | Yes |
| Model parity and secret boundary | Native Pi model providers (ADR-0020): model calls execute in the worker from a session-scoped `model.grant` issued by Python; the grant stays in memory, never journaled, never logged, never in env/files, and never reaches the renderer or public frames. | `test_pi_sdk_acceptance.py` grant hygiene tests, `native-model-runtime.ts`, `PI004`/`PI007`. | Real hosted and local model smoke plus payload/log inspection and failure injection. | Configured local model and one test cloud provider; redacted disposable credentials. | Backend + desktop acceptance | Yes |
| Prompt/resources/Skills | Trusted context/template/Skill provenance and digest; executable extensions/packages/providers stay disabled. | `test_pi_resource_manifest.py`, `pi-coding-agent-resources.test.js`, `platform-resource-loader.ts`, `PI007`. | Run native product prompts with allowed and malicious Workspace resources; record loaded/ignored facts. | Disposable Workspace and installed SDK. | SDK host acceptance | Yes |
| Tool parity | No-tool, read, approved write, approved command, result refs, diff/evidence delivery. | `test_pi_no_tool_turn.py`, `test_pi_read_only_build.py`, `test_pi_mutating_tools.py`, `test_pi_managed_execute.py`, `test_pi_result_reference.py`, host/adapter Node tests. | Integrated end-to-end product flows and exact public projection verification. | Python capability services, Worker, disposable Workspace. | Agent product acceptance | Yes |
| Approval recovery | Reject/approve, crash/restart at pending and committed boundaries, exact result without re-execution. | `test_pi_durable_approval.py`, `test_pi_coding_agent_host.py`, host/worker Node restore tests. | Run Worker-process kill/restart with real persisted permission `part_id` through the Pi Workbench. | Integrated Pi route and disposable SQLite. | Recovery acceptance | Yes |
| Mutation outcomes | Roll back known mutation; unknown outcome becomes manual review and is never replayed. | `test_agent_mutation_restore.py`, `test_pi_mutation_unknown_outcome.py`, `test_pi_command_unknown_outcome.py`. | Integrated filesystem/command failure injection and post-restart evidence audit. | Disposable Workspace and mutation ledger. | Recovery/security acceptance | Yes |
| Native session behavior | Compaction, retry exhaustion, branch/tree restore, large result reference, corrupt/gapped state refusal. | `test_pi_session_tree_recovery.py`, `test_pi_restart_recovery.py`, `pi-coding-agent-compaction.test.js`. | Integrated Worker crash during compaction/retry/tree change and large-result product delivery. | Installed SDK, SQLite copy, Worker. | SDK/recovery acceptance | Yes |
| Steering lifecycle | Steering, follow-up, cancellation, stale operation rejection, terminal replay. | `test_pi_steering_queue.py`, `test_pi_followup_queue.py`, `test_pi_cancellation.py`, intervention Node tests. | Exercise through the single public socket and verify terminal replay after reconnect. | Integrated Pi route and public projection. | Public-client acceptance | Yes |
| Public ticket security | Expiry, replay, cross-owner/session/workspace, invalid subprotocol/origin, no URL credential. | `test_agent_client_websocket.py`, `test_agent_client_protocol.py`, separate routers; `PI003`/`PI004`. | Run complete Task 16 failure matrix and inspect logs/renderer payloads. | Authenticated test users and disposable SQLite. | Public-client security | Yes |
| Command durability | Duplicate command/idempotency, crash after domain commit before receipt, no double apply. | Client gateway/repository tests exist in `test_agent_client_websocket.py`. | Add/run product-shaped crash injection across process restart and compare authoritative receipt/domain facts. | Disposable SQLite and controllable process boundary. | Public-client recovery | Yes |
| Ordered delivery | Duplicate/missing batches, stale generations, reconnect race, slow-consumer backpressure, digest mismatch, authoritative resync, terminal replay. | Protocol/WebSocket tests plus Pi reducer/controller and reconnect tests. | Run Python + Vitest failure suite on integrated v2 projection; then browser/desktop socket tests. | Integrated Pi route and client dependencies. | Public-client + frontend acceptance | Yes |
| Single client transport | A Pi Build uses one `agent.client.v2` WebSocket and never activates SSE fallback. | `PI005`/`PI006`; Pi transport has WebSocket reconnect; legacy EventSource remains isolated. | Inspect network/process behavior under WebSocket failure in Task 16D. | Integrated Pi route. | Frontend product acceptance | Yes |
| Multi-session isolation | No cross-session frames, approvals, commands, reconnect state, or Worker host reuse. | Pi provider/Worker/client gateway focused tests. | Concurrent clean-desktop sessions with injected stale/cross-scope frames. | Two disposable sessions/Workspaces. | Product recovery/security | Yes |
| Architecture absence | No production legacy runtime/control imports; no private/public crossing; no local/credential/JSONL/executable authority; exact pins. | `scripts/check_pi_sdk_architecture.py` and its 29 focused tests, including bounded renderer import closure and branch-aware composition fixtures. | Task 16A is complete; run the default checker after every relevant integration change. Any finding blocks; do not use `--report-only` for acceptance. The scanner is a targeted structural guard, not a complete TypeScript control-flow analyzer. | Python 3.11 only. | Architecture gate owner | Yes |
| Electron IPC and utility process | Clean Windows startup/shutdown/restart; validated minimal environment; renderer sees no private authority. | `desktop-ipc.test.js`, `pi-runtime-bootstrap.test.js`, `pi-utility-process-baseline.test.js`, package/runtime policy tests. | `npm run test:desktop`, runtime/package policy, then installed clean-desktop smoke with process/log capture. | Windows, packaged runtime/node modules. | Desktop acceptance | Yes |
| Clean desktop product smoke | Create Pi Build, prompt, approval, restart, cancel, compact/branch, deliver evidence with no secret/path disclosure. | Component-focused pieces exist; no Task 16 acceptance artifact exists. | Run with `PI_SESSION_HOST=coding-agent` on a clean Windows user-data root and record exact versions, commands, counts, skips, artifacts, and limitations. | Integrated projection; clean runtime pack and model. | Release acceptance | Yes |
| Backup / restore | Verified read-only backup, manifest/integrity, restore to matching Git revision; no unrelated Workspace/training/model/dataset/RAG/user loss. | General SQLite backup facilities exist; Task 17 script is not in scope/current baseline. | Before Task 17, rehearse backup/restore on a disposable production-shaped DB; record checksums, row scopes, stop/start ordering, and rollback result. | Quiesced Agent writers/listeners; disposable database copy. | Task 16/17 release owner | Yes |

## Commands reserved for full Task 16 acceptance

Task 16C–16E use deterministic file lists or dedicated acceptance artifacts;
do not use a broad `-k` expression because it performs substring matching.

### Task 16C — automated acceptance and CI

```powershell
$env:PI_SESSION_HOST = "coding-agent"
python -m pytest server/tests/test_pi_sdk_acceptance.py server/tests/test_agent_client_v2_acceptance.py -q
python -m pytest server/tests/test_pi_cancellation.py server/tests/test_pi_durable_approval.py server/tests/test_pi_steering_queue.py server/tests/test_agent_client_workbench_projection.py server/tests/test_agent_client_websocket.py server/tests/test_agent_runtime_unit_of_work.py -q
npm run build:pi-runtime
node --test electron/test/pi-coding-agent-sdk-gate.test.js electron/test/pi-coding-agent-product.test.js
cd client
npx vitest run
npm run typecheck
npm run build
cd ..
python scripts/check_pi_sdk_architecture.py
```

Create the two Python acceptance artifacts and the Node product artifact, and
wire the existing Task 16A checker plus its focused tests into CI. Record exact
test counts, failures/skips, package/runtime versions, and the explicit SDK-host
selection.

### Task 16D — real model and clean-desktop evidence

With `PI_SESSION_HOST=coding-agent`, run `npm run test:desktop` and the real
Windows local/hosted-model, Worker crash/restart, multi-session, public
transport failure-injection, and clean-user-data-root smoke matrix. Record
logs, redaction evidence, artifacts, versions, counts, and skips.

### Task 16E — backup and restore rehearsal

On a disposable production-shaped database, record quiesce ordering, backup
manifest/checksums, read-only integrity verification, scoped restore, matching
Git rollback, and preservation of unrelated data. A focused green subset must
never be summarized as production acceptance.
