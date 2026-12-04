# 本地开发、扩展实战与测试指南

本文面向准备动手写代码的开发者，提供常见扩展任务的“照做即用”实战模板、完整测试与评测体系命令，以及一线排错清单。

---

## 1. 常见开发迭代实战指南

### 1.1 如何新增一个 Extension 与 Tool

不要往 `harness/kernel/` 里硬编码业务工具，统一通过 Extension 注册：

1. 在 `harness/extensions/` 下新建模块（例如 `harness/extensions/calendar.py`）：
   ```python
   from __future__ import annotations
   from typing import Any
   from ..kernel.registry import ExtensionScope, PromptSection
   from ..kernel.tool_runtime import ToolExecutionContext
   from ..kernel.types import ToolResult, ToolSpec

   class CalendarExtension:
       name = "calendar"

       async def setup(self, scope: ExtensionScope) -> None:
           scope.register_prompt_section(
               PromptSection(
                   section_id="calendar.guide",
                   title="Calendar Tools",
                   content="- Use `calendar_list` to inspect upcoming events.",
                   stability="static",  # 保持静态以不破坏 KV Cache！
                   order=60,
               )
           )
           scope.register_tool(
               ToolSpec(
                   name="calendar_list",
                   category="search",
                   description="List upcoming calendar events.",
                   parameters_schema={
                       "type": "object",
                       "properties": {"days": {"type": "integer", "default": 7}},
                   },
                   risk_level="low",           # low=放行, medium=可会话放行, high=每次强审
                   replay="safe",              # safe=可重放, none=有副作用不可盲重放
                   execution_mode="parallel",  # 只读选 parallel，写操作选 sequential
                   source="extension:calendar",
               ),
               self._list_events,
           )

       async def _list_events(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
           days = int(args.get("days", 7))
           return ToolResult(
               model_output=f"Found 0 events in next {days} days.",
               structured_output={"days": days, "events": []},
               ui_details=None,  # 如需在前端展示 Diff 或特殊视图，放 ui_details
           )
   ```
2. 在 `harness/app.py` 的 `assemble_harness()` 中注册你的扩展（或在测试/自定义入口通过 `extra_extensions=[CalendarExtension()]` 注入）。
3. **可选前端文案优化**：在 `web/lib/trajectory.ts` 的 `TOOL_HUMAN_LABELS` 中为新工具添加中文自然语言标签（如 `calendar_list: "查阅日程"`），前端 L1/L2 与伴随面板动态流会自动呈现更优雅的文案。

> **KV Cache 注意事项**：在 `PromptSection` 中，任何不含动态变化内容的说明一律设为 `stability="static"`；若包含当前时间、动态状态或会话记忆，必须设为 `stability="volatile"`，严禁将秒级时间戳塞入 Static Frame。

---

### 1.2 如何新增一个 Skill

1. 在 `skills/<skill_name>/SKILL.md`（公共技能）或 `.prine/skills/<skill_name>/SKILL.md`（用户技能）新建 Markdown 文件，顶部包含 YAML Frontmatter（`name`、`description`），注意**不要使用符号链接**（`SkillExtension` 出于安全会显式拒绝软链）。
2. 重启服务或重新初始化 `SkillExtension` 后，Static Frame 仅注入目录索引，模型需要时通过 `use_skill` / `skill_load` 按需展开正文。

---

### 1.3 如何接入新的 MCP Server

1. 编辑 `.prine/mcp.json`，配置 `stdio`、`streamable_http` 或 `sse` 类型的服务（可参考 `mcps/mcp_stdio.py`、`mcps/mcp_fastapi.py`、`mcps/mcp_fastapi_sse.py`）。
2. **无需重启后端**：直接在 Web 前端 **Capabilities → MCP 连接器与懒加载工具 → 点击「原子热重载」**（或在 CLI 执行 `/reload-mcp`），`McpExtension` 会用全新 `DisposableScope` 无损热重载并保持 `waiting` 会话不中断。
3. 若接入的 MCP 工具为 `default_deferred: true`，模型通过 `tool_search` 即可按需发现并激活。

---

### 1.4 如何扩展多协议模型网关

