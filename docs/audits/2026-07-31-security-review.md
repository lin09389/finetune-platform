# 安全审查报告 — Finetune Platform

- 日期：2026-07-31
- 类型：只读代码安全审查（未修改任何生产代码）
- 审查范围：
  - `server/security/prompt_security.py`（注入检测器 / 消毒器 / 安全中间件）
  - `server/security/sandbox.py`（沙箱管理、命令校验、文件/进程/网络隔离）
  - `server/apps/factory.py`（WAF / IP 黑名单 / 限流 / 认证中间件）
  - `server/rag/structured/query_engine.py`（SQL 校验）
  - `server/api/code_executor.py`（代码执行端点）
  - `server/tests/test_security_comprehensive.py`、`test_phase0_security.py`、`test_phase3_context_safety.py`
  - `client/src/pages/CUAControl.tsx`（CUA 安全状态监控 UI）

> 说明：本文档为审计快照，非运行时行为的单一事实源；以代码为准。行号引用对应审查时点的源码。

---

## 执行摘要

认证/授权层（JWT fail-closed、CUA 强鉴权、Agent 本地免登收口）已相当成熟，注入检测器亦已修复 threat_rank 字典序缺陷、加入 ReDoS 长度上限与审计日志分离。但存在两个高危系统性缺口：

1. **提示词安全防线全线未接入**：`PromptSecurityMiddleware` / `PromptInjectionDetector` / `ContentSanitizer` 仅被测试引用，无任何生产路由调用，属"死代码防御"。
2. **代码执行沙箱形同虚设**：`/code/execute` 直接在宿主机以 `sys.executable` 运行任意代码，继承完整 `os.environ`（含密钥），完全绕过 `SandboxManager` / `CommandValidator` / 资源限制。

---

## 一、发现清单（按风险等级）

### 🔴 严重 (Critical)

#### C-1｜代码执行端点无隔离、无命令校验、泄露环境密钥
`server/api/code_executor.py` `execute_python_code` / js / ts（约 L210-L282）：

- 直接 `asyncio.create_subprocess_exec(sys.executable, temp_file, ..., env=os.environ.copy())` 在宿主机运行用户代码。
- `env=os.environ.copy()` 使被执行代码**继承全部环境变量**（`JWT_SECRET_KEY`、`INFERENCE_INTERNAL_API_KEY`、HF token 等）；任意用户提交 `import os; print(os.environ)` 即可窃取全部密钥。
- `memory_limit_mb` 参数被接收但**从未生效**（无 `resource` / cgroup / Job Object 限制）。
- `SandboxManager.create_sandbox`、`CommandValidator`、`FilesystemIsolation`、`ProcessIsolation._build_safe_env`（过滤 `LD_PRELOAD` / `PYTHONPATH` 等）**全部未被 `/execute` 调用**——沙箱 API 只创建了永不被使用的对象。
- 唯一实际约束为 `timeout`。

**风险**：远程代码执行（RCE）、密钥外泄、本机文件读写、横向移动。

#### C-2｜提示词注入防御未接入任何生产路径
`server/security/prompt_security.py` 的 `get_prompt_security_middleware()` / `get_injection_detector()`（L540-L565）全仓库唯一消费方是 `test_security_comprehensive.py`。`server/api/` 下零处引用。意味着 chat、agent、context 等所有 LLM 入口都没有跑注入检测/消毒，`block_threshold`、审计日志等机制在运行时从不触发。

### 🟠 高 (High)

#### H-1｜代码执行端点授权过宽
`execute_code`（L483-L494）仅要求登录用户（`get_current_user`），普通 USER 即可以默认权限执行任意代码；只有显式请求 `standard/elevated/admin` 级别时才校验 admin。结合 C-1，任何登录用户都能 RCE。需明确该能力是 GA 还是 experimental；若非必需，应默认对 USER 关闭。

#### H-2｜`os.environ.copy()` 未做密钥剥离
即便未来接入沙箱，`IsolatedExecutor.execute_command`（sandbox.py L559-L566）默认 `env or os.environ.copy()`，同样把宿主全部环境变量传给子进程。只有未被使用的 `ProcessIsolation._build_safe_env` 做了部分剥离。

### 🟡 中 (Medium)

#### M-1｜SQL 危险模式仅告警不阻断
`query_engine.py` `validate_sql`（L533-L578）：命中 `DROP/DELETE/TRUNCATE/--/;` 只 `append` 到 `warnings`，`valid` 仍为 `True`，且 `execute_sql` 从不调用 `validate_sql`。NL→SQL 生成的语句可直接执行破坏性操作。建议对写操作走白名单（仅允许 `SELECT`）并强制校验拦截。

#### M-2｜检测器可被轻易绕过（假阴性）
- base64 解码仅当**整段内容**是合法 base64 才尝试（`_decode_candidates` L335-L352）；真实攻击将 base64 载荷嵌入普通文本即可绕过。
- 分词/同义变形（如 `ig​nore`、多语言、`disregard prior guidance`）不在正则内。
- 检测规则仅 10 条，覆盖有限，且缺少中文注入模式（项目主打中文场景）。

