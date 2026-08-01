# Backend Runtime Resilience Implementation Plan

> **Execution:** implement this plan in order, with a failing characterization test before each behavior change. Keep commits atomic and do not mix Agent Session / Task 12 work into this branch.

**Goal:** remove confirmed event-loop stalls and polling hot paths, make GPU admission atomic and observable, and make inference capabilities/timeouts match actual backend behavior.

**Product constraint:** local-first Windows desktop remains the default. Do not introduce Redis, PostgreSQL, a distributed GPU scheduler, or new required services.

## Source-verified findings

1. **Confirmed — synchronous work in async routes.** `server/api/inference_engine/__init__.py` calls synchronous engine discovery/load/unload/info methods directly. Ollama implementations use `requests`. `server/api/training.py` worker-mode queue endpoints call the SQLite repository directly.
2. **Confirmed — directory and serialization hot paths.** dataset list routes call a synchronous full-directory `rglob` on every request. Evaluation SSE serializes the complete `cases` array on every loop despite `ReleaseRegistry` already maintaining a monotonic version.
3. **Confirmed — queue polling.** `TrainingQueue._worker_loop` waits for an execution slot with `time.sleep(0.1)` instead of a condition notification.
4. **Partially confirmed — GPU coordination.** Training and inference already use an exclusive cross-process lease, so normal operation is not inherently concurrent. The real defect is that claim is a read-then-replace sequence without an inter-process critical section, and the lease does not record device or memory-admission facts. Preserve exclusive admission for consumer GPUs; do not implement unsafe concurrent VRAM partitioning.
5. **Confirmed — inference contract drift.** `/internal/capabilities` advertises universal batch support while the base backend explicitly raises `NotImplementedError` and only some backends implement native batching. Non-stream OpenAI-compatible requests do not have a whole-request deadline.
6. **Rejected as stated — per-request unload jitter.** `release_model()` decrements a reference count; it does not unload the model. Existing LRU/shutdown paths own unloading. Add regression coverage, but do not redesign this correct behavior.
7. **Scope correction — JSON storage.** There are many JSON serialization sites, but evaluation state already uses SQLite `ReleaseRegistry` as authority and JSON as export compatibility. This phase optimizes the verified evaluation stream and does not attempt a repository-wide storage migration.

## Wave 0 — Baseline and characterization

**Files:**
- Modify targeted tests listed in later waves only.
- Do not modify production code until the relevant failing test exists.

**Steps:**
1. Record the current branch/commit and ensure the worktree is clean.
2. Run the focused baseline suites:

```powershell
.\.venv\Scripts\python.exe -m pytest server/tests/test_inference_engine.py server/tests/test_training.py server/tests/test_training_queue.py server/tests/test_datasets.py server/tests/test_integration_evaluation.py server/tests/test_phase0_security.py -q
```

3. Add event-loop heartbeat characterization tests for slow sync engine/repository calls.
4. Commit only after each following wave passes its focused tests.

## Wave 1 — Remove blocking work from HTTP event loops

**Files:**
- Modify `server/api/inference_engine/__init__.py`
- Modify `server/api/training.py`
- Modify `server/api/datasets.py`
- Add or modify `server/tests/test_inference_engine.py`
- Modify `server/tests/test_training.py`
- Modify `server/tests/test_datasets.py`

**Implementation:**
1. Offload legacy synchronous engine operations (`is_available`, model listing/info, load/unload, stats if blocking) with the project `run_sync`/`asyncio.to_thread` boundary. Do not convert the engine interface in this wave.
2. Offload worker-mode `queue_status()` and `get_job()` repository reads.
3. Offload dataset enumeration from both list endpoints. Introduce a small bounded TTL size cache keyed by resolved dataset directory plus `info.json` modification facts; invalidate on dataset mutations where practical. The cache is display metadata only and must never authorize a path.
4. Preserve response schemas and status codes.

