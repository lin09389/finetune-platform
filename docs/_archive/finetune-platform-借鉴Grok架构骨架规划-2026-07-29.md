# finetune-platform 借鉴 Grok Build 架构骨架 · 规划方案

> **日期**：2026-07-29（v2，经源码核实审查修订）
> **目标项目**：`C:\Users\JHJ\Desktop\finetune-platform`（Python 3.11 + FastAPI + DeepAgents/LangGraph 本地优先 AI Engineer 桌面应用）
> **参考项目**：`C:\Users\JHJ\Desktop\grok-build`（SpaceXAI Grok Build，Rust 终端编码 agent）
> **状态**：规划草案 v2，待评审后进入实施

> **v2 修订说明**：v1 依据 `AGENT_MODULE_DIAGNOSIS.md`（2026-07-09）等文档，部分诊断项已过时。v2 经 2026-07-29 源码核实，修正了 2 个"已修复却被列为待办"的 P0 项、补充了 3 处被低估的复杂度（ToolGateway 推广约束、run_prompt 重构、actor/SQLite 真相源）、补回了持久化队列需求。详见末尾「审查修订记录」。

---

## 执行摘要

finetune-platform 的 agent 模块有一批已被 Grok Build 解决好的工程问题：async/sync 边界崩溃（P0-5）、状态管理散乱、并发靠锁、命令注入、零可观测性。本规划把 Grok 的**外围宿主骨架**（状态 actor、终态枚举、队列调度、扩展点、工具分发、持久化、取消、安全、可观测性）借鉴过来，用 Python 等价物落地。

**根本约束**：finetune 已选定 DeepAgents 为唯一 Agent Loop（ADR-0011），**不照搬 Grok 的 turn loop**，只借鉴其外围宿主骨架，在 DeepAgents 外层包装。

**核心洞察**：finetune 的 P0-5（async/sync 边界）根源是 **threading + asyncio 混合**（`background_task_manager.py:452` 在非 daemon 线程内 `new_event_loop()` + 跨线程 `call_soon_threadsafe` + `threading.Lock` 散布）。`events.py` 的 `_EventSubscriber.loop` + `call_soon_threadsafe` + 类变量 `_lock` 正是这套多 loop 线程模型的直接产物。Grok 的解法是"每会话独占 task + mpsc 无锁"。Python 等价物是**收敛到单一 asyncio event loop + 每 session 一个 task + `asyncio.Queue` 串行化**。这是借鉴主轴。

**推荐起步**：先做 P0（sandbox 注入防护 + CORS + 历史双 DB 数据清理），再做前置调研（定位 DeepAgents/checkpointer 同步阻塞点），最后做最小 `SessionStateActor` 原型验证架构方向。

---

## 一、两个项目背景

### 1.1 finetune-platform（目标）

- **定位**：本地优先、面向独立开发者的个人 AI Engineer，一个 Agent 同时完成软件工程（Coding）与模型工程（LoRA/QLoRA 训练/评估/推理）。
- **技术栈**：Python 3.11 + FastAPI（uvicorn `server.main:app`）+ DeepAgents 0.6.10 + LangGraph 1.2.5（唯一 Agent Loop）+ React/Electron 桌面 + SQLite + ChromaDB + Ollama。
- **进程模型**：三进程（API:8010 / training_worker / inference_server:8020），Electron 监督启停。
- **架构原则**：单一 Agent Loop（DeepAgents）· 强 Session 薄宿主 · 确定性 Workflow · 事件驱动扩展 · 本地安全优先。
- **核心模块**：`server/agent_session/`（60 文件/23.7k 行）、`server/tool_platform/`（controlled 模式工具网关）、`server/training_worker/`（持久化训练队列）。

### 1.2 Grok Build（参考）

