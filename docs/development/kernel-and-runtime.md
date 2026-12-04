# 微内核与运行时原理解析（`harness/kernel/`）

`harness/kernel/` 是整个 Prine 的心脏，负责状态持久化、Turn 循环调度、上下文拼装、工具执行编排以及与各类大模型的协议通信。理解本节后，你可以安全地调试任何运行时问题或扩展底层能力。

---

## 1. 门面协调器：`PrineHarness`（`harness/kernel/harness.py`）

`PrineHarness` 是所有外部调用方（FastAPI、CLI、Evaluation、Subagents）交互的唯一公共入口。它持有并编排以下子系统：

- `store: RuntimeStore`（SQLite WAL 存储）与 `event_bus: EventBus`（内存发布/订阅总线）
- `blobs: BlobStore`（SHA-256 文件对象库）
- `registry: ExtensionRegistry`（扩展、工具、Hook、Prompt Section 注册中心）
- `gateway: ModelGateway`（当前生效的大模型网关，支持运行时热替换）
- `loop_driver: LoopDriver`（默认为 `StandardLoopDriver`）
- `context_builder: ContextBuilder` & `compaction: CompactionManager`
- `tool_runtime: ToolRuntime`

### 关键并发与生命周期机制

1. **代际栅栏（`ExecutionFence`）**：每次为会话启动后台执行任务时，会递增 `conversations.generation` 并签发 `ExecutionFence(conversation_id, generation, cancel_event)`。当 `abort()` 触发或旧任务迟到写回时，任何过期的 generation 都会被静默拦截，防止僵尸协程污染状态。
2. **启动崩溃恢复（Crash-Tail Reconcile）**：`await harness.open()` 启动时会扫描数据库中残留为 `status='running'` 的会话（通常因进程异常退出导致）以及未闭环的 `external_operations`，将其安全重置为 `idle` 并把未完成外部操作标记为 `outcome_unknown`，避免重启后盲目重放有副作用的命令。
3. **内置内核扩展（`_KernelBuiltinExtension`）**：`open()` 时自动注册内核自带工具（`read_evidence`、`tool_search`）以及两段静态 Prompt：`kernel.soul`（读取 `soul.md`）与 `kernel.core_rules`。
4. **运行时模型热切换（`update_model_settings`）**：支持在不重启服务的前提下动态重建 `ModelGateway`、同步更新 `CompactionManager.gateway` 与 `MemoryExtension.gateway`；支持纯内存临时 `api_key` 覆写（绝不写入 `config.yaml`）。

---

## 2. 持久化存储与事件总线：`RuntimeStore`（`harness/kernel/store.py`）

底层使用单个 SQLite 文件（默认 `.prine/runtime.sqlite`），开启 `PRAGMA journal_mode = WAL`、`PRAGMA foreign_keys = ON`、`PRAGMA busy_timeout = 5000`，所有写操作通过异步锁串行化到后台线程池，避免阻塞 asyncio 事件循环。

### 6 张核心数据表

| 表名 | 主键 / 唯一约束 | 作用说明 |
|---|---|---|
| `conversations` | `conversation_id` | 会话元数据：`title`、`status`（`idle`/`running`/`waiting`/`failed`）、`generation`、`parent_id`（子代理父会话）、`provider_session_id` |
| `entries` | `seq` (自增), `entry_id` (UUIDv7) | 按 `seq` 严格有序的不可变追加日志；通过 `model_visible`（`1`/`0`）区分模型轨迹与系统治理事件；携带 `turn_id` 与 `parent_tool_call_id` 因果链 |
| `documents` | `(conversation_id, kind)` | 会话级状态文档（带乐观版本号 `version`），内置 4 类文档：`prine.agent`（cwd、活跃延迟工具、scope_policy）、`prine.inbox`（steer/follow_up 队列）、`prine.live`、`prine.usage`（四维 Token 汇总与 KV Cache 命中率） |
| `submissions` | `submission_id`, `UNIQUE(conversation_id, request_id)` | 提交幂等表，防止网络重试导致同一条用户消息被重复执行 |
| `waits` | `wait_id` | 持久化挂起请求（`approval`、`clarification`、`external_reconcile`），含 `payload_json` 与人工 `resolution_json` |
| `external_operations` | `operation_id` | 外部副作用操作台账（如非只读 `exec_bash`），用于崩溃后区分“确定未执行”与 `outcome_unknown` |

### `EventBus` 溢流保护
`EventBus` 为每个订阅者维护有界队列（默认 `max_queue_size=128`）。当慢消费者队列满时，总线会放入 `None` 哨兵触发 `snapshot_required` 信号，通知 SSE 层重新下发全量快照，防止内存无限增长。

---

## 3. 内容寻址外置存储：`BlobStore` 与 `$ref` 协议（`harness/kernel/blobs.py`、`tool_runtime.py`）

当工具返回的 `model_output` 字符数超过 `runtime.tool_output_inline_chars`（默认 `8000`）时：

1. `ToolRuntime._maybe_offload_output()` 自动将完整原文按 SHA-256 存入 `.prine/blobs/`，生成短引用 ID（如 `$ref:a1b2c3d4e5f6`），并在当前会话的 `prine.agent` / 引用索引中登记归属权。
2. 写入轨迹的 `model_output` 仅保留截断预览 + `$ref:<id>` 指针，避免单次大文件读取瞬间打爆上下文窗口。
3. **自动解引与跨会话隔离**：
   - 模型后续可通过内置工具 `read_evidence(ref_id, offset, limit)` 分页回读任意片段；
   - 或直接把 `$ref:<id>`（或 `content_ref` 字段）传给下游工具，由 `ToolRuntime._dereference_args()` 自动校验“该 `$ref` 是否属于当前 `conversation_id`”并注入原文；跨会话访问返回 `REF_ACCESS_DENIED`。
   - **重要工程细节**：OpenAI Responses API 严格工具 Schema 常为可选字段传入空字符串 `content_ref: ""`，`_dereference_args()` 会显式忽略空/纯空白的 `content_ref`，避免误报 `REF_ACCESS_DENIED`。