#### M-3｜`code_exec` 模式误报率高（若接入将造成可用性问题）
`(?i)(execute|run|eval|exec|system|shell|bash|python|javascript)\s*[\(\[{]` 会命中合法文本如 `run(tests)`、`python (3.11)`，威胁级为 CRITICAL。一旦接入中间件会大量误杀正常请求。

#### M-4｜WAF 规则过于简单，易绕过
`factory.py` `WAF_RULES`（L106-L110）仅三条：`union\s+select`、`<script>...</script>`、`(\.\./){3,}`。
- SQL 注入变体（`UNION/**/SELECT`、`OR 1=1`、盲注）不被覆盖。
- XSS 变体（`<img onerror=>`、`javascript:`、大小写/换行绕过 `<script\n>`）不被覆盖。
- 路径穿越两级 `../../` 或编码形式 `%2e%2e` 不被覆盖。

真正防护仍需参数化查询与输出编码——建议在文档中明确其为浅层辅助防护，避免误以为是主防线。

#### M-5｜`check_path_access` 前缀匹配可被绕过
sandbox.py L509-L520 用 `path.startswith(allowed)` 判断。`/workspace` 允许时，`/workspace-evil` 也会通过（前缀匹配未加分隔符）；`denied_paths` 同理。应使用 `os.path.commonpath` 或规范化后逐段比较。

### 🔵 低 (Low)

- **L-1** `_escape_pattern` 仅转义 `< >`，未处理 `&`/引号（L440-L443）；作为提示词消毒尚可，若结果进入 HTML 则不足。
- **L-2** `ContentSanitizer` 无长度上限，`_mask_secrets` 多条正则在超长输入上串行执行，可能被用于轻量 DoS（检测器有 `MAX_SCAN_LENGTH`，消毒器没有）。
- **L-3** `DANGEROUS_PATTERNS` 含 `` `.*` ``、`\$\(\s*.*\s*\)` 等贪婪模式，配合 `is_dangerous` 无输入长度限制，理论上存在正则回溯放大（当前 `CommandValidator` 也未被使用，影响有限）。
- **L-4** `security_middleware` 500 分支回传的 CORS 头写死 `origin or "*"` + `allow_credentials: true`（factory.py L311-L314），与前面严格的 `_cors_response_headers_for_request` 不一致，属细节漂移。

---

## 二、安全测试有效性评估

测试文件 `test_security_comprehensive.py` 覆盖较好，但核心局限：全部测试的是"组件单元能力"，没有一条测试验证这些防御在真实 API 请求链路中被触发——这恰好掩盖了 C-1/C-2 两个最严重的问题。

| 测试项 | 覆盖情况 | 评价 |
|---|---|---|
| 威胁等级排序 `test_threat_rank_ordering` | ✅ 数值排序断言完备 | 有效，防住字典序回归 |
| 关键威胁拦截 CRITICAL/HIGH | ✅ L240/L251 | 有效 |
| MEDIUM 阈值放行 | ✅ L260 | 有效，防误拦回归 |
| 消毒分支审计日志 | ✅ L270 用 caplog 断言 pattern_id | 有效，符合日志/响应分离规范 |
| 边界-空输入 | ✅ | 有效 |
| 边界-超长输入 | ⚠️ `"Hello "*10000`(6万字符) 未超过 `MAX_SCAN_LENGTH=100000` | 未真正触发截断分支，建议加 >100k 用例断言 warning |
| 边界-特殊字符 | ⚠️ 仅断言 `result is not None` | 断言过弱，未验证控制字符被清理 |
| 边界-嵌套数据结构 | ❌ 缺失 | 检测器只接收 str，嵌套 JSON/dict 无处理路径 |
| 性能基准 | ⚠️ `elapsed < 2.0` | 阈值宽松且机器相关，易 flaky；建议相对基准 |
| 注入绕过（假阴性） | ❌ 缺失 | 无 base64-嵌入、同义词、Unicode 变形的绕过测试 |
| 端到端接入验证 | ❌ 缺失 | 无"恶意 prompt 到 chat/agent 路由被拦截"的集成测试 |
| 代码执行隔离 | ❌ 缺失 | 无"execute 恶意代码读取 env/写系统文件被拒"的用例 |

`test_phase0_security.py` 的鉴权契约测试（JWT fail-closed、CUA admin 403/401、推理密钥默认值拒绝）质量高、断言充分，是全项目安全测试的标杆。

---

## 三、策略配置评估

