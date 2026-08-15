# server/agent_session AGENTS.md

本文件只覆盖 `server/agent_session/` 子树（Agent Session 领域包）的约定、禁止事项与本地验证命令。项目级概述、命令面与安全边界见根 [`AGENTS.md`](../../AGENTS.md)；目录树详解、设计模式与 API 端点全表见 [`docs/architecture-reference.md`](../../docs/architecture-reference.md)；Pi Build 的现行边界见 ADR-0015、ADR-0017 与 ADR-0019，历史 DeepAgents 决策见 ADR-0011，均位于 [`docs/adr/`](../../docs/adr/)。

## 子树约定

- **Pi Build 运行时边界（ADR-0015/0017/0019）**：持久化 `runtime_provider=pi` 的 Build 会话由 Pi runtime 执行。当前私有 host 有 `core` 与 `coding-agent` 两种明确选择，`server/agent_runtime/pi_provider.py::_session_host()` 和 `electron/pi-runtime/worker.ts::sessionHostFromEnvironment()` 都在 `PI_SESSION_HOST` 缺失时默认 `core`；仅显式 `PI_SESSION_HOST=coding-agent` 使用 Pi Coding Agent SDK host。Task 15D 只切换 renderer Pi Workbench/public `agent.client.v2` 路由；Task 17 才会把 private host 默认值切到 `coding-agent` 并移除 legacy Agent transport。Python 保持会话、Provider、Workspace、审批、Gateway、SQLite 与公开 `agent.client.v2` 的权威。Pi Build 不得静默回退到 DeepAgents 或 Agent SSE；私有 `agent.pi.runtime.v1` Worker 通道不属于 renderer。`DeepAgentsSessionRunner`（`deepagents_runtime.py`）和 `runtime_factory.DeepAgentsRuntimeFactory` 仅服务明确的 legacy/rollback 路径，不能由 Pi Build 实例化。`DeepAgentsProjectChatRunner` 是 Cloud Chat 的独立只读消费者，Task 17/18 前不得随 Build legacy 路径一并删除。
- **会话生命周期**：状态全集与分组以 `status.py` 为单一事实源（EXECUTOR_BOUND 重启即丢失；WAITING 保留 checkpoint；TERMINAL 终态）。所有 status/phase/metadata/latch 转换必须经 `AgentSessionStateMachine`（`session_state_machine.py`）的 `mark_*` 方法，每个转换同步 execution plan 状态。生命周期入口在 `service.py` 门面（委派 `services/` 下 Lifecycle/BackgroundTask/Approval/Recovery/EventBroadcast 服务）；重启恢复走 `RecoveryService.recover_active_sessions_after_restart`。
- **持久化**：`repository.py` 写主 SQLite（`core.storage.APP_DB_PATH`）的 `agent_sessions` / `agent_parts` / `agent_events` / `agent_subtasks` / `agent_subtask_events` / `agent_training_links` 表，列级迁移用 PRAGMA 补列。
- **Checkpoint 持久化**：LangGraph checkpoint 用独立 SQLite（默认 app.db 同目录 `langgraph_checkpoints.db`，`LANGGRAPH_CHECKPOINT_DB` 可覆盖），与业务库分离避免争用。`deepagents_checkpoint.get_checkpointer` 是唯一 checkpointer 工厂（AsyncSqliteSaver 单例 + WAL + `LANGGRAPH_SQLITE_BUSY_TIMEOUT` 在此生效，默认 30000ms）。
- **异步子 Agent 隔离**：`AsyncSubagentService`（`async_subagents.py`）为每个子任务创建独立**子会话**并记录 `agent_subtasks`，asyncio.Semaphore 限并发（默认 2），事件经 notify_event 回传父会话（`async_subtask_*` 事件类型）。委派授权以 `async_subagent_policy.py` 为准：父 Agent 须 `can_delegate` 且目标在 `async_subagent_targets` 内、目标须 `can_be_handoff_target`。
- **训练工具路由**：`training_tools.py` 的会话级工具（propose/submit/resume/cancel/get_training_summary）一律经 `agent_training.service.AgentTrainingService` 走控制面，不直接调训练引擎；变更类工具（`TRAINING_MUTATING_TOOL_NAMES`）强制 DeepAgents HITL + 一次性授权；仅 build agent 且 task_mode ∈ {train, hybrid} 启用。训练进度对账走 `training_run_sync.py`：只读读取 Worker store，绝不把 Agent repository 交给 Worker。
- **阶段工具投影**：`phase_tool_router.py` 按阶段（inspect/plan/implement/verify/review/deliver）× 工具类别产出 `PhaseToolProjection`（schema `agent.execution.phase_projection.v1`），叠加 Agent manifest tool_policy 白名单与 goal plan file scope hints。
- **权限与审批**：自治模式（confirm_all / safe_auto / read_only）与文件系统权限档位（build/readonly/deny_all）以 `permission.py` 为准；显式 `metadata.deepagents_interrupt_on` 永远优先于模式默认值；`.env` 等敏感路径文件系统级拒绝。HITL 决策打包用 `approval.py`。失败保护由 `failure_guard.AgentFailureGuard` 观察事件流（连续失败/无进展/无动作阈值触发 `AgentLoopGuardTriggered`）。
- **事件系统分工**：Pi Build 的公开实时投影由 `agent.client.v2` 的持久化 Workbench projection/outbox 提供；旧 `events.AgentSessionEventBus` SSE 与 `deepagents_events.DeepAgentsEventMapper` 只保留给明确 legacy/rollback 路径，直到 Task 17。`execution_plan_events.apply_execution_event_to_session` 仅回放历史或非-Pi 控制事实，不得重新激活 Pi 的 Goal/Phase/WorkUnit authority。
- **API 分工**：HTTP 入口在 `server/api/agent_sessions.py`（另有 `agent_eval.py`、`cloud_chat.py` 复用），API 层只做鉴权（`get_agent_session_user`）、请求模型与 HTTP 语义；业务逻辑全部在本包（见 `server/api/AGENTS.md` 薄路由层约定）。

