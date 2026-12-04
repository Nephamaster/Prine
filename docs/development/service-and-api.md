# 服务层、API 规范与配置参考

本文详细介绍 FastAPI 后端服务（`service/app/`）、全量 REST/SSE 接口协议、Next.js 反向代理、`config.yaml` v3 配置参考与 CLI 命令集。

---

## 1. 服务启动与运行时生命周期

- **FastAPI 入口**：`service/app/main.py` 中的 `create_app()` 与模块级 `app` 实例。
- **启动命令**：
  ```bash
  source env/bin/activate
  uvicorn service.app.main:app --host 0.0.0.0 --port 8000 --reload
  ```
- **生命周期管理（`ServiceRuntimeManager`）**：
  - `startup()`：加载 `config.yaml`（支持 `profile` 覆写），调用 `assemble_harness()` 完成 SQLite 初始化、崩溃尾恢复（Crash-Tail Reconcile）与全部扩展装配；
  - `shutdown()`：优雅中止活跃任务、释放扩展资源（`DisposableScope.dispose()`）并关闭 SQLite 连接。
- **同源反向代理（`web/app/prine-api/[...path]/route.ts`）**：
  - 前端所有请求均发往同源 `/prine-api/*`，由 Next.js Node Route Handler 透明转发到后端（默认 `http://127.0.0.1:8000`，可通过环境变量 `PRINE_API_PROXY_TARGET` 覆写）；
  - 对 `text/event-stream` 响应采用流式 `TransformStream` 直通转发，零缓冲延迟，避免浏览器跨域与 SSE 断流问题。

---

## 2. REST API 全量端点参考（14 个端点）

所有端点挂载在 `/api/v1` 前缀下（经前端代理访问为 `/prine-api/api/v1/...`）：

| 方法 | 路径 | 用途 | 关键请求参数 / 返回要点 |
|---|---|---|---|
| `GET` | `/api/v1/health` | 运行态健康检查 | 返回 `status`, `model`, `model_api`, `sandbox_mode`, `profile`, `compaction_thresholds`, `extensions`, `reconcile_report` |
| `GET` | `/api/v1/settings/model` | 读取当前模型网关配置 | 返回 `id`, `api`, `resolved_api`, `base_url`, `api_key_env`, `api_key_configured`, `api_key_source`（`env` / `runtime_override` / `missing`），**永不返回明文 Key** |
| `PUT` | `/api/v1/settings/model` | 热切换模型与协议 | 支持 `id`, `api`, `base_url`, `api_key_env`, 临时内存 `api_key`, `clear_api_key_override`, `temperature`, `reasoning_effort`, `reasoning_summary`, `context_window_tokens`, `max_output_tokens`, `request_timeout_s`, `persist_to_config`（仅写非密钥字段到 `config.yaml`）；非法参数返回 `400` |
| `GET` | `/api/v1/conversations` | 列出持久化会话 | Query: `include_children` (bool, 默认 `false`)；返回按 `updated_at` 排序的 `conversations` 数组 |
| `POST` | `/api/v1/conversations` | 创建新会话 | Body: `{ title?, conversation_id? }`；返回新建 `ConversationSummary` |
| `GET` | `/api/v1/conversations/{id}` | 获取单会话详情 | 返回会话元数据 + `pending_waits` + `usage` + `agent` + `sandbox_mode`；不存在返回 `404` |
| `DELETE` | `/api/v1/conversations/{id}` | 删除会话 | 先调用 `abort()` 中止任务及子代理，再级联删除 SQLite 记录 |
| `GET` | `/api/v1/conversations/{id}/trajectory` | 游标分页读取轨迹 | Query: `before_seq` (int), `limit` (`1..500`, 默认 `50`), `include_system` (bool, 默认 `true`)；返回 `{ entries, has_more, next_before_seq }` |
| `POST` | `/api/v1/conversations/{id}/submissions` | 提交用户输入 | Body: `{ content, request_id?, when_busy: "follow_up" \| "steer" \| "reject", response_style: "natural" \| "concise" \| "detailed" }`；相同 `request_id` 幂等返回；忙时 `reject` 返回 `409` |
| `GET` | `/api/v1/conversations/{id}/events` | 订阅 Commit-Driven SSE 流 | Query: `tail_limit` (默认 `50`)；`Content-Type: text/event-stream` |
| `POST` | `/api/v1/conversations/{id}/waits/{wait_id}` | 处理人工审批或澄清 | Body: `{ decision: "approve" \| "deny" \| "answer", session_grant?, answer?, comment? }`；自动恢复挂起的后台 Turn |
| `POST` | `/api/v1/conversations/{id}/compact` | 手动触发区域边界压缩 | Body: `{ keep_recent_entries? }`；返回是否执行压缩及释放 Token 数 |
| `POST` | `/api/v1/conversations/{id}/abort` | 中止当前会话及子代理 | 取消 `ExecutionFence.cancel_event` 并级联终止子会话 |
| `GET` | `/api/v1/blobs/{ref_id}` | 分页读取 `$ref` 外置原文 | Query: `offset` (默认 `0`), `limit` (`1..50000`, 默认 `6000`)；返回 `{ ref_id, content, offset, total_bytes, has_more }` |
| `GET` | `/api/v1/mcp/catalog` | 获取 MCP 服务与工具目录 | 返回各 Server 连接状态（`connected` / `degraded`）、传输方式、工具列表与漂移状态 |
| `POST` | `/api/v1/mcp/reload` | 原子热重载 MCP 配置 | 重读 `.prine/mcp.json` 并返回最新 Catalog，不影响 `waiting` 状态会话 |