- **定位**：Rust 终端编码 agent，三级 actor 架构。
- **骨架要点**（本规划借鉴来源）：
  - `MvpAgent`（进程级）-> `SessionActor`（每会话独占线程）-> `ChatStateActor`（会话状态，独占 task 无锁）三级 actor。
  - `ChatStateActor`：独占 tokio task + mpsc，**无锁**；`Handle` 只持 sender；CQRS + narrow query + 事件回推。
  - `SessionActor run_loop`：biased `select!` + mailbox + promote-in-place 队列调度（front 不弹出 + 私有 completion 通道 + 幂等 drain pump）。
  - turn 终态：`TurnOutcome{Completed/Cancelled{category}/MaxTurnsReached}` + `Result<_, Error>` 二分，3 处穷尽 match。
  - 扩展点：`xai-agent-lifecycle` 四类 contributor，data-only 输入、不交控制权、Builder->Registry 冻结。
  - 工具分发：`ToolBridge` schema-driven + `finalize_output` 单一真理源 + terminal 分离。
  - 安全：`env_expand` 无 shell 展开注入防护 + 序序无关 `deny>ask>allow` + bash 分段递归 fail-closed。
  - 可观测性：OTel + RAII 计时 + fail-closed 计费 + default-deny span 白名单 + 穷举脱敏。

---

## 二、借鉴总原则（先立边界）

| 能借鉴 | 不能/不必借鉴 | 原因 |
|---|---|---|
| ✅ Session 状态 actor 化 | ❌ 自写 turn loop | ADR-0011：DeepAgents 是唯一 Agent Loop |
| ✅ 终态枚举 + turn 生命周期钩子（外层包装） | ❌ send/local twin + blanket impl | Python 无 `Send` bound 问题 |
| ✅ 队列调度（promote-in-place + 幂等泵） | ❌ Rust `Arc::make_mut` COW | Python 无所有权语义 |
| ✅ contributor/registry 扩展点 | | |
| ✅ 统一工具 schema（分阶段） | ❌ 一次性推广 ToolGateway 为所有工具路径 | gateway 刻意拒绝 execute/task/write_todos，enforcement=UNSUPPORTED（见 4.4） |
| ✅ 单一持久化抽象 | | |
| ✅ CancellationToken + 三种取消语义 | | |
| ✅ env_expand 注入防护 + 序序无关权限 | ❌ Landlock/Seatbelt 内核沙箱 | Windows 优先，用 subprocess shell=False 等价 |
| ✅ OTel + default-deny 脱敏 + token/usage | | |
| ✅ **持久化任务队列**（借鉴 finetune 自己的训练队列） | ❌ Grok 的内存队列直接照搬 | finetune agent 有"重启不丢任务"需求，Grok 靠 session 恢复（见 4.3） |

**关键分工**：DeepAgents/LangGraph 仍管 graph state（checkpoint），新的 `SessionStateActor` 管**平台侧**会话状态（phase/status/usage/事件/中断）--两者不冲突。但需明确 actor 内存状态与 SQLite 的同步边界（见 4.1）。

---

## 三、finetune-platform 现状痛点（2026-07-29 源码核实）

> 依据：`AGENT_MODULE_DIAGNOSIS.md`（2026-07-09）、`ARCHITECTURE_REVIEW_2026-07-10.md`、`AGENTS.md`（2026-07-29）+ 源码核实。✅ 标注者为已核实修复。

### P0 致命
1. **P0-5 async/sync 边界**（未根治）：`background_task_manager.py:452` 在非 daemon 线程内 `asyncio.new_event_loop()` 跑 async agent（`_run_prompt_thread_entry`），跨线程协调复杂。DB 实证 9 次 `'coroutine' object is not iterable`。**注意有两条执行路径**：FastAPI `background_tasks.add_task`（`:240`，主 loop）和 detached 线程（`:252-260`）。
2. ~~**P0-4 DB 路径分裂**~~ ✅ **已修复**：`core/storage.py:39` 现为 `APP_DB_PATH = resolve_storage_path(...)`，`resolve_storage_path`（`:26-36`）已把相对路径解析到 `settings.base_dir` 绝对路径。**残留工作**：历史双 DB（`data/app.db` 23 session + `server/data/app.db` 78 session）数据需迁移合并。
3. **P0-1 本地推理拒绝 tool calling**（未修）：`api/inference/openai_routes.py:363` 对 `request.tools` 直接 400。
4. **安全 P0**（未修）：`security/sandbox.py:531/892` `create_subprocess_shell`(shell=True) + 首词白名单可逃逸；`factory.py:258` CORS 反射任意 Origin + 凭据。

