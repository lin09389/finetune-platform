# DeepAgents Consumer Matrix — Phase C Classification

Branch: `codex/pi-runtime-convergence-phase-c` (baseline `1cd85ae`, Phase B
complete).  Executable gates live in
`server/tests/test_deepagents_consumer_boundaries.py`: the Pi Build import
closure, the construction boundary, fail-closed dispatch, retention pins,
the neutral tool contract, and the matrix-completeness check that fails when
a new production DeepAgents/LangGraph consumer appears without a named owner.

Task 16D remains **WAIVED / DEFERRED — NOT PASS**.  This document records
classification only; it does not relabel acceptance evidence.

## Disposition summary

| # | Consumer / product | Disposition | Named owner (production import) |
| - | --- | --- | --- |
| 1 | **Pi Build** (`agent_id=build`, `task_mode=build`, `runtime_provider=pi`) | **DeepAgents forbidden** — import closure, construction, and fallback are gate-tested | — (no DeepAgents import allowed) |
| 2 | **Project Chat** | **Retain** | `agent_session/project_chat.py` (runner + file prep), `agent_session/runtime_factory.py`, `agent_session/runtime.py` |
| 3 | **Cloud Chat** | **Retain** | `api/cloud_chat.py` (context pack consumer → Project Chat runner) |
| 4 | **Train** | **Retain (explicit)** — training tools keep DeepAgents HITL + one-shot authorization semantics; routed via `AgentTrainingService` control plane, not the Pi runtime | `agent_session/training_tools.py` (no family import; semantics owner), legacy runner via service |
| 5 | **Hybrid** | **Retain (explicit)** — hybrid task modes resolve per-session runtime; Pi legs run Pi, non-Pi legs keep the legacy runtime | `agent_session/runtime_contract.py` dispatch (`resolve_runtime_provider`), legacy runner via service |
| 6 | **Async subagents** | **Retain, Pi-isolated** — every entrypoint rejects Pi parents (`_reject_pi_legacy_control`); children inherit runtime explicitly, never implicitly | `agent_session/async_subagents.py` (lazy `DeepAgentsSessionRunner` per child) |
| 7 | **Tool Platform DeepAgents adapter** | **Retain as non-Build owner + shared data contracts** | `tool_platform/adapters/deepagents.py`; neutral enum moved to `tool_platform/enforcement.py` |
| 8 | **Historical / test / compat code** | **Retain with proof of ownership** | see "Legacy surface" below; nothing deleted in Phase C because every module still has a live owner |

## Pi Build closure (what Phase C changed)

Before: importing the Pi production entry chain (`agent_session.service`,
`agent_session.services.*`, `agent_runtime.*`, `tool_platform.gateway`)
transitively loaded `deepagents_runtime`, `deepagents_checkpoint`,
`deepagents_events`, `context.deepagents`, `tool_platform.adapters.deepagents`
and the full `langgraph` package.  After:

- `service.py` — `DeepAgentsSessionRunner` is now a lazily-constructed
  `cached_property`; the work-unit orchestrator holds a `_LazyLegacyRunner`
  proxy, so service init never builds (or imports) DeepAgents.
- `services/model_call_coordinator.py` — model wiring sync only updates an
  already-constructed runner; a lazy runner picks up the current `model_call`
  on first legacy use.
- `services/background_task_manager.py` — `build_deepagents_context_pack`
  imported inside the legacy prompt branch only; the Pi branch is unchanged
  fail-closed (`Pi runtime worker is not ready` → `needs_manual_review`,
  never a DeepAgents fallback).
- `agent_runtime/tool_bridge.py`, `tool_platform/gateway.py`,
  `tool_platform/builtins/gateway_tools.py` — import
  `DeepAgentsEnforcementCapability` from the new runtime-neutral
  `tool_platform/enforcement.py`; the DeepAgents adapter re-exports the same
  enum object (single source, no copy).
- `agent_session/tool_projection.py` — the DeepAgents builtin registry and
  enforcement lookup materialize lazily inside the legacy projection path.
- `agent_session/failure_guard.py` — the shared tool-failure classifier
  `content_indicates_tool_failure` moved here from `trajectory.py`, so the
  Pi-path guard no longer loads LangChain/LangGraph types; `trajectory.py`
  and `deepagents_events.py` import it from the neutral home.

Gate evidence: `test_pi_build_import_closure_loads_no_deepagents_or_langgraph`
(fresh-subprocess import probe over 19 Pi entry modules),
`test_service_init_does_not_construct_deepagents_runner` (sentinel),
`test_explicit_pi_prompt_without_worker_fails_closed` (fail-closed + sentinel
fallback proof), `test_neutral_enforcement_module_imports_no_deepagents`.

## Non-Build retention evidence

- Project Chat: `test_project_chat_runner_remains_the_named_deepagents_owner`
  + the full `test_agent_session_project_chat.py` suite.
- Cloud Chat: `api/cloud_chat.py` keeps `build_deepagents_context_pack` and
  the Project Chat runner; covered by the matrix gate + existing suites.
- Async subagents: `test_async_subagents_reject_pi_parent_sessions` pins the
  `_reject_pi_legacy_control` guard (applied on all five entrypoints);
  `test_agent_async_subagents.py` retains legacy child semantics.
- Train/Hybrid: unchanged; `test_agent_session_training_tools.py` and the
  controlled-build cutover suite stay green.  No product semantics changed.

## Migration / ADR boundaries (not Phase C decisions)

- Pi-native async subagents (children running the Pi runtime) would be a new
  capability — requires an ADR; today Pi parents simply cannot delegate.
- Retiring the legacy DeepAgents runtime (Project Chat / Cloud Chat / Train
  consumers) is a Phase H+ decision; today every remaining import has a
  named owner and no global-removal claim is made.
- The `"deepagents"` capability *string key* used by gateway builtin
  registration (`required_capabilities={"deepagents"}`) predates the split;
  renaming it would be a wire-contract change — ADR territory.

## Legacy surface with proof of ownership (matrix completeness set)

Every module below carries a live DeepAgents/LangGraph-family import or is a
family-named module; `test_every_production_deepagents_import_has_a_named_owner`
fails if one disappears from this list or a new module joins without an
entry in the test's `MATRIX_OWNERS` (kept in lockstep with this document):

`agent_session`: `deepagents_runtime.py`, `deepagents_checkpoint.py`,
`deepagents_events.py`, `deepagents_compat.py`, `platform_shell.py`,
`project_chat.py`, `runtime.py`, `runtime_factory.py`, `runtime_policy.py`,
`service.py` (lazy), `services/background_task_manager.py` (lazy),
`tool_projection.py` (lazy), `tool_result_limits.py`, `trajectory.py`,
`async_subagents.py`, `model_adapter.py`, `permission.py`;
`api`: `cloud_chat.py`, `agents.py`; `context/__init__.py`,
`context/deepagents.py`; `skills/__init__.py`, `skills/deepagents.py`,
`skills/test_skills_system.py`; `tool_platform/adapters/__init__.py`,
`tool_platform/adapters/deepagents.py`, `tool_platform/builtins/execute.py`.

Phase C deletes nothing from this list: each entry has a live product owner
above, and removal claims must wait until an owner is retired deliberately.