---

## 3. Commit-Driven SSE 事件协议

连接 `GET /api/v1/conversations/{id}/events` 后，服务端按标准 SSE 帧推送：

```text
event: <event_type>
data: <json_payload>

```

### 核心事件类型一览

| `event_type` | 触发时机 | 前端处理方式 |
|---|---|---|
| `snapshot` | 刚建连或队列溢出收到 `snapshot_required` 后 | 用权威 `conversation` + 最近 `tail_limit` 条 `trajectory` 全量刷新前端状态，清空临时流式缓存 |
| `text_delta` / `thinking_delta` | 模型流式输出正文或推理思考增量 | 追加到当前流式预览缓冲（落盘后清空） |
| `tool_start` / `tool_end` | 工具开始与结束执行 | 更新 `inFlightTools` 实时状态胶囊与参数预览 |
| `user_entry` / `assistant_entry` / `tool_result_entry` / `compaction_entry` / `system_behavior` | SQLite WAL 提交后的持久化 Entry 广播 | 按 `entry_id` 去重合并并按 `seq` 排序写入本地 `entries` |
| `usage_update` | 每步模型调用完成更新 Token 与 KV 指标 | 即时刷新 `activeConv.usage` |
| `wait_requested` / `wait_resolved` | HITL 挂起或已处理 | 刷新会话详情与全局会话列表，同步高亮 `待你确认` 与 `Approvals` 徽标 |
| `turn_finished` / `turn_aborted` / `turn_error` | Turn 生命周期结束 | 清空流式态，刷新会话状态与标题 |

---

## 4. 配置文件参考（`config.yaml` v3）

配置模型定义在 `harness/config/settings.py`（`PrineSettings`），默认版本 `config_version: 3`。支持在文件底部定义 `profiles:`（如 `eval`、`dev`）按 `--profile` 覆写局部字段。

| 顶级区块 | 关键配置项 | 默认/说明 |
|---|---|---|
| `model` | `id`, `api` (`auto`/`openai_responses`/`openai_compatible`/`anthropic`), `base_url`, `api_key_env`, `context_window_tokens`, `max_output_tokens`, `temperature`, `reasoning_effort`, `reasoning_summary`, `request_timeout_s` | 推理模型（`o1`/`o3`/`o4`/`gpt-5`/`gpt-6`）建议将 `temperature` 设为 `null` |
| `workspace` | `root`, `allowed_roots`, `default_working_directory`, `uploads_root`, `runtime_root`, `deliverables_root`, `thread_scoped_directories` | `thread_scoped_directories: true` 开启每会话独立三区目录 |
| `runtime` | `data_dir` (`.prine`), `max_turn_tool_steps` (`20`), `max_request_bytes` (`2097152`), `tool_output_inline_chars` (`8000`), `watchdog.*`, `compaction.*`, `subagents.*` | 决定大输出外置阈值、压缩水位与看门狗超时 |
| `governance` | `approval_mode` (`policy`), `bash_enabled`, `bash_timeout_s`, `sandbox.{driver,network,allow_unsandboxed_fallback}`, `bash_readonly_allowlist`, `blocked_path_parts/file_names/file_suffixes` | `allow_unsandboxed_fallback: false` 强制沙箱 Fail-Closed |
| `agent` | `soul_path` (`./soul.md`), `default_response_style` (`natural`) | `soul.md` 注入到 Static Frame 首位 |
| `memory` | `enabled`, 独立蒸馏/向量模型配置, `volatile_profile_max_tokens`, `daily_half_life_days` (`30`), `reflection_min_confidence` (`0.65`) | 留空模型字段时默认复用主 `model` 网关 |
| `skills` | `public_root` (`./skills`), `user_roots` (`[./.prine/skills]`) | 自动扫描含 `SKILL.md` 的子目录 |
| `mcp` | `enabled`, `config_path` (`./.prine/mcp.json`), `tool_prefix`, `default_deferred`, `pin_schemas` | 推荐保持 `default_deferred: true` 与 `pin_schemas: true` |
| `service` | `cors_origins`, `cors_origin_regexes` | 控制直连后端时的跨域白名单 |

---

## 5. 本地交互式 CLI（`cli.py`）

无需启动 FastAPI 与 Next.js，也可直接运行 `python3 cli.py` 在终端驱动同一套 `PrineHarness`：

- `/sessions`：列出所有持久化会话
- `/new [title]` / `/switch <conv_id>`：新建或切换会话
- `/trace [limit]`：打印最近执行轨迹与系统行为摘要（含耗时与 `MODEL`/`SYS` 标记）
- `/compact` / `/abort`：手动区域压缩 / 中止当前会话及子代理
- `/mcp` / `/reload-mcp`：查看 MCP 状态与热重载
- `/memory <query>`：检索跨会话长期记忆
- `/rollback <snapshot_id>`：按写前快照 ID 精确回滚文件