### P1 严重
5. ~~**P1-5 子 agent waiting 误判 failed**~~ ✅ **已修复**：`async_subagents.py:324` 现有 `if child_status in CHILD_WAITING_STATUSES:` 分支把 waiting 映射为 running 并 return；`:340` 的二态只针对"已结束但非 completed"，合理。
6. **P1-7 database is locked**（部分缓解）：路径已修但历史双 DB 并发竞争仍在，直到数据合并。
7. **P1-2 checkpoint 膨胀 665MB**（未修）：无 TTL 清理。
8. **异步路由阻塞**（未修）：`api/training.py:1210` 同步 sqlite3、`core/inference/ollama_engine.py` 同步 requests、`core/training_queue.py:181` `time.sleep`。

### 架构级
9. **异步/事件循环正确性缺失**：同步 SQLite + 阻塞 requests 卡死循环。
10. **"能力目录"被当扩展体系**：`apps/capability_registry.py` 静态 tier 表，无插件/hook。
11. **存储单机天花板**：SQLite + 文件锁。
12. **无可观测性主干**：零 OTel、agent 零 token/usage。

### 状态/并发现状（代码实证）
- **状态 7+ 套散乱**：`AgentSessionStatus`(Literal, `status.py:5`) + `phase`(裸字符串, `state.py:42`) + `metadata.state`(嵌套 dict, `state.py:13`) + `CanonicalRunStatus`(另一 Literal, `agent_run_state.py:8`) + 多组 `frozenset`(`status.py:33-43`)。
- **并发靠锁**：`_prompt_tasks_lock`/`_session_start_locks`(`background_task_manager.py:39-44`)、事件总线类变量+Lock(`events.py:25-27`)、`training_queue` 三把锁(`:111-121`)。
- **中断靠轮询 DB**：`_is_interrupted` 每个 event 查 repository(`deepagents_runtime.py:361/365/402/405`)。
- **工具分发割裂**：DeepAgents 内置无 schema / async Pydantic / ToolGateway controlled-only（刻意拒绝 execute/task/write_todos，`gateway.py:15-17`）/ MCP 有 schema 但未集成。
- **取消语义四套**：`asyncio.Task.cancel` + `threading.Event` + `TrainingState.request_stop` + `metadata.interrupt_requested`。

---

## 四、借鉴方案（9 条，逐条映射 + Python 落地）

### 4.1 【最高价值】SessionStateActor

- **解**：P0-5 边界 + P1-7 锁竞争 + 状态散乱
- **Grok 模式**：`ChatStateActor` 独占 task + mpsc + 无锁 + Handle 只持 sender + CQRS + narrow query + 事件回推（`actor/mod.rs:97`、`handle.rs:19`、`state.rs:118`）。
- **⚠️ 前置调研（v2 新增）**：
  1. **定位同步阻塞点**：finetune 用 detached 线程而非主 loop，可能是因 DeepAgents/LangGraph `AsyncSqliteSaver` checkpointer 或某些操作有同步阻塞，放主 loop 会卡其他 HTTP 请求。**收敛 loop 前必须确认这些点**，否则把"卡单线程"变成"卡整个服务"。需 grep 同步 sqlite3/requests/time.sleep 在 agent 执行路径上的使用。
  2. **明确 actor/repository 同步边界**：finetune 消息历史在 LangGraph checkpoint，phase/status 在 `repository`（SQLite）。SessionStateActor 不能只是"再加一层"。需定义：actor 持有内存真相源（phase/status/usage/turn_capture/中断标志），mutation 时**同步落 SQLite**（先内存后落盘，或 actor 即缓存 + 定期 flush），恢复时从 SQLite 重建。明确它**取代** repository 的哪些字段，而非并存。
- **Python 落地**（新建 `server/agent_session/state_actor.py`）：

