# 扩展机制与治理体系（`harness/extensions/` & `harness/environment/`）

Prine 将除微内核以外的全部能力解耦为可插拔的 **Extension**。本文说明扩展注册与卸载模型，并逐一拆解 7 大内置扩展的实现细节与安全边界。

---

## 1. 扩展注册模型：`ExtensionRegistry`、`DisposableScope` 与 `ScopedView`

源码位置：`harness/kernel/registry.py`

每个扩展只需实现极简的 `Extension` 协议：

```python
class MyExtension:
    name = "my_ext"

    async def setup(self, scope: ExtensionScope) -> None:
        scope.register_tool(spec, handler)
        scope.register_prompt_section(section)
        scope.register_hooks(ExtensionHooks(...))
        scope.add_event_listener(listener)
```

### 三个关键设计机制

1. **可逆副作用收集器（`DisposableScope`）**  
   扩展通过 `ExtensionScope` 注册的所有工具、Prompt 段落、Hook 与事件监听器都会自动登记对应的撤销函数（disposer）。当执行 `await registry.uninstall(name)` 或 `await registry.reload(ext)` 时，`DisposableScope.dispose()` 会按 **LIFO 逆序** 原子清理全部副作用，保证零工具残留、零监听器泄漏。
2. **会话级不可变快照（`ScopedView`）**  
   每次调用 `registry.view(allowed_extensions=...)` 都会返回当前时刻的一份只读快照。正在执行中的 Turn 或子代理不受后台热重载（如 MCP Reload）影响，且子代理可以通过 `allowed_extensions` 白名单做严格的能力裁剪。
3. **8 个生命周期 Hook（`ExtensionHooks`）**

| Hook 名称 | 调用时机 | 典型用途 |
|---|---|---|
| `prepare_request` | 每轮构建上下文之前 | 记忆检索注入、延迟工具状态刷新 |
| `transform_context` | 请求消息组装完成后 | 自定义消息变换或过滤 |
| `before_provider_call` | 发往 ModelGateway 之前 | 记录请求遥测、额外校验 |
| `before_tool` | 工具实际执行之前 | HITL 审批门控（返回 `allow` / `modify` / `block` / `wait`）、策略审计 |
| `after_tool` | 工具执行完成之后 | 后处理输出、审计补充 |
| `on_yield` | 模型不再调用工具准备结束 Turn 时 | 质检校验，可返回 `continue` + `inject_message` 要求继续 |
| `finish_turn` | Turn 彻底结束后 | 异步离锁长期记忆蒸馏（不阻塞用户回复） |
| `before_compact` | 执行上下文压缩之前 | 保护特定信息或提供额外锚点摘要 |

---

## 2. 内置扩展全景（由 `harness/app.py` 装配）

`assemble_harness()` 按依赖顺序默认注册以下 7 个内置扩展（均可按配置或参数独立关闭）：

### 2.1 `WorkspaceExtension` + `LocalWorkspaceEnv` + `BwrapSandboxDriver`
- **源码**：`harness/extensions/workspace.py`、`harness/environment/local.py`、`harness/environment/sandbox.py`
- **注册工具**：
  - 并行只读（`risk_level="low"`, `replay="safe"`, `execution_mode="parallel"`）：`list_files`、`read_file`、`search_in_files`
  - 串行变更（`risk_level="medium"`, `execution_mode="sequential"`）：`edit_file`、`write_file`、`rollback_file`、`change_cwd`
  - 高危交付/命令（`risk_level="high"`, `execution_mode="sequential"`）：`write_final_file`、`exec_bash`
- **线程隔离目录别名**：当 `workspace.thread_scoped_directories: true` 时，自动将 `uploads:/`、`runtime:/`、`deliverables:/` 映射到 `<root>/<conversation_id>/`，避免多会话互相覆盖文件。
- **防逃逸与写前快照**：
  - 拒绝路径穿越（`../../`）、符号链接逃逸，以及命中 `blocked_path_parts`（`.git`、`.prine`、`node_modules` 等）、`blocked_file_names`（`.env`、`id_rsa` 等）、`blocked_file_suffixes`（`.pem`、`.key` 等）的任何访问；
  - `write_file` / `edit_file` 写前自动将旧文件字节快照存入 `BlobStore` 并生成统一格式 `diff`（置于 `ToolResult.ui_details["diff"]`，供前端 L2/L3 直接渲染彩色 Diff），支持 `rollback_file(snapshot_id)` 精确字节级回滚。
- **OS 级沙箱（`bwrap`）**：
  - `select_sandbox_driver()` 检测 Linux `bubblewrap`；默认 `allow_unsandboxed_fallback: false`（缺失 `bwrap` 时 Fail-Closed 拒绝执行命令）；
  - 通过 `--unshare-net`（断网）、`--die-with-parent`、只挂载 `allowed_roots` 并遮蔽敏感文件实现进程隔离。

### 2.2 `GovernanceHitlExtension`（策略门控与人工审批）
- **源码**：`harness/extensions/hitl.py`
- **风险分级逻辑（`_effective_risk_and_scope`）**：
  - `exec_bash`：经 `is_readonly_bash_command()` 严格校验（禁用 `> < | ; & \` $()` 等元字符，且前缀命中 `bash_readonly_allowlist`，`find` 禁用 `-exec/-delete/-ok`）→ `low`（放行）；否则 `high`（每次强审，不允许会话放行）。
  - `write_final_file`、`skill_manage` → `high`（每次强审，`allow_session_grant=False`）。
  - `write_file`、`edit_file`、`rollback_file` → `medium`（`grant_scope="workspace_write"`，`allow_session_grant=True`，支持“本会话同类放行”）。
  - MCP / 扩展工具若 `risk_level="medium"` → 按 `source:<ext>` 或 `tool:<name>` 授予会话级放行；若触发 `schema_hash` 漂移则升级为 `high`。
