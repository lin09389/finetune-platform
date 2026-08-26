# Phase D 交接文档 — Pi 原生工具定义 / Python Gateway 唯一执行权威（2026-08-23）

任务全文见粘贴的任务书（Phase D）。总计划：`.worktrees/task17/docs/plans/2026-08-21-pi-agent-runtime-convergence.md`（Phase D 章节，但以任务书为准：执行顺序 D0→D1→D4→D2→D3，grep 阻断规则）。

## 0. 一句话现状

**read/ls/find/write 四个家族已完成迁移并提交；edit/bash 未开始；正在排查一个产品级测试超时（审批暂停→重启→精确恢复，worker B 静默挂起）。工作树有 3 行未提交的调试代码（必须先还原，见 §3）。**

## 1. 环境与红线

- Worktree：`C:\Users\JHJ\Desktop\finetune-platform\.worktrees\pi-convergence-d`，分支 `codex/pi-runtime-convergence-phase-d`，基线 `f2f6243`（=master HEAD，merge-base 已核实相等），初始状态干净。
- `node_modules`、`client/node_modules` 是指向主工作区的 **Junction**（`cmd /c mklink /J ...`，勿删；注意 git-bash 里带引号传 Windows 路径会产生 `\C:\...` 坏目标——第一次就踩过，已重建）。
- Python 一律 `C:/Users/JHJ/Desktop/finetune-platform/.venv/Scripts/python.exe`（共享 venv）。禁止 npm install / uv sync / 改 lockfile / 改 node_modules / merge / push / rebase / amend。
- 主工作区（master）有用户自己的未提交内容，**不要碰**。
- Task 16D 保持 **WAIVED / DEFERRED — NOT PASS**；不进 Phase E–I；不标记 16D 为 PASS。
- 红线（任务书§六）：不改 public agent.client.v2；不新增第二 transport；不恢复 SSE/DeepAgents fallback/core host/model broker；Node 不读真实 Workspace、不 spawn shell/rg/fd；不宽泛 PI007；不 regex-only 假契约；不 mock SDK public API。

## 2. 提交链（append-only，勿 amend）

| 提交 | 内容 |
|------|------|
| `6ccf052` | test(agent): freeze pi gateway boundary baseline（D0：Python 冻结测试 5 个 + Node 2 个；基线 224P/1S + Node adapters 11P） |
| `29dd790` | test(agent): freeze pi native tool factory contracts（D1：契约测试 11 个 + `docs/architecture/pi-native-tool-factory-contract.md` 事实表） |
| `3502597` | test(agent): freeze native tool name ownership（D4：只读库存 + 冻结六族映射 golden + 8 个测试） |
| `7087d17` | feat(agent): build gateway-backed native tool adapter（D2：`native-tool-definitions.ts` 窄 adapter + host 接线 + PI007 窄豁免 checker 规则 + 6 个架构测试；MIGRATED 起始为空=零行为变化） |
| `4a9edba` | feat(agent): build gateway-backed pi read definition（read 家族：协议两端 restore 校验放宽见 §4） |
| `1ac05aa` | feat(agent): build gateway-backed pi listing definitions（ls 家族） |
| `7d47d98` | feat(agent): build gateway-backed pi find definition（find 家族） |
| `0e1826b` | **消息误标为 "read definition"，实际启用 write 家族**（MIGRATED 加 "write" + write 奇偶校验测试 2 个 + product 测试审批恢复场景改 native 名）。append-only 无法改消息；下一个提交的 message 里注明此更正即可。 |

`MIGRATED_NATIVE_FAMILIES` 当前 = `["read", "ls", "find", "write"]`（`electron/pi-runtime/native-tool-definitions.ts:40`）。

## 3. 当前未提交状态（接手第一件事）

`electron/pi-runtime/coding-agent-host.ts` 被打了 **3 处 `[DBG]` console.error 调试代码**（restore 入口 / initialize 前后），来自排查 §5 的超时问题，**尚未跑出结果**。处理：