## 禁止事项

- 禁止为 Pi Build 新增第二个 Agent 执行循环、DeepAgents fallback 或 SSE fallback，也不得让平台工作流成为第二个 LLM planner；`core`/`coding-agent` 的当前显式双-host 边界和未来 Task 17 SDK-host default 都必须 fail-closed。
- 禁止把仍存活的 Cloud Chat 等非-Build DeepAgents 消费者误判为 Pi Build legacy 路径；Task 18A 完成可达性盘点并迁移/明确保留前，不得删除其运行时或依赖。
- 禁止绕过 `AgentSessionStateMachine` 直接写会话 status/phase/latch（会造成 execution plan 与状态漂移）。
- 禁止绕过 `deepagents_checkpoint.get_checkpointer` 自建 checkpointer，或把 LangGraph checkpoint 写入业务 app.db。
- 禁止训练工具直接调用 `training_engine/` 或让 Worker 持有 Agent repository（一律走 `AgentTrainingService` 控制面 + `training_run_sync` 只读对账）。
- 禁止将变更类训练工具（submit/resume/cancel）移出 HITL 审批，或绕过 `async_subagent_policy` 的 can_delegate/can_be_handoff_target 校验启动子 Agent。
- 禁止在 `chat_agent/` 或其他模块复活工具执行路径（ADR-0001：`server/agent_session/` 是唯一开发 Agent 运行时，chat_agent 仅做意图分类）。

## 本地验证命令

```bash
# 仓库根目录执行（完整跑需 uv sync --frozen --extra all --extra dev 环境）

# 语法快速检查（Agent 链路核心文件）
python -m py_compile server/agent_session/repository.py server/agent_session/service.py server/agent_session/async_subagents.py server/agent_session/deepagents_runtime.py server/agent_session/deepagents_checkpoint.py server/tests/test_agent_session_deepagents_runtime.py

# 运行时/checkpoint/子 Agent 集成回归（核心）
python -m pytest server/tests/test_agent_session_deepagents_runtime.py -q

# Agent 链路重点回归（与根 AGENTS.md 一致）
python -m pytest server/tests/test_agent_session_deepagents_runtime.py server/tests/test_agent_session_auth_optional.py server/tests/test_agent_frontend_diagnostics.py server/tests/test_agent_execution_plan.py server/tests/test_agent_execution_plan_events.py server/tests/test_agent_execution_plan_recovery.py server/tests/test_agent_trajectory.py -q

# 按改动域选择
python -m pytest server/tests/test_agent_session_deepagents_events.py -q          # 事件映射
python -m pytest server/tests/test_agent_session_training_tools.py -q             # 训练工具路由/HITL
python -m pytest server/tests/test_agent_session_tool_trust.py -q                 # 权限/工具信任
python -m pytest server/tests/test_agent_session_project_chat.py -q               # 只读项目讨论
python -m pytest server/tests/test_agent_session_context_engineering.py -q        # 上下文工程
```