```python
import asyncio
from dataclasses import dataclass, field
from enum import Enum

@dataclass
class SessionStateActor:
    # 独占持有的平台侧状态（取代 status.py + state.py + metadata.state 的相关字段）
    status: SessionStatus
    phase: Phase
    usage: UsageLedger
    turn_capture: TurnCaptureState | None = None
    cmd_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    event_queue: asyncio.Queue = field(default_factory=asyncio.Queue)  # 取代 EventBus 类变量
    repository: SessionPersistence  # 落盘依赖

    async def run(self):
        while True:
            cmd = await self.cmd_queue.get()
            if cmd is None: break
            await self.handle(cmd)

    async def handle(self, cmd):
        # mutations: 改 self 字段 + 同步落 SQLite（单线程 asyncio，内存无锁）
        # queries: cmd.reply (asyncio.Future) -> set_result
        # narrow: get_status_len() 等只回标量
        ...

@dataclass
class SessionStateHandle:
    cmd_queue: asyncio.Queue  # 只持 queue，廉价复制
    def mark_running(self): self.cmd_queue.put_nowait(MarkRunning())
    async def get_status(self) -> SessionStatus:
        fut = asyncio.get_running_loop().create_future()
        self.cmd_queue.put_nowait(GetStatus(reply=fut))
        return await fut
```

- **收益**：消除 `_prompt_tasks_lock`/`_session_start_locks`、`events.py` 类变量+Lock（其 `call_soon_threadsafe` 是多 loop 产物，收敛后自然消失）；`_is_interrupted` 轮询改通道通知。
- **注意**：不改 DeepAgents，只迁移平台侧状态。LangGraph checkpoint 保留。

### 4.2 终态枚举 + Turn 生命周期钩子

- **解**：状态散乱 + 轮询中断
- **Grok 模式**：`TurnOutcome{Completed/Cancelled{category}/MaxTurnsReached}` + `Result<_, Error>` 二分 + `TurnLifecycleContributor`（`types.rs:43`、`turn.rs:988`）。
- **⚠️ 前置子任务（v2 新增）**：`deepagents_runtime.py:337 run_prompt` 内有 **5 个提前 return 点**，语义各异：`:362/366` interrupted、`:368` pending_permission（HITL）、`:378` trajectory_not_ready、`:385` completed。简单的 `try/finally + outcome 变量`无法区分它们（都走同一 finally）。**需先重构 `run_prompt` 的返回值为一枚举**（如 `ReturnReason{Interrupted/WaitingPermission/TrajectoryNotReady/Completed/Failed}`），外层再映射到 `TurnOutcome`。
- **Python 落地**：

```python
class TurnOutcome(Enum):
    COMPLETED = auto()
    CANCELLED = auto()    # 带 category: PermissionRejected/Interrupted/...
    MAX_STEPS = auto()
    FAILED = auto()       # 基础设施错误

# 前置：重构 run_prompt 返回 (session_dict, ReturnReason)
async def run_prompt(self, ...) -> tuple[dict, ReturnReason]:
    async for ev in graph.astream_events(...):
        if self._interrupt_requested():  # 通道通知，非轮询
            return session, ReturnReason.INTERRUPTED
    ...
    return session, ReturnReason.COMPLETED

# 外层 lifecycle 包装
async def run_prompt_with_lifecycle(self, ...):
    await self.dispatch(TurnLifecycle.START, ...)
    session, reason = await self.run_prompt(...)
    outcome = RETURN_REASON_TO_OUTCOME[reason]
    await self.dispatch_turn_terminal(outcome)
    return outcome
```

- **收益**：终态穷尽（加新态测试强制处理）、轮询改通道、return 语义显式化。

### 4.3 队列调度：持久化队列 + 幂等泵（v2 修订）

