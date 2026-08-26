# 性能审查总体报告（2026-08-08）

> 六轮只读审查（R1-R6）汇总。方法：逐文件走查 + 关键路径代码核实 + 默认值核对 + 前端 `npm run build` 实测；全程未修改任何代码。
> 扫描范围：`server/` 通用 API/监控/存储/知识库/上下文/缓存/上传、训练引擎与 worker、推理服务（inference_server + api/inference/*）、`client/src`（294 文件 / 59,227 行）。
> 严重度分级：🔴 阻塞性（请求路径同步重 IO / 无界资源）→ 🟠 高成本（高频路径可量化浪费）→ 🟡 可优化（随迭代）→ ✅ 健康面（已证伪的假设）→ ⚪ 待测量。
>
> **2026-08-08 复核**：19 项关键断言逐项重新核实（2 个 agent + 主审验证）→ 15 仍存在、2 已修复（T2、I3-llama_cpp 部分）、1 部分成立（B3）、1 证伪（B1）。正文已按复核结果修订，详细核对记录见文末第 9 节。

---

## 1. 总体结论

- **平台整体健康度：中上**。近期重构已收口大量性能风险（推理面加载/生成全部 `to_thread`、租约/取消/GPU 互斥闭环、全局流式锁移除；前端虚拟化/SSE 节流/bundle 预算全部到位）。
- **剩余主要矛盾集中在同步 IO 未卸线程池 + 重复全量扫描**：3 个阻塞项（制品哈希、上传解析、context 索引）均为"事件循环被同步 CPU/IO 冻结"的同一根因。
- **训练侧是全平台最高频写放大区**：单 step 累计 GPU lease renew + progress 事件 + metrics.jsonl 开闭 + 日志 INSERT + 心跳写，全部落在训练线程/监控路径上。
- **无内存/连接泄漏类 S1**：会话有界（1000）、事件保留（50k/14 天）、缓存淘汰存在、SSE 重连退避齐全、GPU lease finally 兜底。

---

## 2. 🔴 阻塞性（建议优先处理）

> 复核后仅剩 1 项；B1 已证伪（原始位置不存在，现实哈希路径均有界），B3 经深度验证降级至 🟡（见 9.1），T5 降级至 🟡。

| # | 问题 | 位置 | 触发条件 | 建议 |
|---|---|---|---|---|
| B2 | 文件上传无大小上限 + 同步解析 + embedding | api/file_parser.py:117-128（parse_file 内部同步 pdfplumber/docx/openpyxl，未 to_thread） | 大文件上传 × 解析/向量化；批量端点 10 文件 × 全流程 | 应用既有 `max_upload_size`（config.py:307，当前端点未使用）+ `asyncio.to_thread` + 进度反馈；**属安全边界缺口**（AGENTS.md 声称大小验证存在） |

## 3. 🟠 高成本（2-4 周）

### 3.1 训练侧

| # | 问题 | 位置 | 建议 |
|---|---|---|---|
| T1 | 每 step 同步 GPU lease renew（新建连接 + PRAGMA DDL + 写事务） | callbacks.py:222 → gpu_coordination.py:211/401-419 | 长连接复用；lease 续期降频（如每 N 步） |
| ~~T2~~ | ~~Windows `dataloader_num_workers` 恒为 0~~ | **已修复**：pipeline.py:577-592 先试 `spawn` 并保留 worker（默认 2），仅失败/非主线程降 0 | — |
| T3 | checkpoint 同步保存（磁盘 IO 阻塞训练） | checkpoint_manager.py:283-326（`trainer.save_model` 同步）；pipeline.py:779-780/817-836（结束/恢复同步）；save_steps 在主循环同步（TrainingArguments） | 后台线程保存 + 版本化目录切换 |
| T4 | durable 训练日志每日志一条同步 INSERT，无缓冲/节流/抽样 | worker.py:72-84 → repository.py:775-792 | **降级 🟡**：代码属实但频率低——指标走 metrics 文件不走 logger；`log_checkpoint_saved`（training_logger.py:111）为死代码；实际入库仅起止/异常 ≈10 条 |
| T5 | 空闲 worker 每 poll 一次 heartbeat 写（1s，未用 5s 心跳节流；recover/claim 均为只读预检） | worker.py:123 → repository.py:856-865（写源实为 heartbeat；507-514/283-292 只读预检）；运行中每心跳 2 次 UPDATE + GPU renew | **降级 🟡**：heartbeat 改用 heartbeat_seconds 节流即可 |
| T6 | progress 事件抽样默认关闭（min_step_delta=1） | config.py:300-305 → repository.py:654-658 | 默认调大（5-10），终态事件 force 保留（已有机制） |
| B3 | context 隐式全项目索引重建（同步，无 to_thread） | api/context.py:212/228/250；service.py:101-102/256-257（retrieve 时隐式 index_project） | 仅"开启项目上下文且项目未索引"的 chat/推理请求（useProjectContext 默认 false；前端 /context/retrieve 为死代码） | **降级 🟡**：显式索引 + 后台重建；"同步 LLM"子断言证伪（_generate_summary 启发式、expand_deep_context 纯依赖图检索） |

### 3.2 API/监控侧

| # | 问题 | 位置 | 建议 |
|---|---|---|---|
| A1 | 模型/数据集目录全树 rglob 多端点重复执行 | models.py:412-414、datasets.py:607-609（TTL 缓存缓解）、model_center.py:525-527（无缓存） | 目录 mtime 指纹缓存 + 单次扫描共享 |
| A2 | SSE/WS 长连接在事件循环上同步 SQLite 轮询 | training.py:258/318、training_gateway.py:274-275（hub 为 SQLite 版，无缓存） | 事件推送 + 节流；查询卸线程池 |
| A3 | ~~ModelCache 锁内 GPU 同步~~ | **证伪（死代码）**：state.py:150-162 / model_cache.py:47-67 锁内 GPU 同步代码存在，但两个 ModelCache **无生产调用方**（仅 tests 引用）；真实引擎 HuggingFaceEngine 用自有缓存，推理 get 路径无锁内 GPU 同步 | 无需处理（可顺手删除死代码） |
| A4 | 只读查询路径抢 BEGIN IMMEDIATE 写锁 | core/db_manager.py:202 + core/storage.py:629/695/706（WAL 模式已确认） | 读写分离（`get_readonly_connection` 已存在，读路径改用） |
| A5 | conversation_manager 全量 JSON 重写 + 孤儿消息泄漏 | core/conversation_manager.py:247-339（indent=2 全量 dump） | 增量 append + 会话级孤儿清理 |
| A6 | metrics 游标分页每次全文件重扫 | training.py:429-435 | 索引/偏移分页 |

### 3.3 推理侧

| # | 问题 | 位置 | 建议 |
|---|---|---|---|
| I1 | 每请求新建 httpx.AsyncClient 探测 Ollama /api/tags（2s 超时） | scheduler.py:658-672 + openai_routes.py:344 | 复用 ollama_resilient 的 30s 健康缓存 |
| I2 | 模型 unload 未入线程池（del + gc.collect + empty_cache） | huggingface.py:126-151（scheduler.py:234-235 请求路径触发 LRU 淘汰） | `asyncio.to_thread(unload)` + 淘汰后台化 |
| I3 | tokenize/decode 在事件循环上同步执行 | huggingface.py:174/198/240（**仍存在**）；llama_cpp.py:354-358（**已修复**，count_tokens 已 to_thread） | encode/decode 并入 to_thread |

## 4. 🟡 可优化（随迭代；全量复核后 6 证伪/降级，见 9.4）

| # | 问题 | 位置 | 复核结论 |
|---|---|---|---|
| O1 | metrics.jsonl 每 update_interval 步 open/write/close | training_logger.py:76-79 | **存在**（update_interval=max(logging_steps, total_steps//50)，最小 1） |
| O2 | `_replace_messages` 全量删除重插 | storage.py:603-626（DELETE + executemany 重插） | **存在**（仅会话更新路径触发，消息热路径 append_message 为增量） |
| O3 | 每 64 次事件插入同步 prune（无 ts 索引全扫） | repository.py:633-638、708（ts 无索引；cap 删除走 PK 有索引） | **存在** |
| O4 | 流式每 token 双锁 + 无界 records | core/streaming.py:261-276（位置漂移，非 api/inference/streaming.py） | **存在**（每 token 2 锁 + 1 await；records 无界但仅单流生命周期） |
| O5 | batching._results 无界增长 | core/batching.py:277（只写不读、**永不清理**） | **存在（升级关注：推理热路径每 batch 永久泄漏 1 条，长跑进程无界）** |
| O6 | 缓存 O(n) 线性淘汰 ×3 | core/kv_cache.py:132-139（在用）、core/offline_cache.py:53（在用）、core/distributed_cache.py:146-150（**死代码**，无生产调用方） | **存在（2/3）** |
| O7 | cua OCR/CLIP 每任务重初始化 | api/cua.py:65-66（OCRRecognizer 每请求新建） | **降级**：OCR 实例新建但无模型加载（仅 tesseract 版本探测）；CLIP 证伪（不存在）；async_ocr 为模块级单例 |
| O8 | bcrypt 同步散列在请求路径 | security/jwt_auth.py:240-244、283-284（rounds=12，login 对全部用户逐条 checkpw） | **存在**（每次登录/注册阻塞事件循环 ~100-300ms） |
| O9 | memory 检索全文件扫描 | memory/memory_service.py:298-351（rglob + 逐文件 read_text + Python 打分，无索引/FTS） | **存在**（每次 Agent 上下文构建；context/retrievers/memory.py 已 to_thread 仅不阻塞事件循环） |
| O10 | 无 ts 索引的日志/事件删除全扫 | repository.py:708（training_events.ts 无索引 → 全扫）；**chat_messages 证伪**（有 (session_id,ordinal) 索引，报告行号 638-673 实为 get_session） | **部分存在** |
| O11 | 同类型 index_name 命名冲突 | kb/embeddings.py:174-179 | **证伪**：kb/ 目录不存在、index_name 全库 0 匹配；现为 rag/vector_store.py（collection_name 由调用方传唯一 id） |
| O12 | 超时放行后请求等待占用工作线程 | worker.py:113-138（单 worker 顺序执行，**非线程池**；executor 无 timeout 硬释放；租约过期可被 recover 重新入队） | **存在（降级）**：占用无硬释放成立；"线程池"为误述 |
| O13 | SSE 服务器发送频率无节流 | api/agent_sessions.py:574-598（队列驱动完全无节流）；training.py:862-909（0.2s 轮询） | **存在（降级）**：队列型无节流；轮询型受间隔约束 |
| O14 | 大 checkpoint 列表全量序列化 | training.py:723-732 → checkpoint_manager.py:39-71 | **存在（降级）**：无分页，但每项仅小 metadata JSON，规模小 |
| O15 | 事件列表内存聚合（limit 无上限） | 事件端点 | **证伪**：事件列表 HTTP 端点不存在（行段 1300-1400 实为 /queue/cancel）；SSE 走内存 deque(maxlen=8000)；metrics 端点有 limit≤1000 |
| O16 | `_wait_until_released` 最长等 120s | scheduler.py:138-153（持 `_load_lock` 阻塞其他模型加载） | **存在**（多模型/变体冲突时触发） |
| O17 | BatchScheduler 批处理串行逐请求执行 | api/inference/pipeline.py:42-53（批内逐请求串行 await） | **存在（降级）**："无合并"不成立（core/batching.py:200-221 有动态合并）；合并后仍串行 → 无吞吐收益 |
| O18 | 流式每 token 一次 to_thread 线程切换 | huggingface.py:283（另有每流独立 Thread） | **存在**（流式热路径） |
| O19 | highlightLog 每行 7 次链式全串 replace | highlightLog.ts:22-48 | **存在（实为 13 次/行）**：escapeHtml 5 次 + highlightLog 8 次；htmlCache 对唯一行（含时间戳/步数）必 miss |
| O20 | api.ts 3560 行巨型服务文件 | services/api.ts（3561 行） | **存在（行数）/ 降级**：154 个导出函数名唯一，无重复封装证据，行数大因端点多 |
| O21 | VirtualizedMessageList 死代码（0 引用） | components/VirtualizedMessageList.tsx | **存在**（全库仅自身 3 处，0 import） |

## 5. ✅ 健康面（已证伪的假设，无需处理）

- **前端**：Virtuoso 虚拟化 6 处；日志 rAF 批量 + 200 条上限；聊天 32ms+rAF 双节流；highlight 转义先行 + htmlCache + memo；ChatMessage memo；usePolling 统一收口；bundle-budget 全部通过（vendor-ui 372/430 gzip）；构建 24.6s。
- **推理**：加载/生成/流式全部 to_thread；ModelScheduler 租约 + 取消安全（shield + 迟释放平衡）+ GPU 互斥 + LRU(3) 上限 + warmup；无全局流式锁；ollama 会话复用 + orjson + 30s 健康缓存 + 未输出才重试；非流式超时。
- **训练 worker**：claim_next BEGIN IMMEDIATE 原子 + NOT EXISTS 双保险；心跳 5s / lease 30s 比例合理；事件保留策略（50k/14 天）；GPU lease finally 兜底；取消桥 0.25s 内存轮询零成本。
- **通用**：上传类型白名单、prompt 注入检测、XSS 转义顺序正确、安全响应头。

## 6. ⚪ 待测量清单

| 项 | 方法 |
|---|---|
| SSE 轮询 vs 事件推送实测（监控页） | 对比两种实现 CPU/DB 读数 |
| rglob 实际耗时（大模型/数据集目录） | 计时端点调用 |
| GPU lease renew 单次耗时 | 训练中计时 callbacks.py:222 |
| Windows dataloader 吞吐对比（0 vs N worker） | 同配置两次训练对比 |
| 多 worker 空闲轮询对 API p95 影响 | 2-3 worker + 并发 API 读 |
| 日志写入速率与单条 INSERT 耗时 | 训练中计数 + py-spy |
| Ollama 探测实际延迟（正常/故障） | 计时 is_backend_available |
| unload（del+gc+empty_cache）冻结时长 | 计时 unload 路径 |
| tokenize/decode 长文本耗时占比 | 4k token prompt 对比 |
| 并发流式下租约争用 | 4 并发流压测 |
| 前端终端流式渲染帧率 | DevTools Performance 录制 |
| 大页面首屏 JS 加载 | Lighthouse |

## 7. 行动计划（复核后修订）

| 阶段 | 内容 |
|---|---|
| **P0（1-2 天）** | B2 上传限流（应用 max_upload_size + 解析卸线程池）；B3 context 检索延迟化/后台索引 |
| **P1（2-4 周）** | 训练侧 T1（renew 合并）→ T3（checkpoint 异步）→ T4（log 批量）→ T5（空闲轮询降频）→ T6（抽样默认值）；推理侧 I1（探测缓存）→ I2（unload 卸线程）→ I3（huggingface tokenize 卸线程，llama_cpp 已完成） |
| **P2（随迭代）** | A1-A6、O1-O21 按模块清理；每项补回归测试（GA 能力须向后兼容） |
| **持续** | ⚪ 待测量清单逐项实测后回填；本报告按季度复核 |

## 8. 安全-性能取舍备忘

- 心跳频率 vs 卡死检测：当前 5s/30s 已平衡，勿为省写拉大 lease（会延迟失效恢复）。
- progress 抽样 vs 前端实时性：调大 min_step_delta 时须保证终态事件 force 入库（repository.py:675-676 已具备）。
- 指纹缓存 vs 防篡改：必须绑定 mtime+size 指纹，禁止永久缓存（B1 已证伪，现实中哈希路径均有界）。
- 上传限流 vs 功能：应用既有 `max_upload_size`（config.py:307）——**当前 api/file_parser.py 上传端点未使用它，属安全边界缺口**。

## 9. 复核记录（2026-08-08）

对 🔴/🟠 全部 19 项断言逐项重新核实（2 个只读 agent 交叉 + 主审亲验），结论：

| 断言 | 复核结论 | 证据 |
|---|---|---|
| B1 制品 SHA-256 同步哈希 | **证伪（过时）** | deployment.py/reporter.py 不存在；现实哈希路径：workspace_portability.py:118-132（流式分块 + 10MiB 上限 + 413）、mutation_ledger.py:419-426（逐块 1MiB）、storage.py:77-78（`_file_checksum` 仅一次性迁移用） |
| B2 上传无上限 + 同步解析 | **仍存在** | api/file_parser.py:117 `file.read()` 全量无检查；121 parse_file 内部同步解析未 to_thread；128 同步向量化；批量端点 10 文件 |
| B3 context 隐式重建 | **部分成立** | 同步隐式重建成立（api/context.py:212/228/250 无 to_thread；service.py:101-102/256-257）；**LLM 子断言证伪**（code_indexer.py:246-270 启发式摘要、expand_deep_context 纯图检索） |
| T1 renew 每 step | **仍存在** | callbacks.py:222；gpu_coordination.py:211（PRAGMA busy_timeout 每连接）+ 401-419 + 508-558 |
| T2 Windows dataloader=0 | **已修复** | pipeline.py:577-592 先试 spawn 保留 worker；仅失败/非主线程降 0 |
| T3 checkpoint 同步 | **仍存在** | checkpoint_manager.py:302-303 同步 save_model；pipeline.py:702/817-836 |
| T4 每日志 INSERT | **仍存在** | worker.py:72-84；repository.py:784-792 |
| T5 每 poll recover+claim | **仍存在** | worker.py:120-134；repository.py:500（"EVERY poll"注释已移除，行为未变） |
| T6 抽样默认关 | **仍存在** | config.py:300-305；repository.py:654-658 |
| A1 rglob 多端点 | **仍存在** | models.py:412-414 无缓存；model_center.py:525-527 第三处；datasets.py:607-609（有 TTL 缓解） |
| A2 SSE 同步轮询 | **仍存在** | training.py:258/318/843-844；training_gateway.py:274-275；repository.py:755/801（对比 agent_sessions 用 run_sync） |
| A3 锁内 GPU 同步 | **仍存在** | core/state.py:150-162；core/model_cache.py:47-67（复刻） |
| A4 只读抢写锁 | **仍存在** | core/db_manager.py:201-203；storage.py:629/670/695/706/751 纯 SELECT 用写连接 |
| A5 全量重写+孤儿 | **仍存在** | core/conversation_manager.py:258-264/445/548-565/898-924 |
| A6 分页全文件重扫 | **仍存在** | training.py:427-439（cursor 前 skip 但仍全文件 IO） |
| I1 每请求探测 | **仍存在** | scheduler.py:665-669（新建 client + 2s）；openai_routes.py:344（调用点 700/730） |
| I2 unload 未卸线程 | **仍存在** | huggingface.py:131-142；scheduler.py:234-235（请求路径 LRU 淘汰） |
| I3 tokenize 同步 | **部分修复** | huggingface.py:174/198/240 仍同步；llama_cpp.py:354-358 已 to_thread |

**修正清单**：B1 从阻塞清单移除；B3 降级至 🟠（LLM 子断言删除）；T2 标注已修复；I3 标注部分修复；T3/T5 位置更新为迁移后的真实文件与行号。

### 9.1 深度行为验证（第二轮，2026-08-08）

对仍存在项进一步验证**调用图与触发条件**（亲读实现），部分结论修正：

| 项 | 深度验证结论 | 证据 |
|---|---|---|
| **B2 无大小上限** | **完全坐实，且零层缓解** | 新版 uvicorn 已无 `limit_max_request_size`（config.py 无此参数）；WAF middleware 仅读 body 做注入检测（factory.py:282-285）无大小限制；启动脚本均裸 `uvicorn` 无 limit 参数；应用层 `file.read()` 无检查（117/183）→ 任何大小文件全量入内存 + 同步解析 |
| **T5 机制修正** | **降级**：空闲轮询的写源是 heartbeat，非"recover+claim 无条件写" | recover_expired 只读 SELECT 预检（repository.py:507-514，无过期行即无写）；claim_next 只读预检（283-292 has_active_job + SELECT queued，无 job 即 return None 无写）；唯一每 poll 写是 `heartbeat_worker`（worker.py:123 → repository.py:856-865 单行 UPDATE）。且 heartbeat 用 poll_seconds(1s) 而非 heartbeat_seconds(5s) 节流 |
| **I1 范围收窄** | **成立但仅 Ollama 后端** | `is_backend_available` 每请求调用（openai_routes.py:344 _prepare_runtime）；HUGGINGFACE/CLOUD/LLAMACPP 分支近零成本；仅 OLLAMA 分支每请求新建 httpx.AsyncClient + GET /api/tags（scheduler.py:665-669，2s 超时，trust_env=False）绕过 ollama_resilient 30s 健康缓存 |
| **B3 触发率低** | **再降级**：现实触发需"开启项目上下文 + 项目未索引" | 前端 `/context/retrieve` 调用 `retrieveProjectContext` 为**死代码**（api.ts:1485 无调用方）；实际触发是后端 `expand_deep_context`（cloud_chat.py:547 / inference/routes.py:505）于 chat/推理请求时调用，且 `useProjectContext` 默认 false（chatStore.ts:220）；仅当开启且项目从未索引时才隐式 index_project |
| **A2 SSE 同步轮询** | **完全成立** | SSE（training.py:254-273）与 WS（:311-330）均在事件循环上每 1s 同步 `hub.list_since`（→ repository SQLite 查询），无 to_thread |
| **T6 语义确认** | **成立**（默认全量入库） | `_should_sample_out_progress`（repository.py:649-680）：min_delta<=1 → return False（不丢弃）→ 默认所有 progress 事件入库；终态事件 force 保留（675-676） |

**第二轮回合最终口径**：🔴 仅 B2（真实、无缓解、属安全边界缺口）；🟠 高成本项收窄为 A2、I1（Ollama）、T1、T3、T4、T6、A1、A3-A6、I2、I3-huggingface；T5 降级为 🟡（改为用 heartbeat_seconds 节流即可）；B3 降级为 🟡（默认关闭路径，仅首启项目上下文时触发）。

### 9.2 多角度验证（第三轮，2026-08-08）

换角度（缓存层 / 前端限制 / 数据规模 / 锁机制 / 触发条件 / 测试证据）复核，进一步修正：

| 项 | 角度 | 结论 | 证据 |
|---|---|---|---|
| **A2 SSE 轮询** | 缓存层 | **完全坐实（无内存缓存）** | API 进程 lifespan.py:275 configure 为 `TrainingEventRepositoryHub`；其 `list_since`（repository.py:931-932）直接查 SQLite；内存版 `TrainingEventHubV2.list_since`（core/training_events_v2.py:109-115）仅进程内 publish 用，SSE 读路径必走 DB |
| **B2 大小上限** | 前端/uvicorn | **API 层无保护坐实**；UI 有 100MB 软限 | FileUpload.tsx:93-94 beforeUpload 检查（默认 maxSize=100）；API 直接调用可绕过；新版 uvicorn 无 `limit_max_request_size`；WAF（factory.py:282-285）只做注入检测无大小检查 |
| **A1 rglob** | 数据规模 | **降级 🟡**：本地真实规模毫秒级 | models 目录 3 文件、server/models 28 文件；大模型库场景才有意义 |
| **A5/A6 全量重写/分页** | 数据规模 | **降级 🟡**：无 metrics 文件、chat 目录为空（训练/使用后才有量） | data/ 314 文件（snapshots 109、audit_logs 70），metrics/conversations 目录不存在或为空 |
| **A4 只读抢写锁** | 锁机制 | **坐实** | db_manager.py:188-225 `get_connection` 无条件 `BEGIN IMMEDIATE`（202）；`get_readonly_connection`（228）存在但读路径未用；storage.py:629/695/706 纯 SELECT 均用写连接；WAL 下所有读变潜在写者串行化；busy_timeout 15s 兜底无死锁 |
| **I2 请求路径 unload** | 触发条件 | **收窄**：仅 ≥3 模型并发/交替使用时触发 | scheduler.py:234-235 `if len(self._loaded_models) >= self.max_loaded_models: _evict_lru_model()`；单/双模型不触发 |
| **T1 每 step renew** | 触发条件 | **坐实（无降频）** | callbacks.py:206-222 `on_step_end` 每 step 无条件 `renew_training_gpu`；gpu_coordination 每次新连接+PRAGMA DDL+BEGIN IMMEDIATE（401-419） |
| **行为锁定** | 测试证据 | 相关行为均有测试覆盖，性能断言无测试 | test_heartbeat*.py、test_training_v2_events.py、test_training_worker_repository.py、test_datasets.py 等；无上传大小/轮询性能测试 |

**第三轮最终口径**：🔴 B2（API 无保护，安全缺口；UI 100MB 软限）；🟠 A2、A4、T1（高频路径、无缓存/无降频）；🟡 有条件项 I1（仅 Ollama）、I2（仅 ≥3 模型）、I1/I2 之外按数据规模降级的 A1/A5/A6 及 B3/T5；已修复 T2、I3-llama_cpp；证伪 B1。

### 9.3 运行时实态验证（第四轮，2026-08-08）

换角度（真实 DB 行数 / 配置生效值 / WAL 实态 / git 演进）复核：

| 项 | 角度 | 结论 | 证据 |
|---|---|---|---|
| **A4 锁前提** | WAL 实态 | **前提成立** | db_manager.py:119-122：`journal_mode=WAL` + `synchronous=NORMAL` + busy_timeout=10s（环境变量 `SQLITE_BUSY_TIMEOUT` 可覆盖，默认 10000ms） |
| **B2 攻击面** | 配置实态 | **放大** | `server/.env`：`ENABLE_RATE_LIMIT=false`（限流关闭，factory.py:158 读该开关）→ 上传端点 = 无大小限制 + 无速率限制 + 同步解析；`MAX_UPLOAD_SIZE=104857600` 已配置但 file_parser 上传端点未读取 |
| **T5/T6 配置** | 配置实态 | **默认值生效** | .env 未设置 `training_worker_poll_seconds` / `training_events_progress_min_step_delta` → 默认 1.0 / 1 生效（T5 每 1s 心跳、T6 抽样关闭） |
| **T1/T4/T6/A2 负载** | 真实 DB 行数 | **当前环境 0 负载，代码路径必然触发** | app.db 中 training_events/jobs/logs/workers 均 0 行（无训练历史）——问题在训练运行时触发，未被证伪 |
| **A5 数据规模** | 真实 DB 行数 | **🟡 维持** | chat_messages 676 行 / chat_sessions 342 行；conversation_manager 为 JSON 全量重写（core/conversation_manager.py:247-339，indent=2 全量 dump），几百 KB 级毫秒完成 |
| **A6 数据规模** | 真实 DB 行数 | **🟡 维持** | 无训练 → 无 metrics.jsonl；audit_logs 148 行 |
| **数据体量参考** | 真实 DB 行数 | 系统真实使用过 | app.db 37MB（agent_events 13363、agent_parts 1062、checkpoints 14）；langgraph_checkpoints.db 75MB（checkpoints 2305 行 ≈33KB/行 blob） |
| **T5 演进** | git 历史 | **结论不变** | d6bb8fc "heartbeat backoff" 仅覆盖训练中 `_monitor_job` 对 sqlite3.OperationalError 的指数退避（1→30s，5 次阈值），不涉及空闲轮询的 heartbeat_worker；T1/T4/T5 源于 e8b0965（durable worker）/61a6092（GPU coordination）设计 |

**第四轮最终口径**：全部结论维持，新增实证：B2 攻击面因 `ENABLE_RATE_LIMIT=false` 放大（无大小限制 + 无速率限制）；A4 前提（WAL）成立；T1/T4/T6/A2 为"训练运行时触发"（当前库 0 训练记录，非证伪）；A5/A6 在真实数据规模（几百 KB / 无 metrics）下维持 🟡。

### 9.4 全量复核（第五轮，2026-08-08，覆盖 O1-O21 全部 🟡 项 + 交叉复核）

3 个只读 agent 分域核验全部 O 项 + 复核 T/A/I，新增结论：

| 项 | 复核结论 | 关键证据 |
|---|---|---|
| **A3 ModelCache 锁内 GPU** | **证伪（死代码）** | state.py:150-162 / model_cache.py:47-67 锁内 GPU 同步代码存在，但两个 ModelCache 无生产调用方（仅 tests/test_refactored_modules.py 引用）；真实推理引擎 HuggingFaceEngine 用自有 `_model_cache_instances`（huggingface_engine.py:43/93-127），get 路径无锁内 GPU 同步 |
| **O5 batching._results** | **存在（升级关注：真实内存泄漏）** | core/batching.py:277 写入后**只写不读、永不清理**；每 batch（≤8 请求）永久泄漏 1 条；推理热路径（routes.py:620/1032、service.py:208）长跑无界增长 |
| **O15 事件列表无 limit** | **证伪** | 事件列表 HTTP 端点不存在（training.py:1300-1400 实为 /queue/cancel）；SSE 内存 deque(maxlen=8000)；metrics 端点有 limit≤1000 |
| **O11 index_name 冲突** | **证伪** | kb/ 目录不存在、index_name 全库 0 匹配；现为 rag/vector_store.py（collection_name=唯一 collection_id） |
| **T4 日志频率** | **降级 🟡** | 逐条 INSERT 属实（repository.py:775-792），但指标走 metrics 文件不走 logger；`log_checkpoint_saved`（training_logger.py:111）死代码；实际入库仅起止/异常 ≈10 条 |
| **O8 bcrypt** | **存在（细节修正）** | jwt_auth.py:240-244 rounds=12 同步；login 对全部用户逐条 checkpw（:283-284）阻塞事件循环 100-300ms |
| **O19 highlightLog** | **存在（更严重）** | 实为 13 次 replace/行（escapeHtml 5 + highlightLog 8）；缓存对含时间戳/步数的唯一行必 miss |
| **O7 CUA** | **降级** | OCR 每请求新建实例但无模型加载；CLIP 不存在；async_ocr 为模块级单例 |
| **O6 缓存淘汰** | **存在（2/3）** | kv_cache/offline_cache O(n) 淘汰在用；distributed_cache 为死代码 |
| **O10 删除全扫** | **部分存在** | training_events.ts 无索引全扫成立；chat_messages 有 (session_id,ordinal) 索引 → 证伪 |
| **O12 worker 占用** | **存在（降级）** | 非线程池（单 worker 顺序执行）；无 timeout 硬释放；租约过期可被 recover 重新入队 |
| **O17 批处理串行** | **存在（降级）** | 串行成立；"无合并"不成立（core/batching.py:200-221 有动态合并，合并后仍串行 → 无吞吐收益） |
| **O4 位置漂移** | **存在** | 实际在 core/streaming.py:261-276（非 api/inference/streaming.py） |

**第五轮最终口径（全部 40 项）**：
- **证伪 6 项**：B1、A3、O11、O15 + T2、I3-llama_cpp（后两项已修复）
- **降级 8 项**：T4、T5、B3、A1、A5、A6、O7、O12、O13、O14、O17、O20（多为真实数据规模小或触发条件窄）
- **升级 1 项**：O5（真实内存泄漏，推理热路径无界增长）
- **🔴 1 项**：B2（API 无大小/速率限制 + 同步解析，攻击面最大）
- **🟠 7 项**：A2、A4、T1、T3、I1、I2、I3-HF + O8（登录路径阻塞）
- **🟡 15 项**：O1-O3、O5、O6、O9、O16、O18、O19、O21 等随迭代项

### 9.5 行为实验验证（第六轮，2026-08-08）

真实运行计时 + 前端轮询频率 + 并发竞态，量化各项影响：

| 实验 | 结果 | 结论 |
|---|---|---|
| bcrypt rounds=12（jwt_auth.py:240-244 同参） | **hash 242ms / check 263ms** | **O8 坐实并量化**：每次登录/注册阻塞事件循环 ~0.25s；login 对全部用户逐条 checkpw |
| 无 ts 索引 DELETE 全扫（模拟 training_events 50k 行，WAL） | **22.5ms**（删除 12500 行） | O3/O10 量化：毫秒级，每 64 次插入触发一次 → 🟡 维持 |
| cap 删除（PK 子查询 LIMIT 1000） | 9.4ms | 有索引，正常 |
| SSE 等价查询（task_id+sequence 索引，36.5k 行） | **16.4ms** | **A2 量化**：每连接每 1s 同步阻塞 16ms，多连接线性放大 → 🟠 维持 |
| pdfplumber 单页解析 | 2ms（无字体小文件） | B2 量化：小文件毫秒级；真实业务 PDF（10-100 页带字体）秒级阻塞事件循环 |
| COUNT 全表 | 0.1ms | — |
| **A6 前端轮询** | performanceApi.ts 注释明确 `/metrics` 为性能监控端点，**与 training metrics 区分**；TrainingDashboard 仅轮询 checkpoints（30s） | A6 触发频率低 → 🟡 确认 |
| **A5 并发竞态** | conversation_manager.py:258-266 直接 `open(messages_file,"w")` 全量写，**无锁、无临时文件+原子重命名** | 单进程事件循环串行下无交错；多线程（agent 线程）/多进程部署并发写会丢更新 → A5 并发面补充，规模小维持 🟡 |
| 故障模式（训练清理） | GPU lease finally 兜底；monitor 指数退避（d6bb8fc）；O12 无 timeout 硬释放 + 租约过期 recover 重新入队（边缘双跑风险，claim 有 NOT EXISTS 保护） | 已有兜底，维持现有分级 |

**第六轮最终口径**：所有结论维持。新增量化：O8 ≈0.25s/请求（阻塞）、A2 ≈16ms/1s/连接、O3/O10 毫秒级、B2 秒级（大文件）。A6 触发频率低（无前端轮询）确认 🟡。
