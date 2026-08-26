# Phase B 交接文档 — Pi Agent Runtime Convergence（2026-08-22）

接手者请先读：任务全文见对话/计划 `docs/plans/2026-08-21-pi-agent-runtime-convergence.md`（在 task17 worktree，已 staged）。

## 1. 当前状态

- Worktree：`C:\Users\JHJ\Desktop\finetune-platform\.worktrees\pi-convergence-b`
- 分支：`codex/pi-runtime-convergence-phase-b`，基线 `4190783`，**工作树干净**
- 提交链（勿 amend/rebase，勿推送/合并）：
  - `100cc5d` fix(agent): complete pi worker frame directions（B0）
  - `35cf15f` test(agent): keep runtime websocket tests robust across fastapi versions（B0 附带：venv 已升 fastapi 0.141.1/starlette 0.49.3，修了 3 个版本漂移测试）
  - `a648b4a` fix(agent): clear model grants with coding host lifecycle（B1）
  - `bc56af0` refactor(agent): remove legacy pi core host（B2）
  - `787b960` refactor(agent): remove dormant model broker execution（B3）
- **B0–B3 已完成，B4 进行到一半（只做了侦查，未改任何文件），B5 未开始**

## 2. 已完成内容摘要

- **B0**：`worker_registry.py` PI_TO_PYTHON_FRAME_TYPES 补 `ASSISTANT_TEXT_DELTA`/`ASSISTANT_MESSAGE_COMPLETED`；新测试在 `test_pi_runtime_protocol.py::test_assistant_frames_are_pi_to_python_directed`。
- **B1**：`worker.ts` `removeCodingHost` 加 `modelGrants.delete(sessionId)`（身份守卫内）、`closeAllCodingHosts` 在 await 前 `modelGrants.clear()`；3 个新生命周期测试在 `electron/test/pi-runtime-worker.test.js`（teardown 释放 grant / 重连丢弃全部 grant / grant 不跨会话不泄漏）。注意该文件里 `waitFor(predicate, describeState)` 的 message 是**惰性函数**（早前字符串快照误导过调试）。
- **B2**：删 `turn-host.ts`、`pi-runtime-intervention.test.js`；`PI_RUNTIME_ADAPTER_FACTS_KEY` 迁至新 `electron/pi-runtime/runtime-adapter-facts.ts`；worker.ts 删 core 分支（`sessionHostFromEnvironment` → `assertCodingAgentSessionHost()`，只校验 fail-closed）；tsconfig/package-policy/inspect-package 清理。
- **B3**（Python）：删 `model_broker.py`、`test_pi_model_broker.py`；`websocket.py` 删 broker import/构造/`app.state.pi_model_broker`/MODEL_SAMPLE 派发——**model.sample 现在显式 fail-closed**（记 warning + close 4406，新测试 `test_websocket_rejects_ownerless_model_sample_fail_closed`）；`pi_provider.py` 删 `model_broker` 参数/`_model_broker`/cancel 调用。
- **B3**（Node）：删 `session-runner.ts`、`platform-model-runtime.ts`、`pi-runtime-session-runner.test.js`；`PlatformModelFact`/`PLATFORM_MODEL_SCHEMA_VERSION` 移入 `native-model-runtime.ts`；coding-agent-host 删 runner（maintenance 逻辑改为 `ensureMaintenanceAdapters` + `this.turn ?? this.maintenanceTurn`），删 model.* handleFrame 分支（worker 会拒绝，fail-closed）；**sdk-probe 重写为 native 验证**：`createNativeModelRuntime(grant, {streamSimple: fakeGateStream})`（离线、无 fake broker），result.model 改为 `{grantLeakedToSession, modelRequests, streamedText}`；adapters/resources 测试迁移到 `createNativeModelRuntime` + `fakeAssistantStream`/`testGrantFor`（来自 `electron/test/pi-native-model-helpers.js`，已导出）。
- **Checker**：`EXPECTED_CONVERGENCE_FINDINGS` 已**清空**（空 MappingProxyType），PI009–PI011 规则保留为纯阻断；重写了基线相关测试为"重新引入即阻断"语义。当前真实仓库：**标准与 --audit 都 exit 0，0 blocking / 0 expected / 0 STALE**。
- 测试现状：`test_pi_sdk_architecture.py` 51 passed；`test_pi_runtime_convergence.py` **1 failed / 10 passed**（唯一红灯 = B4 的 reducer 测试，符合预期）；`test_pi_runtime_websocket.py` 10 passed；`test_pi_no_tool_turn.py` 4 passed（补了 pi_adapter_facts 种子 + grant fixture + grant-then-start_turn 双帧弹出 + final_message_id——这些是 678758e 以来收集崩溃掩盖的基线漂移）；`npm run test:desktop` 121 tests / **119 pass / 1 fail**——`local-runtime-artifact.test.js` 的 tar 失败是**环境问题**（GNU tar 把 `C:\` 当远程主机；已在纯净 phase-a worktree 复现一致，与 Phase B 无关，报告中按"环境性跳过"说明即可）。

## 3. B4 待办（下一步，侦查已完成）

目标：`client/src/agent/runtime/agentRuntime.ts` + `client/src/agent/components/AgentSessionRail.tsx` 删除无 dispatcher 的死状态，让 `test_agent_runtime_reducer_has_no_unreachable_global_stream_semantics` 转绿。

侦查结论（已验证）：
- 死符号仅存在于这两个文件；**无任何生产 dispatcher、无测试引用**这些符号。
- `agentRuntime.ts`：state 字段 `globalConnection`(~L79)/`unreadSessionIds`(~L81)（含上方中文注释"全局事件流连接状态"等一并删）；actions `global_stream_event`(~95)/`global_connection_changed`(~96)/`clear_unread`(~97)；initialState(~131-132)；reducer cases ~L236-250（clear_unread 片段）、~L384-432（三个 case）。**行号是 Approximate，最后一次 sed 读取被取消，编辑前必须重新 Read**。保留 `RecentAgentSession`、`stream_event` 等其余一切。
- `AgentSessionRail.tsx`：可选 prop `unreadSessionIds`(L49,66) + 未读小红点渲染(L271-273)；`AgentSessionRail.module.css` 的 `unreadDot` 一并删（若仅此使用）。`globalConnection` 在 rail 中无引用。
- 该 rail 在生产中经 `AgentWorkbenchShell` 的 `desktopSessionRail`/`mobileSessionRail` 槽渲染（当前仅测试填槽），不影响删除。
- 完成后验证：`cd client && npx vitest run && npm run typecheck && npm run lint && npm run build`；Python 侧 `pytest server/tests/test_pi_runtime_convergence.py` 应 **11 passed**。
- 提交：`refactor(agent-ui): remove residual agent stream state`

## 4. B5 待办

1. 更新 `docs/architecture/pi-runtime-convergence-inventory.md`：追加 Phase B 删除记录（不重写 Phase A 历史事实；Task 16D 继续 WAIVED/DEFERRED — NOT PASS）。
2. 可选补强：PI009/PI011 的 CLI 级"重新引入即 exit 1"测试（PI010 已有 `test_reintroduced_broker_residual_fails_the_standard_checker_run`）。
3. 提交：`test(agent): close pi runtime convergence findings`

## 5. 最终验证矩阵（任务书要求）

- Python：`pytest server/tests/test_pi_runtime_convergence.py test_pi_sdk_architecture.py test_pi_runtime_protocol.py test_pi_runtime_websocket.py test_pi_coding_agent_host.py test_pi_sdk_default_cutover.py test_pi_sdk_acceptance.py test_pi_restart_recovery.py test_pi_provider_branch_compaction.py test_pi_no_tool_turn.py -q`（单行命令）；期望全部收集、convergence 11 passed。
- `python scripts/check_pi_sdk_architecture.py` 与 `--audit`：均 exit 0，显示 `RESULT pass: 0 blocking findings (0 expected Phase A residual(s))`，无 STALE。
- Node：`npm run build:pi-runtime`；逐个 `node --test electron/test/{pi-runtime-worker,pi-runtime-bootstrap,pi-coding-agent-host,pi-coding-agent-product,pi-coding-agent-compaction,pi-coding-agent-resources,pi-coding-agent-adapters,package-policy}.test.js`；`npm run test:desktop`（119/121，唯一失败=环境性 tar 问题，报告说明）。
- 前端：`cd client && npx vitest run && npm run typecheck && npm run lint && npm run build`（PiBuildNoLegacyTransport 必须通过）。
- 静态：`python -m ruff check <改动文件>`、`py_compile`、`git diff --check`。
- 最终报告按任务书 19 项写全。

## 6. 环境与坑

- Python 一律用 `C:/Users/JHJ/Desktop/finetune-platform/.venv/Scripts/python.exe`（共享 venv，pytest/ruff/black 齐全；勿 uv sync/install）。
- worktree 内 `node_modules`、`client/node_modules` 是指向主工作区的 **Junction**（mklink /J），勿删；npm/vitest 依赖它工作。
- pytest 从 worktree 根跑（conftest 处理 sys.path）；`scripts.check_pi_sdk_architecture` 可直接 import。
- 主工作区（master）有用户自己的未提交改动，**不要碰**；`.worktrees/pi-convergence-a` 是 Phase A 归档（4190783），`.worktrees/task17`（5d53425）里有 staged 的总计划文档。
- 红线（任务书）：不改 DeepAgents/Project Chat/Cloud Chat/Train/Hybrid（Phase C）；不删 private v1 model.* decoder/golden（含 model.grant 活路径）；不动 agent.client.v2；不装依赖/不改 lockfile；不清理真实用户数据；不进 Phase C–I；不推送不合并。
- `unit_of_work.py`/`repository.py`/`approval_resume.py` 的 model.* journal 读取是**历史会话回放面**，刻意保留（不是 broker producer）。

## 7. 最终报告要点提示（写报告时用）

- 5 红灯→11 passed 路径：B1 转绿 2 个（grant teardown ×2），B2 转绿 1 个（core host），B3 转绿 1 个（broker chain），B4 转绿最后 1 个（reducer）。
- 13 expected→0：B1 删 PI011×2，B2 删 PI009×3，B3 删 PI010×8（含 turn-host 的 session-runner-import）并清空。
- session-runner 活职责迁移：maintenance operation identity/快照回调 → `maintenanceTurn` + `ensureMaintenanceAdapters`；PlatformModelFact → `native-model-runtime.ts`。
- sdk-probe 现验证 native provider（streamSimple 前置拦截，无 HTTP、无 fake broker）。
- B0 红→绿证据：新测试先以 `RuntimeError: frame directions must be exhaustive and disjoint` 失败，补方向后 62 passed 且 websocket/default_cutover 恢复收集。