---

## 4. 主循环与双看门狗：`StandardLoopDriver`（`harness/kernel/loop.py`）

每次唤醒会话后，`StandardLoopDriver.run_turn()` 执行标准 Agent Loop：

1. **提取输入与排空 Inbox**：从 `prine.inbox` 检查实时引导消息（`steer`）或排队消息（`follow_up`）。
2. **轮前准备**：触发扩展 Hook `prepare_request`，检查上下文水位是否超过 `compaction.blocking_tokens`（超过则同步执行区域压缩；超过 `background_tokens` 则后台异步压缩）。
3. **上下文拼装与流式模型调用**：调用 `ContextBuilder.build_request_view()`，通过 `ModelGateway.stream_turn()` 实时转发 `thinking_delta` / `text_delta`。
4. **三类看门狗守护**：
   - **TTFT Timeout（`watchdog.ttft_timeout_s`，默认 120s）**：容忍深度推理模型较长的首字延迟；
   - **Stream Idle Timeout（`watchdog.stream_idle_timeout_s`，默认 45s）**：流式输出开始后若长时间无增量字节则超时中止；
   - **Stagnation Breaker（`watchdog.max_identical_error_repeats`，默认 3 次）**：连续 3 次相同工具+参数哈希报相同错误码时强制熔断，记录 `watchdog` 事件并返回 `STAGNATION_BLOCKED`，防止无限无效重试烧光 Token。
5. **批量工具调度（`ToolRuntime.execute_batch`）**：
   - 同一批 `tool_calls` 中，标记 `execution_mode="parallel"` 的只读工具（如 `list_files`、`read_file`、`search_in_files`）并发执行；
   - 标记 `execution_mode="sequential"` 的写/副作用工具按顺序串行执行，任一工具触发 `BeforeToolDecision(action="wait")` 时立即挂起整个 Turn，并将未执行调用保留等待恢复。
6. **四维 Usage 统计与 KV Cache 计算**：每轮记录 `input_uncached`、`input_cache_read`、`input_cache_write`、`output_tokens`、`reasoning_tokens`，实时计算 `kv_cache_hit_ratio = input_cache_read / total_input` 并持久化至 `prine.usage`。
7. **轮后收尾**：触发 `on_yield`（可选继续校验）与 `finish_turn`（如异步离锁记忆蒸馏）。

---

## 5. 上下文构建与区域边界压缩（`harness/kernel/context.py`）

### Static Frame vs Volatile Tail
`ContextBuilder` 将请求严格划分为三段：
1. **Static Frame**：所有 `stability="static"` 的 `PromptSection` 按 `order` 排序拼接（灵魂设定 + 运行规则 + Workspace 目录说明 + Skills 目录 + 延迟工具提示），字节级恒定。
2. **History Entries**：仅筛选 `model_visible=1` 的条目；若存在最新 `compaction` 条目，则以压缩摘要替代其覆盖范围 `covers_until_seq` 之前的历史。
3. **Volatile Tail**：所有 `stability="volatile"` 的 `PromptSection`（当前 `cwd`、活跃延迟工具、回复风格指令、本次检索的记忆片段）打包在尾部 `<runtime_context>...</runtime_context>`（在 OpenAI Responses API 中自动路由到 `instructions` 字段，完全不破坏前缀 KV Cache）。

### Region-Boundary Compaction（区域边界压缩）
`choose_compaction_boundary()` 在压缩历史时严格保证 **原子工具调用区不拆分**：一条包含 `tool_calls` 的 `assistant` 消息与其对应的全部 `tool_result` 被视为不可分割的 Region，绝不会截断在中间导致 Provider 报孤立 `tool_call_id` 错误。压缩完成后使用乐观校验防止并发写入覆盖，并在进入模型请求前由 `RequestView` 执行两步准入收缩以严守 `max_request_bytes`。

---

## 6. 多协议模型网关（`harness/kernel/model_gateway.py`）

所有模型适配器均实现统一的 `ModelGateway` 协议（`stream_turn` + `complete_json`），由 `create_model_gateway(config)` 按 `model.api`（或 `auto` 自动推断）实例化：

| `model.api` | 实现类 | 目标端点 | 协议特性 |
|---|---|---|---|
| `openai_responses` | `OpenAIResponsesGateway` | `/v1/responses` | 面向 GPT-6.2 / o-series：`Static Frame` 放首条 `developer` 消息、`Volatile Tail` 放 `instructions`、`prompt_cache_key` 绑定 `provider_session_id`、加密推理 `provider_items` 原样持久化与回放、支持 `reasoning.effort` / `reasoning.summary` |
| `openai_compatible` | `AsyncOpenAIChatGateway` | `/v1/chat/completions` | 兼容 vLLM / Qwen / DeepSeek / MiniMax：自动剥离内部 `_prine_*` 字段、解析 `<think>` 标签与 MiniMax XML / 裸 JSON 工具调用回退 |
| `anthropic` | `AnthropicMessagesGateway` | `/v1/messages` | 面向 Claude 4.x：自动注入 `cache_control` 断点、合并连续同角色消息以满足严格交替约束、支持 extended thinking + `signature` 回放 |
| （测试专用） | `FauxModelGateway` | 无网络 | 确定性脚本回放与请求录包（`RecordedModelRequest`），支撑全套离线单测与 Evaluation |