- **解**：并发 prompt 竞争 + cancel 误清队列 + 重启不丢任务
- **⚠️ v2 修正**：finetune 的 agent 任务有"服务重启不丢"需求（P0-3 daemon 问题的核心诉求）。Grok 的 agent 队列是**内存的**（重启靠 session 恢复），直接照搬不满足 finetune 需求。**应借鉴 finetune 自己的训练队列**（`training_worker/repository.py`，SQLite 持久化 + lease + heartbeat + `recover_expired`，最扎实的子系统）做持久化，再叠加 Grok 的 promote-in-place 内存排队语义。
- **Python 落地**：
  - prompt 入队写 SQLite（持久化），worker 抢占 lease + 心跳，重启 `recover_expired` 回收。
  - 内存层用 Grok 的 promote-in-place（front 不弹出直到 completion）+ 幂等 `maybe_start_next` 泵。
  - 普通 cancel 只移除 running、**保留**排队 prompt 让队首自动接班（Grok 三种取消语义）。
- **收益**：重启不丢 + cancel 不误清 + 队首自动接班。

### 4.4 统一工具分发 schema（v2 修订：分阶段）

- **解**：三套割裂 + MCP 未集成
- **⚠️ v2 修正**：`gateway.py:15-21` 明确声明 ToolGateway **刻意**进程内、刻意拒绝 `execute`/`task`/`write_todos`（enforcement=UNSUPPORTED）、刻意"no second event log/approval engine"。一次性推广为所有工具路径与这些显式约束冲突，且 `execute`（命令执行，最关键工具）的 enforcement 需新实现，非"包一层 schema 适配器"能解决。
- **分阶段落地**：
  1. **阶段一**：让 MCP 接入 ToolGateway（MCP 已有 schema，`mcp/tool_registry.py`，目前未集成）。低风险，直接收益。
  2. **阶段二**：评估 `execute`/`task`/`write_todos` 的 enforcement 可行性，逐个纳入。需先设计这些工具的 allow/ask/deny 策略与审批适配。
  3. legacy DeepAgents 内置工具保持可用（生产默认），不强行迁移。
- **收益**：MCP 真正集成、controlled 模式逐步扩展、不破坏现有默认路径。

### 4.5 扩展点：contributor/registry

- **解**：capability_registry 静态表 + 无 hooks
- **Grok 模式**：contributor data-only 不交控制权 + Builder->Registry 冻结 + 四类钩子（`lib.rs:1-3`、`send/registry.rs:43`）。
- **Python 落地**：

```python
class TurnLifecycleContributor(Protocol):
    async def on_turn_start(self, inp: TurnStartInput) -> None: ...
    async def on_turn_done(self, inp: TurnDoneInput) -> None: ...
    async def on_turn_abort(self, inp: TurnAbortInput) -> None: ...
    async def on_turn_error(self, inp: TurnErrorInput) -> None: ...

class ExtensionRegistryBuilder:
    def __init__(self): self._turn = []
    def turn_lifecycle(self, c): self._turn.append(c); return self
    def build(self) -> ExtensionRegistry:
        return ExtensionRegistry(tuple(self._turn))  # tuple 不可变 = 冻结
```

`capability_registry` 升级为动态注册。**send/local twin 省略**。提前为 Phase 17 Hooks 打基础。

### 4.6 持久化抽象 + 路径统一（v2 修订）

- **解**：5 种存储散乱 + checkpoint 膨胀（DB 路径已修，见三节 P0-4）
- **Grok 模式**：单一 `ChatPersistence` trait(append/replace) + actor 独占调用。
- **Python 落地**：
  - **历史数据迁移**：合并 `data/app.db`（23 session）+ `server/data/app.db`（78 session），处理 schema/数据冲突（需迁移脚本，非简单复制）。
  - 定义 `SessionPersistence` `Protocol` 收敛 app.db + checkpoint，统一恢复入口。
  - checkpoint TTL 清理任务（LangGraph checkpoint 由 DeepAgents 管，平台侧加 TTL 即可）。

### 4.7 安全：注入防护 + 序序无关权限（v2 工作量修正）

- **解**：sandbox.py 注入 + CORS
- **Grok 模式**：env_expand 无 shell 展开 + 严格模式拒绝 `$(...)`/反引号 + 序序无关 `deny>ask>allow` + bash 分段递归 fail-closed。
- **⚠️ v2 工作量修正**：`shell=False` 改造需**逐命令验证**--现有命令可能依赖 shell 特性（管道、env 展开、glob），机械改 `shell=False` 会破坏行为，可能需补 shell 等价逻辑（参数列表拆分、env 注入、管道用 subprocess 管道或 Python 实现）。
- **Python 落地**：
  - `subprocess.run(args_list, shell=False)` + 显式拒绝含 `$(`/反引号的输入（除非白名单允许）。
  - 权限策略改序序无关 `deny>ask>allow` + 命令分段递归，无法分解则 fail-closed 到 ask。
  - CORS 收紧为白名单 Origin。