1. 配置层：在 `harness/config/settings.py` 的 `ModelApiFormat` 与 `normalize_model_api()` 增加协议标识。
2. 网关层：在 `harness/kernel/model_gateway.py` 实现 `ModelGateway` 协议（`stream_turn` 与 `complete_json`），并在 `create_model_gateway()` 与 `infer_model_api()` 注册路由。
3. 前端层：在 `web/components/CapabilitiesView.tsx` 的 `MODEL_PRESETS` 数组添加一键预设，并在协议 `<select>` 中补齐选项。
4. 单元测试：在 `tests/l0_unit/test_model_gateways.py` 为新协议补齐离线请求构造、缓存断点与推理回放单测。

---

### 1.5 如何新增前端视图或伴随面板 Tab

- **新增右侧伴随面板 Tab**：修改 `web/components/CompanionPanel.tsx` 的 `CompanionTab` 联合类型、增加对应胶囊图标按钮与面板正文，所有新样式写在 `web/app/globals.css` 并复用现有 CSS Variables（确保 Warm Paper 与 Deep Ink 双模式同步适配）。
- **新增后端接口调用**：先在 `web/lib/api.ts` 声明强类型请求/响应函数，所有 URL 统一经由 `${API_BASE}/api/v1/...`（即 `/prine-api/...`）转发，避免直连 `:8000` 引发局域网跨域问题。

---

## 2. 分层测试与评测体系

Prine 具备三层离线单元测试 + 离线评测框架 + 真实浏览器 E2E 验收：

### 2.1 后端自动化测试（L0 / L1 / L2，全部离线运行）

```bash
# 运行全部 34 个单元与集成测试（推荐设置 PYTHONDONTWRITEBYTECODE=1 保持工作区干净）
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p "test_*.py" -v
```

各测试层覆盖范围：

| 测试目录 | 测试文件 | 核心覆盖内容 |
|---|---|---|
| `tests/l0_unit/` | `test_m0_unit.py` | v3 配置加载与 Profile 覆写、路径穿越与符号链接拦截、写前快照精确回滚、`DisposableScope`/`ScopedView` 隔离、`bwrap` Fail-Closed 沙箱、Region-Boundary 压缩不变量、空 `content_ref=""` 严格 Schema 兼容 |
| `tests/l0_unit/` | `test_model_gateways.py` | OpenAI Responses（Static Frame / Volatile Tail / 加密推理 `provider_items` 回放）、OpenAI Compatible 内部字段剥离、Anthropic `cache_control` 断点与角色交替、运行时模型热切换与密钥防泄漏 |
| `tests/l1_durable/` | `test_m0_durable.py` | 区域压缩乐观并发保护、`RequestView` 两步准入收缩、进程重启崩溃尾恢复（Crash-Tail Reconcile）与 `request_id` 幂等性 |
| `tests/l2_loop/` | `test_m0_loop.py` | 多轮工具预算隔离、KV Cache Static Frame 字节哈希不变性、大输出自动外置 `$ref` → `read_evidence` 分页 → 自动解引、`steer`/`follow_up`/`abort`、双看门狗（TTFT / Idle / 3 次同错熔断） |
| `tests/l2_loop/` | `test_m1_hitl_telemetry_service.py` | Durable Wait 跨重启恢复、中英文审批解析与否定优先守卫、Session Grant 作用域隔离、外部操作 `outcome_unknown` 对账、Telemetry 白名单脱敏、真实 SSE 推送与游标分页轨迹 |
| `tests/l2_loop/` | `test_m2_skills_mcp.py` | Skills 符号链接拒绝与不可变快照、MCP 单服故障隔离、延迟工具跨压缩持久激活、`schema_hash` 篡改升级高危审批与无损热重载 |
| `tests/l2_loop/` | `test_m3_memory_subagents_eval.py` | 离锁单次记忆蒸馏与 Evergreen 反转覆盖、FTS5+衰减+反思治理、3 并发子代理信号量与 `manifest.json` 封存、父子级联中止、Evaluation Runner 自检 |

### 2.2 离线评测框架（`evaluation/`）

```bash
# 仅校验用例 JSONL 格式（Dry-run）
PYTHONDONTWRITEBYTECODE=1 python3 -m evaluation.runners.run_eval --suite smoke --dry-run

# 使用 FauxModelGateway 跑确定性离线回归（零外网、零 API 消耗）
PYTHONDONTWRITEBYTECODE=1 python3 -m evaluation.runners.run_eval --suite smoke --faux

# 使用 config.yaml 中真实模型运行多套件评测（支持 exact / json_schema / tool_trace / llm_judge 打分）
PYTHONDONTWRITEBYTECODE=1 python3 -m evaluation.runners.run_eval --suite smoke,memory,subagents --profile eval
```