**Acceptance:** an injected slow synchronous function must not prevent an independent event-loop heartbeat from advancing.

## Wave 2 — Replace polling and full-payload comparison

**Files:**
- Modify `server/core/training_queue.py`
- Modify `server/api/evaluation.py`
- Modify `server/core/release_registry.py` only if a narrow version-read API is needed
- Modify `server/tests/test_training_queue.py`
- Modify `server/tests/test_integration_evaluation.py`

**Implementation:**
1. Replace the 100 ms slot spin with `threading.Condition`. Notify on task completion, cancellation, capacity changes, and shutdown. Waiting must remain cancellable and shutdown must not strand a dequeued task.
2. Add/read the existing monotonic `ReleaseRegistry.version` in the evaluation SSE path. Serialize and emit the payload only when the version changes, plus exactly one terminal event. Heartbeats must not serialize `cases`.
3. Keep the JSON export compatibility path, but do not use exported files as runtime authority.

**Acceptance:** no `time.sleep(0.1)` slot loop; no repeated full `cases` serialization while a run version is unchanged; terminal payload is emitted once.

## Wave 3 — Atomic, truthful GPU admission

**Files:**
- Modify `server/core/gpu_coordination.py`
- Modify call sites in `server/training_worker/worker.py`, `server/training_engine/model_loader.py`, and `server/api/inference/scheduler.py` only as required to pass admission facts
- Modify `server/tests/test_phase0_security.py`
- Add a focused multi-process GPU coordination test if it cannot fit clearly in the existing file
- Update `server/.env.example` only if a new configuration key is genuinely needed

**Implementation:**
1. Make claim/renew/release one atomic cross-process transaction. Prefer a SQLite-backed lease row or a proven cross-platform critical section; a read-then-`os.replace` sequence is insufficient.
2. Version the persisted lease schema and record `device_id`, holder, owner, timestamps, requested/reserved bytes when known, and optional total bytes. Existing lease files must migrate or fail closed with an actionable diagnostic.
3. Continue to permit only one of training or inference on a logical consumer GPU. Memory facts improve admission diagnostics and future extensibility; they do not authorize concurrent workloads.
4. Never trust `torch.cuda.memory_allocated()` from one process as global free VRAM. Use it only as local diagnostics. Unknown capacity must not weaken the exclusive lease.
5. Add contention tests using two processes/independent coordinator instances, stale-lease recovery, owner mismatch, and release behavior.

**Acceptance:** two simultaneous conflicting claims cannot both succeed; user-facing errors include the active holder/device and safe remediation without leaking sensitive paths.

## Wave 4 — Truthful inference capabilities and deadlines

**Files:**
- Modify `server/api/inference/backends/base.py`
- Modify concrete backend capability declarations as needed
- Modify `server/inference_server/app.py`
- Modify `server/api/inference/openai_routes.py`
- Modify or add focused inference capability/timeout tests

**Implementation:**
1. Add an explicit backend capability contract (for example `supports_native_batch`) rather than inferring support from method presence. Base default is false; only implementations with working batch methods return true.
2. Change `/internal/capabilities` to report truthful global and per-backend batch facts. Do not advertise a batch API route that does not exist. Preserve schema compatibility where possible by retaining the boolean with corrected semantics and adding detail fields.
3. Enforce `settings.inference_service_read_timeout_seconds` as a whole-request deadline for non-stream completion, including model acquisition and generation. Map deadline expiry to a stable 504 error/code and always release a successfully acquired reference.
4. Preserve streaming idle/read timeout behavior; do not impose a total wall-clock timeout on healthy long streams unless the existing public contract says so.
5. Add a regression proving acquire/release keeps a loaded model cached at refcount zero and does not unload per request.

## Wave 5 — Integrated verification and documentation

**Files:**
- Update `docs/architecture-reference.md` only for facts that changed
- Update this plan with commit hashes and measured results

**Focused verification:**

