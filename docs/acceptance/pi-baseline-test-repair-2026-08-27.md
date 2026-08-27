# Pi 基线测试修复事实报告（2026-08-27）

## 范围与基线

- worktree：`C:\Users\JHJ\Desktop\finetune-platform\.worktrees\pi-baseline-test-repair`
- branch：`codex/pi-baseline-test-repair`
- base：`c4b684bbfd3bccedc9833720cb82f7faba1a812b`
- Python：`C:\Users\JHJ\Desktop\finetune-platform\.venv\Scripts\python.exe`（Python 3.11.14）
- 依赖、Node、真实凭据和网络均未安装、升级或访问。

## 原样红灯证据

基于未修改的上述 base，运行：

```powershell
python -m pytest server/tests/test_pi_durable_approval.py `
  server/tests/test_pi_cancellation.py `
  server/tests/test_pi_followup_queue.py -q --tb=short -rs
```

结果为 **25 collected / 22 failed / 3 passed**（11.54 秒）：

| 文件 | 红灯数 | 原因 | 生产链路位置 |
| --- | ---: | --- | --- |
| `test_pi_durable_approval.py` | 18 | session metadata 没有 `pi_adapter_facts` | `PiRuntimeProvider.start_turn` → `_adapter_markers` → `PiRuntimeSelectionError: Pi adapter facts are incomplete` |
| `test_pi_cancellation.py` | 3 | 复用的 steering `_runtime` 未获得其模块内 autouse fixture，缺模拟 cloud-provider grant | `start_turn` → `_assemble_model_grant` → `PiRuntimeSelectionError: Pi model provider credentials are not configured` |
| `test_pi_followup_queue.py` | 1 | 同上 | 同上 |

## 修复内容

只修改测试装配和协议预期，未修改生产代码：

1. 三个受影响测试模块各自显式安装同一合法的 `_FakeCloudProviderRepository` patch。该 fake 使用固定的非敏感测试字符串、loopback 无服务地址和 OpenAI interface，仅用于 session-scoped native model grant，不读取真实 key、不访问网络。
2. `test_pi_durable_approval.py` 的 session metadata 增加完整的 `platform.model.v1`、workspace、approval 和 `platform.resource-manifest.v1` adapter facts，且不包含凭据字段。
3. durable approval harness 按 native provider 当前协议消费并断言 `model.grant` → `runtime.start_turn`；重启恢复断言 `model.grant` → `runtime.restore` → `runtime.resolve_approval` → `tool.result`，没有吞掉或放宽任何断言。
4. 对这三份受限测试文件执行 Black 机械格式化；无业务重构。

## 业务意图与断言保留

- durable approval 的 18 个红灯全部保留：每个 UnitOfWork 写入点的回滚、审批决定与 dispatchability 回滚、批准写入恰好一次、拒绝不 dispatch、HTTP approval 先持久化后后台执行、陈旧冲突拒绝、受管 execute 恰好一次、worker 丢失后的 `unknown_mutation_outcome`/`needs_manual_review`、重启恢复顺序，以及已提交审批不重放未知 mutation。
- cancellation 的 3 个原红灯全部保留：queue/approval/part/invocation 的原子失效、pending 与 running invocation 的不同终态、重复取消不追加 journal 且不复活终态、事务失败整体回滚。
- follow-up 的 1 个原红灯全部保留：`kind=followup`、accepted/consumed 状态、worker ACK、`queue.consumed` 恰好一次；同文件的 inactive/non-Build fail-closed 用例也继续运行。

## 修复后验证

### 直接套件

```powershell
python -m pytest server/tests/test_pi_durable_approval.py `
  server/tests/test_pi_cancellation.py `
  server/tests/test_pi_followup_queue.py -q --tb=short -rs
```

结果：**25 passed / 0 failed**（13.41 秒）。

### Pi/runtime/Phase F 广域套件

按仓库要求先以 `rg --files server/tests -g 'test_pi_*.py'` 发现 **33 个** Pi 测试文件，再运行这些文件以及 runtime repository、runtime UnitOfWork、memory service、context retrieval、DeepAgents consumer boundary 五个相邻套件。

结果：**459 collected / 456 passed / 3 skipped / 0 failed**（65.43 秒）。

环境性 skip（均未通过改测试、安装依赖或调整门禁处理）：

- `test_pi_runtime_protocol.py:910`：worktree 缺 `client/node_modules/typescript/lib/tsc.js`，需要专用 Pi parity job。
- `test_pi_resource_manifest.py:337`：当前 Windows 文件系统不暴露 executable mode bits。
- `test_pi_memory_admission.py:294`：需要 Node 与 `npm run build:pi-runtime` 的桌面验收环境。

最终广域运行只报告 1 条既有 Pydantic `UserWarning`（`WorkspaceManifestV1.schema` shadowing parent `PortableModel`），没有失败。一次较早的同套件运行还出现过 transient `PytestUnraisableExceptionWarning`（recovery timeout coroutine 在 event loop teardown）；最终复跑未再出现，未改变通过/skip 计数。

### 架构、格式与语法

- `python scripts/check_pi_sdk_architecture.py`：exit 0，0 blocking、0 expected residual、无 stale。
- `python scripts/check_pi_sdk_architecture.py --audit`：exit 0，0 blocking、0 expected residual、无 stale。
- Ruff（三个改动测试文件）：exit 0。
- Black `--check`（三个改动测试文件）：exit 0，均 unchanged。
- `python -m py_compile`（三个改动测试文件）：exit 0。
- `git diff --check`：exit 0。

## 边界与交付状态

当前 diff 仅包含三个允许的测试文件和本事实报告；没有生产代码、CI、协议/golden、Electron、前端、依赖或 lockfile 修改。没有合并、推送、amend、rebase 或删除分支。提交后应以 `git status --short --branch` 确认本 worktree clean，并以 `git rev-parse HEAD` 记录交付提交。