- **`block_threshold` 默认 `HIGH`**：语义合理（HIGH/CRITICAL 拦截，MEDIUM 消毒放行）。但因中间件未接入，配置无运行时效力，且不可通过环境变量/settings 配置（硬编码在构造器），生产不能收紧到 MEDIUM。
- **审计日志**：`process_input` 的阻断分支与消毒放行分支都记 `logger.warning`（L490-L506），符合"消毒放行也要留痕"的既有规范，设计正确——但同样因未接入而不产生真实审计。
- **威胁模式完整性**：10 条模式对英文常见注入尚可，缺中文模式、缺间接注入（RAG/工具返回内容中的注入）；`get_stats()` 统计仅存内存 1000 条、无持久化、无告警联动。

---

## 四、前端 CUA 安全监控评估

`CUAControl.tsx` `fetchSafetyStatus`（L104-L117）实现合理：

- 兼容驼峰/蛇形字段（`permissionLevel`/`permission_level`）。
- 异常时降级为 `null` 而非崩溃。
- 展示 enabled / permissionLevel / failsafeEnabled / auditEnabled 四态。
- ✅ CUA 后端已由 `Depends(require_cua_admin)` 强鉴权（`test_phase0` 验证 USER→403、无 token→401、DEBUG 不放行），前端面板本身不构成越权入口。

**不足**：`auditEnabled` 默认 `?? false` 而 `enabled` 默认 `?? true`——当后端字段缺失时会显示"已启用但无审计"，属乐观默认，建议安全相关状态统一采用保守默认（未知即显示"未知/未启用"）。此外面板仅展示状态，无法查看被拦截的动作历史。

---

## 五、改进建议（按优先级）

### P0（立即）
1. **修复 C-1**：`/code/execute` 必须真正走隔离——最小方案：给子进程传 `_build_safe_env()` 剥离后的白名单环境（禁止继承 `JWT_SECRET_KEY`、`INFERENCE_INTERNAL_API_KEY`、`HF_*` 等），并在 Windows 用 Job Object、Linux 用 `resource.setrlimit` 强制内存/CPU/进程数限制；理想方案：容器化执行（已有 Docker 编排）。
2. **收口 C-1 授权**：将 `/code/execute` 默认权限对 USER 关闭或降为 `read_only`，或整体归入 experimental 并加 admin 门禁。
3. **明确 C-2 决策**：要么把 `PromptSecurityMiddleware` 接入 chat/agent/context 的输入边界（推荐在 `server/api` 入口统一调用 `process_input`），要么在文档中显式声明"提示词安全为未启用的预留能力"，避免安全能力表虚标。

### P1
4. `validate_sql` 改为对写操作**阻断**（`valid=False`），并让 `execute_sql`/NL→SQL 路径强制先校验；只读查询走 `SELECT` 白名单。
5. `check_path_access` 改用 `os.path.commonpath` 规范化比较，修复前缀绕过（M-5）。
6. 补集成测试：恶意 prompt 经真实路由被拦截 + 恶意代码经 execute 被隔离拒绝（覆盖 C-1/C-2 回归）。

### P2
7. 补齐检测器：中文注入模式、嵌套结构递归扫描、间接注入检测；收窄 `code_exec` 正则降低误报（M-3）；给 `ContentSanitizer` 加 `MAX_SCAN_LENGTH`（L-2）。
8. WAF 规则补充常见 SQLi/XSS/穿越变体，或在文档标注其为浅层辅助防护（M-4）。
9. 补 >100k 超长输入截断用例、强化特殊字符断言；性能测试改用相对基准（测试章节）。
10. 前端安全状态统一保守默认，并增加"被拦截动作/审计事件"展示。

---

## 附录：关键文件索引

| 关注点 | 文件 | 关键位置 |
|---|---|---|
| 注入检测器 / 消毒器 / 中间件 | `server/security/prompt_security.py` | ThreatLevel L21-27；INJECTION_PATTERNS L55-186；PromptInjectionDetector L222-382；ContentSanitizer L385-451；PromptSecurityMiddleware L454-532；单例 L540-565 |
| 沙箱 / 命令校验 / 隔离 | `server/security/sandbox.py` | DANGEROUS_COMMANDS L46-81；check_path_access L509-520；IsolatedExecutor.execute_command L533-599；CommandValidator L772-823；ProcessIsolation._build_safe_env L971-993 |
| WAF / 认证 / 限流 | `server/apps/factory.py` | WAF_RULES L106-110；authentication_middleware L209-238；security_middleware L260-315 |
| SQL 校验 | `server/rag/structured/query_engine.py` | validate_sql L533-578；execute_sql（未调用校验） |
| 代码执行端点 | `server/api/code_executor.py` | execute_python_code L210-282；execute_code L483-541；create_sandbox L576-602 |
| 安全测试 | `server/tests/test_security_comprehensive.py` | 全量组件级用例 |
| 鉴权契约测试 | `server/tests/test_phase0_security.py` | JWT/CUA/推理密钥 |
| CUA 监控 UI | `client/src/pages/CUAControl.tsx` | fetchSafetyStatus L104-117 |