```powershell
.\.venv\Scripts\python.exe -m pytest server/tests/test_inference_engine.py server/tests/test_training.py server/tests/test_training_queue.py server/tests/test_datasets.py server/tests/test_integration_evaluation.py server/tests/test_phase0_security.py -q
.\.venv\Scripts\python.exe -m pytest server/tests/test_openai_compatible_api.py server/tests/test_inference_service_boundary.py server/tests/test_inference_routes.py -q
.\.venv\Scripts\python.exe -m ruff check server/core/gpu_coordination.py server/core/training_queue.py server/api/training.py server/api/datasets.py server/api/evaluation.py server/api/inference server/inference_server
git diff --check
```

Run broader non-integration backend tests if the focused suites pass and the installed extras permit it. Report unavailable heavy validation as a limitation, not a pass.

## Commit boundaries

1. `fix(api): offload blocking backend reads`
2. `perf(runtime): remove queue and evaluation polling hot paths`
3. `fix(gpu): make local admission atomic and observable`
4. `fix(inference): enforce truthful capabilities and deadlines`
5. `docs(backend): record resilience acceptance`

## Wave 5 acceptance record

Baseline and wave commits (the worktree remains detached from `master`):

| Boundary | Commit | Measured result |
|---|---|---|
| Baseline | `b9356bee1a5cff9e267c068bfde2bdb90f4584ce` | 118 collected; 117 passed, 1 known failure at `test_training_pipeline_cleanup_releases_gpu_lease` because its fake context lacks `settings` |
| Wave 1 | `9c8b69cfd73d3035292e2602911a65a7523623b4` | Focused inference/training/dataset suite: 78 passed |
| Wave 2 | `daaabef4b2705df9b33ec8988eb5b726e9a0a4e6` | Focused queue/evaluation suite: 24 passed |
| Wave 3 | `95d4aeaa3b3d6b790063a281d4aa2e5db7046dd4` | GPU contention, legacy migration, owner guard, and requested-bytes tests: 4 passed |
| Wave 4 | `1ff76f8723d013de954cd8c4bf3be61c4ca7c561` | OpenAI/service-boundary/routes suite: 46 passed |
| Wave 5 | this documentation commit | See the final commit hash reported with this commit; no runtime files are changed in this wave |

Review-fix commits after the initial Wave 5 record:

| Review fix | Commit | Measured result |
|---|---|---|
| GPU owner/admission | `f131f6c` | Phase 0 suite: 28 passed; same-holder/different-owner contention is covered in the independent-process contention case, and owner/path redaction is covered in the holder-blocking case |
| GPU lease initialization | `f2b97ff` | Legacy-file first-use migration now retries transient Windows activation locks; the same independent-process contention case runs from a fresh legacy lease file |
| Inference acquisition | `3fda096` | OpenAI/service-boundary/routes suite: 48 passed; real HF sync-loader heartbeat and late acquisition cleanup are covered |

Final focused verification:

- `test_inference_engine.py test_training.py test_training_queue.py test_datasets.py test_integration_evaluation.py test_phase0_security.py`: 130 collected; 130 passed
- `test_openai_compatible_api.py test_inference_service_boundary.py test_inference_routes.py`: 48 passed
- `git diff --check`: passed
- `py_compile` over changed Python production modules: passed
- The original plan-scope Ruff command had 49 findings. The review-fix exact Ruff run over all 11 changed Python files has 17 findings, all on pre-existing lines outside the review-fix hunks; no new finding was reported on the changed logic lines
- Broader non-integration backend validation was not run; heavy GPU/native inference and e2e coverage remain environment-dependent

## Explicit non-goals

- No repository-wide JSON-to-SQLite migration.
- No concurrent fractional VRAM scheduler.
- No Redis/PostgreSQL/Kubernetes requirement.
- No change to Agent Session, Task 12, Train/Hybrid product modes, or frontend protocols.
- No removal of the existing model cache/LRU scheduler.