```bash
cd .worktrees/pi-convergence-d
git checkout -- electron/pi-runtime/coding-agent-host.ts   # 还原调试代码
# 或者：先 npm run build:pi-runtime && 单跑审批恢复测试看 DBG 输出，再还原
node --test --test-name-pattern "approval pause survives" electron/test/pi-coding-agent-product.test.js
```

还原后 `git status` 应干净（HEAD=0e1826b）。

## 4. 已确立的关键设计决策（接手必须知道）

1. **grep = BLOCKED BY PINNED SDK OPERATIONS SEAM**。运行时证据：即使注入自定义 GrepOperations，磁盘上的 needle 能匹配到、ops 模型里的 needle 永远匹配不到（匹配本身无条件 `ensureTool("rg",true)+spawn`）。已按任务书四节停止规则处理：不接线、保留 workspace.grep 投影、checker 已禁 `createGrepToolDefinition`（含 sdk-probe.ts）。**还欠一个专门测试提交**（建议 `test(agent): block unsafe native grep execution`，任务书§七第 8 条）。
2. **六族映射是冻结数据契约**：`electron/pi-runtime/native-tool-names.ts`（零 import 叶子模块）= 唯一事实源；`server/agent_runtime/contracts.py::NATIVE_MODEL_FACING_TOOL_NAMES`（MappingProxyType 镜像）+ `scripts/check_pi_sdk_architecture.py::FROZEN_NATIVE_TOOL_GATEWAY_NAMES` + `server/tests/test_pi_native_tool_name_ownership.py` 三方钉死；checker 校验 TS 侧逐字节一致。改映射=四处同步+版本升级。
3. **私有 v1 协议 restore 校验已两端放宽**（这是 read 迁移时发现的必要协议决策，非 public protocol）：restore_state 消息里的 toolCall name 允许 = canonical 名 **或** 冻结映射到该 canonical 的 native 名（Node `protocol.ts::requireRestoreState` + Python `contracts.py::RuntimeRestoreState.validate_pending_tool_call`）。协议奇偶校验测试（Node pi-runtime-protocol.test.js + Python test_field_deletion_parity）都单独编译 protocol.ts，**都必须连带拷贝 `native-tool-names.ts`**（两处已改，新增类似测试时记住）。
4. **exact-restore 的 toolResult.toolName 用 model-facing 名**（`coding-agent-host.ts::parseRestore` 里 `nativeModelFacingName(canonical) ?? canonical`），与历史 toolCall 名保持一致；pending_invocation.canonical_tool_name 仍是 Gateway canonical。
5. **旧 session fail-closed**（D4 策略）：`coding-agent-host.ts::assertRestorableNativeToolContract`——session_state 恢复时扫描持久化 SDK entries，出现已迁移家族的 legacy canonical toolCall 名 → 拒绝恢复（要求新建会话）。只对 session_state 恢复生效；pending-invocation 恢复（restore_state.messages）不走此检查。
6. **platformInternal 读取通道**：`PlatformToolOperations.invokeGatewayTool(name, args, signal, {platformInternal:true})` **仅对 `workspace.read_result`** 跳过投影成员检查（native read 的 result_ref 分页重组装是平台机制，不依赖 turn 投影是否列出 reader）；其余工具带 flag 也照样 `tool_not_projected`（有冻结测试）。credential/transport/cancellation 校验全部保留。
7. **native read = 2 次 Gateway 调用**（access 探针 read_file limit=1 + 内容读 offset=0/limit=100000）；result_ref 回退→ `workspace.read_result` 按 32KB 分页重组。ls 的 stat 用 glob 文件探测（root 直接判目录；每条目一个 glob 探测决定 `/` 后缀）。find 用自定义 glob（fd 分支不可达）+ 本地 ignore/limit 镜像。write/edit 写入走 whole-file `workspace.write_file`（edit 的 old/new 不做字符串匹配——Gateway read 的行尾归一化会让 old_string 匹配失败，这是有意的）。bash 见 §6 待实现要点（exposeSessionEnvironment:false、env 忽略、输出预约束防 temp file 路径泄漏、非零 exit→native throw）。
8. **Python 侧 catalog 完全未动**（tool_bridge.py 无功能性修改）：canonical 名仍 workspace.*/git.*，投影/journal/审批/recovery 语义原样；名称变化只在 Node 侧 model-facing。