- **结构化澄清与审批解析**：
  - 提供内置工具 `ask_clarification`（挂起为 `kind="clarification"` 等待用户选择或输入）；
  - `parse_approval_text()` 支持中英文自然语言审批，**强制先匹配否定模式**（`不同意`/`don't approve`/`拒绝`）再匹配肯定模式，杜绝误放行；
  - 每次策略判断都作为 `model_visible=False` 的 `policy_decision` 条目落盘，供前端 `Activity` 与 `AuditSheet` 审计。
- **外部操作崩溃对账（`external_reconcile`）**：若高危 `exec_bash` 在进程崩溃时处于 `outcome_unknown`，重启后再次遇到相同请求哈希会触发 `external_reconcile` 挂起确认，防止盲目重放。

### 2.3 `SkillExtension`（渐进披露技能系统）
- **源码**：`harness/extensions/skills.py`，公共目录 `skills/`（如 `skills/default_planning/SKILL.md`），用户目录 `.prine/skills/`
- **安全与缓存机制**：
  - 拒绝符号链接技能文件；
  - 启动/加载时将 Skill 目录构建为不可变只读快照，源文件后续修改不会污染进行中的会话；
  - **Static Frame 仅注入精简目录列表**（名称 + 一句话描述），模型按需调用 `use_skill` / `skill_load` 才展开完整 `SKILL.md` 正文，节省 Prompt Token 并维持 KV Cache 稳定。

### 2.4 `McpExtension`（单服隔离与原子热重载）
- **源码**：`harness/extensions/mcp.py`，配置文件 `.prine/mcp.json`，示例服务 `mcps/`
- **核心特性**：
  - 支持 `stdio`、`streamable_http`、`sse` 三种传输（已兼容 `mcp 2.x` 的 `MCPServer` 与 `streamable_http_client`，同时保留 v1 回退）；
  - **单服隔离**：3 个 MCP Server 中 1 个挂掉不会阻塞其余健康服务，失败服务独立标记 `degraded` 并记录错误与退避计数；
  - **延迟激活（Deferred Tools）**：当 `mcp.default_deferred: true` 时，MCP 工具不塞入初始工具清单，由模型通过 `tool_search` 按需搜索并激活，激活列表保存在 `prine.agent.active_tools` 中且跨压缩持久保留；
  - **`schema_hash` 防篡改锁定**：当 `mcp.pin_schemas: true` 时，若远端 MCP 工具描述或参数发生静默变更导致哈希漂移，自动升级为高危 HITL 审批；
  - **原子热重载（`POST /api/v1/mcp/reload`）**：使用新 `DisposableScope` 替换旧注册，同时保留正在等待审批（`waiting`）的会话不被打断。

### 2.5 `MemoryExtension`（跨会话长期记忆）
- **源码**：`harness/extensions/memory/`（`extension.py`、`store.py`、`distiller.py`）
- **核心机制**：
  - 独立记忆库存储于 `.prine/memory.sqlite`，结合 SQLite **FTS5 BM25** 全文检索 + 30 天半衰期时间衰减（`daily_half_life_days`）+ 可选向量 RRF 融合；
  - 区分 **Evergreen 长期槽位**（偏好反转时自动 supersede 旧槽位）与 **Daily 短期日志**；
  - **单次离锁蒸馏（Off-lock Distill）**：通过 `finish_turn` Hook 按 `turn_id` 幂等触发，在锁外异步执行 LLM 蒸馏，不阻塞主对话响应；
  - 提供 `memory_search` / `memory_remember` 工具，以及受最小置信度（`reflection_min_confidence`）与负反馈禁用约束的反思治理。

### 2.6 `SubagentExtension`（并行受控子代理）
- **源码**：`harness/extensions/subagents.py`
- **核心机制**：
  - 注册 `delegate_subagent` 工具，为每个子任务创建独立的子会话（`conversations.parent_id = parent_conv_id`），通过信号量限制最大并发（`runtime.subagents.max_concurrent`，默认 `3`）、最大步数（`max_steps`）与超时（`timeout_s`）；
  - 支持对子代理裁剪工具与扩展集合（`ScopedView`），任务结束后生成封存的 `manifest.json` 并运行三态机械检查（`PASS` / `FAIL` / `ERROR`），检查结果回传到 `structured_output.checks` 供前端 L2 直接展示徽章；
  - **级联中止**：调用父会话 `abort()` 时，自动级联取消所有运行中的子代理任务。

### 2.7 `TelemetryExtension`（严格白名单脱敏观测）
- **源码**：`harness/extensions/telemetry.py`
- 将结构化运行指标以 NDJSON 追加写入 `.prine/telemetry.ndjson`，**强制执行严格字段白名单**（只记录延迟、Token 统计、KV 命中率、事件类型等元数据，绝不落盘原始消息正文、文件路径内容或 API Key），且 I/O 异常完全隔离，不影响主流程。