### 4.8 可观测性：OTel + token/usage + default-deny 脱敏

- **解**：零可观测性
- **Grok 模式**：OTel + RAII 计时 + fail-closed 计费 + default-deny span 白名单 + 穷举脱敏。
- **Python 落地**：
  - `opentelemetry-sdk` 埋点，`model_call_coordinator` 处采集 token/usage（Grok `UsageLedger` 双账本 + fail-closed：读不到账单 ≠ 零消耗）。
  - span 属性用**白名单**（默认拒绝）+ 脱敏用户内容/prompt。
  - 复用已有 `trace_middleware` 的 correlation_id。

---

## 五、优先级路线图（v2 修订）

| 优先级 | 借鉴项 | 解的痛点 | 工作量 | 依赖 |
|---|---|---|---|---|
| **P0 立即** | 4.7 安全（shell=False 逐命令验证 + CORS + 拒绝 $()） | sandbox 注入 + CORS | 3-5 天 | 无 |
| **P0 立即** | 4.6 历史双 DB 数据迁移合并 | P0-4 残留 | 2-3 天 | 无 |
| **前置调研** | 4.1 调研 DeepAgents/checkpointer 同步阻塞点 + actor/repository 同步边界 | 为 4.1 铺路 | 2-3 天 | 无 |
| **P1 1-2 周** | 4.1 SessionStateActor（先接管 status+phase+interrupt） | P0-5 边界 + P1-7 锁 + 状态散乱 | 1-2 周 | 前置调研 |
| **P1 1-2 周** | 4.2 前置：重构 run_prompt 返回值为 ReturnReason → Turn 终态枚举 + 外层 lifecycle + CancellationToken | 轮询中断 + 终态散乱 | 1 周 | 4.1 |
| **P2 2-4 周** | 4.3 持久化队列（训练队列模型 + Grok 内存语义） | cancel 误清 + 重启不丢 | 1-2 周 | 4.1 |
| **P2 2-4 周** | 4.4 阶段一：MCP 接入 ToolGateway | MCP 未集成 | 1 周 | 无 |
| **P2 2-4 周** | 4.6 持久化 Protocol + checkpoint TTL | 5 种存储散乱 + 膨胀 | 1 周 | 4.6 P0 |
| **P3 1-2 月** | 4.4 阶段二：execute/task enforcement 评估与纳入 | 工具割裂 | 2-3 周 | 4.4 阶段一 |
| **P3 1-2 月** | 4.5 contributor/registry | 静态 tier 表 + 无 hooks | 2 周 | 4.2 |
| **P3 1-2 月** | 4.8 OTel + token/usage + 脱敏 | 零可观测性 | 2 周 | 无 |

---

## 六、推荐起步路径（v2 修订）

### 第一步（本周，独立于架构，立即收益）
1. `security/sandbox.py` 改 `subprocess.run(args_list, shell=False)` + 拒绝 `$()`/反引号（**逐命令验证**，3-5 天）。
2. `apps/factory.py:258` CORS 收紧为白名单 Origin。
3. 历史双 DB 数据迁移合并（迁移脚本，2-3 天）。

> 注：v1 列的"DB 绝对路径"和"SubagentOutcome 三态"经核实**已修复**，不再列为待办。

### 第二步（前置调研，1 周）
4. grep agent 执行路径上的同步阻塞点（sqlite3/requests/time.sleep），确认能否收敛到单一 loop。
5. 定义 SessionStateActor 与 repository 的同步边界（哪些字段 actor 接管、内存/SQLite 同步策略、恢复重建路径）。