## 5. 正在排查的问题（当前唯一红灯）

`electron/test/pi-coding-agent-product.test.js` 的 **"product composition: approval pause survives utility-process restart through exact restore"** 超时（~10s）。

- 现象（L890 调试输出）：worker A 完整跑通（turn.started→…→tool.invoke，审批暂停正确，无 terminal 帧）；worker B 握手后**收发了什么都没有**——boundary 在握手 150ms 后发了 grant+restore+resolve_approval+tool.result 四帧，worker B 没有产生任何后续帧（连 turn.failed/restore_failed 都没有），stderr 为空。`provider.requests` 停在 1（worker B 从未 continue）。
- 已知：worker A 用同一个 native write 定义正常 → 定义本身没问题；差异只在 restore 路径。
- 已排除：grant 相关性冲突（那会抛错并发出 restore_failed 帧）；legacy fail-closed（pending 式恢复不走该检查）；协议校验（restore_state 已用 native 'write' 名，且 worker.ts 能收到帧）。
- 怀疑方向：worker B 的 `host.restore()`→`initialize()` 在某处**无限挂起**（不抛错）——重点看 `initialize()` 里 restore 分支新增的 `createNativeToolDefinitions` await、`createPlatformSessionStore`（restoreState=undefined 的 pending 式）、`sdk.createAgentSessionFromServices` 的 customTools（native write def）组合。§3 的 DBG 补丁就是为这个加的（还没跑）。
- 注意：第一个 `waitForFrame(turn.started…)` 会误匹配 worker A 的旧 turn.started 帧（frames 全局收集），别被"已经过了这行"迷惑——真正卡的是 `provider.requests.length >= 2`。
- 时间线注意：这个测试在此前（read-only 状态）的 desktop 全量跑里是通过的；write 翻转（0e1826b）后首次出现。

## 6. 剩余工作（按序）

1. **还原/完成 §3 调试**，修好 §5 的审批恢复测试（若是产品代码缺陷→修复+回归测试；若是测试 fixture 问题→修 fixture）。
2. **edit 家族**：红→翻转 `MIGRATED` 加 "edit"→绿→独立提交 `feat(agent): build gateway-backed pi edit definition`。要点：native edit 的 diff/patch/firstChangedLine 由 SDK 拥有；writeFile 映射 whole-file workspace.write_file（实现已在 D2 写好，`createEditOperations`）；奇偶校验测试覆盖 approval/mutation ledger/abort/无匹配报错/diff 三件套。
3. **bash 家族**：同上 `feat(agent): build gateway-backed pi bash definition`。`createBashOperations` 已实现（workspace.execute 映射、timeout 1..3600 clamp、signal→'aborted'、exit_code→native throw、`preBoundBashOutput` 预约束防 SDK OutputAccumulator 写本地 temp file 泄漏绝对路径——50KB/2000 行边界，留 1KB margin）。测试必须含：非零 exit、timeout、abort、无本地 shell 证明（输出=sentinel）、approval（execute 是审批门控的）。
4. **grep 阻断测试提交**：`test(agent): block unsafe native grep execution`——防止误接原生 grep factory（checker 已有规则，补 Node 侧行为测试引用 §4.1 证据，或架构测试引用即可）。
5. **docs 提交**：`docs(agent): record phase d native tool boundary`——更新 `docs/architecture/pi-native-tool-factory-contract.md`（补迁移完成状态）+ 可选在 pi-runtime-convergence-inventory 追加 Phase D 记录；报告 Phase D = PARTIAL（grep BLOCKED）。
6. **全量门**（任务书§五）：
   - Python 13 文件强制门（曾在 read 提交时 231P/1S）；checker 标准与 --audit（曾 0 findings）。
   - `npm run build:pi-runtime`；逐个 `node --test electron/test/{pi-native-tool-factory-contract,pi-native-tool-migration,pi-coding-agent-adapters,pi-coding-agent-host,pi-coding-agent-product,pi-runtime-worker,package-policy}.test.js`；`npm run test:desktop`。
   - `cd client && npm run typecheck && npm run build`（未改前端则不必 vitest/lint）。
   - 静态：ruff/black/py_compile/tsc/`git diff --check`/`git status --short`/lockfile 未变。