### 2.3 前端静态检查与构建验证

```bash
cd web
./node_modules/.bin/tsc --noEmit    # TypeScript 严格类型检查
npm run build                        # Next.js 生产构建与路由静态检查
```

> **提示**：当 `npm run dev` 正在运行中时，如需验证类型请优先执行 `./node_modules/.bin/tsc --noEmit`；若曾重命名 `web/app/` 下的路由目录导致 `.next/types` 残留报错，先停掉 `next dev` 并清理 `rm -rf web/.next` 后再重新构建即可。

### 2.4 端到端浏览器实测清单（提交重大前后端改动前建议核对）

在同时启动后端（`:8000`）与前端（`:1357`）后，重点验证以下闭环：
1. **壳层与快捷键**：`1920×1080`、`1440×900`、`1024×768`、`768×1024` 均 `0px` 横向溢出；`Ctrl+K` 命令面板检索与跳转、`Ctrl+.` 伴随面板开关、左侧抽屉收起与 `≡ Chats` 展开。
2. **三层渐进披露**：发送只读工具任务（如列出 `runtime:/`）→ 观察流式态落盘 → 展开 L1 胶囊 → 点击步骤 `审计 →` → 验证 L3 `概览 / Raw JSON / 复制` 与 0 Console Error。
3. **HITL 审批门控双分支**：发送 `write_file` 到 `runtime:/` → 确认 3 处 `AgentOrb` 变琥珀、侧栏置顶 `待你确认`、对话与右侧 `Approvals` Tab 同步出现审批卡 → 测试「批准本次」（验证 L2 彩色内联 Diff 与审批清零）及「拒绝」（验证未写盘且状态恢复 `idle`）。
4. **能力舱与持久化**：测试非法 `model.id` 负面提交（优雅 `HTTP 400` 提示）、有效模型热切换、MCP 原子热重载，以及修改 Agent 名称 / Deep Ink / Accent Spill 后整页刷新持久化。

---

## 3. 常见问题排错手册

| 现象 / 报错 | 根因说明 | 解决方案 |
|---|---|---|
| `ModuleNotFoundError: No module named 'mcp.server.fastmcp'` | 环境中安装了 `mcp 2.x`（`FastMCP` 已改名为 `MCPServer`，`streamablehttp_client` 改为 `streamable_http_client`） | 仓库 `mcps/mcp_stdio.py` 与 `harness/extensions/mcp.py` 已内置 v2 优先 + v1 回退兼容；确认已拉取最新代码并激活项目虚拟环境 `source env/bin/activate` |
| `SandboxUnavailableError` 或 `exec_bash` 被拒 | 系统未安装 `bwrap`（bubblewrap）且配置默认 `allow_unsandboxed_fallback: false` | Linux/WSL 安装 `sudo apt install bubblewrap`；仅在受控本地调试且确认风险后，可临时在 `config.yaml` 中开启 `allow_unsandboxed_fallback: true` |
| `write_file` 在 OpenAI Responses 模式下报 `REF_ACCESS_DENIED` | 严格 Schema 传入空 `content_ref: ""` | 已在 `harness/kernel/tool_runtime.py` 修复（忽略空/纯空白 `content_ref`），确认运行在最新版本 |
| 前端 `/prine-api/*` 返回 `502` 或连接失败 | 后端 `uvicorn` 未启动，或未监听在 `127.0.0.1:8000` | 启动 `uvicorn service.app.main:app --host 0.0.0.0 --port 8000 --reload`；若后端使用其他端口，启动前端时设置 `PRINE_API_PROXY_TARGET=http://127.0.0.1:<port>` |
| `tsc --noEmit` 报 `.next/types/` 中旧路径 TS2307 | 路由重构后残留旧 Next.js 类型缓存 | 执行 `rm -rf web/.next` 后重新运行 `tsc --noEmit` 或 `npm run build` |
| 前端 Activity 遥测卡片显示正常但审批卡未弹出 | 检查 `config.yaml` 中 `governance.approval_mode` 是否为 `policy`，或该工具风险等级为 `low`（只读工具自动放行） | 用 `write_file` / `edit_file`（`medium`）或非白名单 `exec_bash`（`high`）测试审批门控 |