### 第三步（验证 actor 模式，2-3 周）
6. 最小 `SessionStateActor` 原型--只接管 `status` + `phase` + `interrupt` 状态，用 `asyncio.Queue`，消除 `_is_interrupted` DB 轮询（改通道通知）。先在一个 session 跑通，验证"单 task + Queue 串行化 + 无锁"可行，再逐步收敛 usage/turn_capture/事件。

### 避坑提醒（来自 Grok 血泪）
- **硬取消边界**：`CancellationToken`（`asyncio.Event` + `Task.cancel`），硬取消时 turn lifecycle 结束钩子**不会执行**--依赖结束钩子副作用的逻辑要改由 cancel 路径或 `finally` 保证。
- **退避别爆炸**：用 `min(base * 2**n, cap)`，别用 `base * 1000**n`（Grok 曾因指数退避写错导致 11.6 天静默挂起）。
- **越界容错**：按 offset 切片访问会话历史的代码，越界返回空而非异常。
- **fail-closed 计费**：读不到 token 账单时返回"读不到"而非"零消耗"。
- **不要为线程而线程**：收敛 loop 前先确认阻塞点，否则把"卡单线程"变成"卡整个服务"。

---

## 七、Python 适配对照表（Rust -> Python）

| Grok (Rust) | finetune (Python) | 说明 |
|---|---|---|
| 独占 tokio task + mpsc | `asyncio.Task` + `asyncio.Queue` | 单线程 asyncio 天然串行，无需锁 |
| `ChatStateHandle` 只持 sender | `Handle` 只持 `asyncio.Queue` | Queue 可多持有者 |
| `oneshot::Sender` 回执 | `asyncio.Future` | query 统一回执 |
| enum 穷尽 match | `Enum` + `match` + 测试强制 | Python match 不强制穷尽，靠测试补 |
| trait + blanket impl | `Protocol` / `ABC` + 注册 | send/local twin 省略 |
| `Arc::make_mut` COW | `copy.copy` / 不可变视图 | 无所有权语义 |
| `CancellationToken` (tokio) | `asyncio.Event` + `Task.cancel` | |
| `RwLock`/`Mutex` | （尽量消除）actor 串行化 | 目标是减少锁 |
| `#[deny(unused_variables)]` | 测试 + ruff lint | 强制字段不漂移 |
| RAII Drop guard | `try/finally` / `contextmanager` | 保证 flag 清理 |
| Landlock/Seatbelt 沙箱 | `subprocess` shell=False + 路径白名单 | Windows 优先 |
| Grok 内存 agent 队列 | **训练队列 SQLite lease+heartbeat** | finetune 需持久化 |

---

## 八、关键文件索引（finetune-platform）

**Agent 核心**：
- `server/agent_session/service.py`（生命周期门面）
- `server/agent_session/deepagents_runtime.py`（`:337` run_prompt 5 个 return 点 / `:361` _is_interrupted 轮询）
- `server/agent_session/services/background_task_manager.py`（`:240` BackgroundTasks 路径 / `:252-260` detached 线程 / `:452` 线程内 new_event_loop / `:39-44` 锁）
- `server/agent_session/status.py`（`AgentSessionStatus` Literal + frozenset）
- `server/agent_session/state.py`（`phase` 裸字符串 / `metadata.state` 嵌套 dict）
- `server/agent_session/events.py`（`:25-27` 类变量+Lock / `:19` _EventSubscriber.loop / `:68` call_soon_threadsafe）
- `server/agent_session/async_subagents.py`（`:324` CHILD_WAITING_STATUSES 已修 waiting 误判）
- `server/agent_session/permission.py`（HITL interrupt_on）

**工具**：
- `server/tool_platform/gateway.py`（`:15-21` 刻意拒绝 execute/task/write_todos + 无第二引擎约束 / `:53-65` 终态枚举）
- `server/mcp/tool_registry.py`（MCP，有 schema 但未集成）

**调度**：
- `server/training_worker/repository.py`（SQLite 持久队列 + lease + heartbeat，**4.3 借鉴对象**）
- `server/core/training_queue.py`（in_process，三把锁）