7. **最终报告**：按任务书§八 23 项写全（worktree/分支/基线/HEAD、提交链与父提交、每提交文件清单、七工厂契约表、grep 证据、名称库存与策略、旧 session fail-closed、每族红→绿证据、名称映射表、operations 跨 Gateway 方式、路径/审批/ledger 证明、取消/重连/恢复证明、Node 无 fs/shell 证明、命令与计数、checker 结果、首败/flake/skip/未跑项、依赖/lockfile/协议/客户端边界、16D 状态、Phase D=PARTIAL—BLOCKED BY PINNED SDK OPERATIONS SEAM、最终 git status、确认未 merge/push/未进 E–I）。

## 7. 测试现状快照（截至交接）

- `pi-native-tool-migration.test.js`：12P（read 6 + ls 2 + find 2 + write 2）。
- host 21P、worker 10P、adapters 11P、protocol 1P、bootstrap 4P、factory-contract 11P —— 全绿。
- product 3 个测试：1 个 = §5 红灯（审批恢复超时），其余绿。
- Python 强制门（13 文件）：231P/1S（read 提交时口径）。
- **预存失败（非 Phase D 造成，已在与基线内容相同的 pi-convergence-c worktree 复现一致，报告按预存记录）**：
  - `test_pi_durable_approval.py`（19 失败，"Pi adapter facts are incomplete"——fixture 种子/环境漂移）+ `test_pi_cancellation.py`（3 失败）→ 合计 21-22，逐一对齐过基线失败清单，唯一差异（protocol parity）已修复；
  - desktop 的 `local-runtime-artifact.test.js`（GNU tar 把 `C:\` 当远程主机的已知环境问题，Phase B 交接文档也记过）。
- 若 desktop 首跑出现 no-tool turn 之类**负载型超时**：先单独重跑确认（曾有一例 full-run 超时但单跑通过，按任务书要求记录首败与最终结果）。

## 8. 快速命令（worktree 根目录）

```bash
# Python 强制门
C:/Users/JHJ/Desktop/finetune-platform/.venv/Scripts/python.exe -m pytest \
  server/tests/test_pi_sdk_architecture.py server/tests/test_pi_runtime_convergence.py \
  server/tests/test_pi_sdk_acceptance.py server/tests/test_pi_runtime_protocol.py \
  server/tests/test_pi_runtime_websocket.py server/tests/test_pi_coding_agent_host.py \
  server/tests/test_pi_no_tool_turn.py server/tests/test_pi_empty_tool_projection.py \
  server/tests/test_pi_read_only_build.py server/tests/test_pi_mutating_tools.py \
  server/tests/test_pi_managed_execute.py server/tests/test_tool_platform_gateway.py \
  server/tests/test_tool_platform_architecture.py -q

# 架构门
C:/Users/JHJ/Desktop/finetune-platform/.venv/Scripts/python.exe scripts/check_pi_sdk_architecture.py        # 及 --audit

# Node
npm run build:pi-runtime
node --test electron/test/pi-native-tool-migration.test.js     # 家族奇偶校验（每翻转一个家族先红后绿）
node --test --test-name-pattern "approval pause survives" electron/test/pi-coding-agent-product.test.js   # §5 红灯
npm run test:desktop

# 静态
C:/Users/JHJ/Desktop/finetune-platform/.venv/Scripts/python.exe -m ruff check <改动py文件>
C:/Users/JHJ/Desktop/finetune-platform/.venv/Scripts/python.exe -m black --check <改动py文件>
```

完成后停下等待独立审查；Phase D 结论按任务书：**安全完成 D1、名称策略与已证明安全的家族，如实报告 PARTIAL（grep BLOCKED BY PINNED SDK OPERATIONS SEAM），不宣称全部完成。**