**基础设施**：
- `server/core/storage.py`（`:26-39` resolve_storage_path 已修 DB 路径）
- `server/core/agent_run_state.py`（`CanonicalRunStatus`）
- `server/apps/factory.py`（`:258` CORS）
- `server/security/sandbox.py`（`:531/892` create_subprocess_shell）

**Grok 对照**：
- `grok-build/crates/codegen/xai-chat-state/src/actor/{mod,state,handle,commands,events}.rs`
- `grok-build/crates/codegen/xai-agent-lifecycle/src/{lib.rs,send/registry.rs}`
- `grok-build/crates/codegen/xai-grok-hooks/src/env_expand.rs`

---

## 九、风险与约束

1. **不推翻 DeepAgents**：所有借鉴在外层包装，LangGraph graph state 不动。
2. **渐进式 + 前置调研**：actor 化前必须先定位同步阻塞点、明确 actor/SQLite 同步边界，避免大爆炸式重构。
3. **Windows 优先**：沙箱用 subprocess + 白名单，不依赖 Linux 内核特性。
4. **团队版兼容**：业务语义不直接依赖 SQLite，actor/Protocol 抽象便于未来 PG/Redis 适配。
5. **测试先行**：actor 化、终态枚举、run_prompt 重构需配套测试（取消/恢复/并发 prompt/5 种 return 路径）。
6. **不与 ToolGateway 显式约束冲突**：工具统一走分阶段，不强行纳入 enforcement=UNSUPPORTED 的 built-ins。

---

## 十、实施检查清单（v2）

- [ ] P0：`sandbox.py` shell=False 逐命令验证 + 拒绝 `$()`/反引号
- [ ] P0：CORS 白名单
- [ ] P0：历史双 DB 数据迁移合并
- [ ] 前置：grep agent 执行路径同步阻塞点
- [ ] 前置：定义 SessionStateActor/repository 同步边界
- [ ] P1：`SessionStateActor` 原型（status+phase+interrupt）
- [ ] P1：重构 `run_prompt` 返回值为 ReturnReason
- [ ] P1：`TurnOutcome` 枚举 + 外层 lifecycle + CancellationToken
- [ ] P2：持久化队列（训练队列模型 + Grok 内存语义）
- [ ] P2：MCP 接入 ToolGateway
- [ ] P2：持久化 Protocol + checkpoint TTL
- [ ] P3：execute/task enforcement 评估与纳入
- [ ] P3：contributor/registry
- [ ] P3：OTel + token/usage + 脱敏

---

## 附录：审查修订记录（v1 → v2）

| 项 | v1 | v2 修订 | 依据 |
|---|---|---|---|
| P0 DB 绝对路径 | 列为 P0 立即 | ✅ 已修，改为"历史双 DB 数据迁移" | `storage.py:26-39` resolve_storage_path |
| P0 SubagentOutcome 三态 | 列为 P0 立即 | ✅ 已修，删除 | `async_subagents.py:324` CHILD_WAITING_STATUSES |
| 4.4 ToolGateway 推广 | "推广为所有工具统一路径" | 分阶段（先 MCP，后评估 execute enforcement） | `gateway.py:15-21` 刻意约束 |
| 4.2 外层 lifecycle | "try/finally 包一层" | 前置：重构 run_prompt 返回值为 ReturnReason | `deepagents_runtime.py:337` 5 个 return 点 |
| 4.1 SessionStateActor | 直接做 | 增加前置调研（阻塞点 + actor/SQLite 同步边界） | 线程模型动机未明 + 真相源矛盾 |
| 4.3 队列 | 借鉴 Grok 内存队列 | 借鉴训练队列持久化模型 + Grok 内存语义 | finetune 需重启不丢 |
| P0 工作量 | shell=False 2 天 | 3-5 天逐命令验证 | shell 特性依赖 |
| 借鉴总原则表 | 无"持久化队列"行 | 新增"持久化任务队列"行 | 同 4.3 |

**核实强化主轴的证据**：`events.py:19/27/68` 的 `_EventSubscriber.loop` + 类变量 `_lock` + `call_soon_threadsafe` 正是多 loop 线程模型的产物，收敛单一 loop 后自然消失--反向证明"收敛单一 asyncio loop"主轴正确。
