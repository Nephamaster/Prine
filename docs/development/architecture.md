# 系统整体架构与目录地图

本文从宏观视角说明 Prine 的分层边界、核心数据流、组件职责以及仓库中每个目录的实际落点。

---

## 1. 分层架构全景

Prine 严格遵循 **“薄微内核 + 强契约扩展 + 无状态服务壳 + 声明式前端”** 的四层架构：

```mermaid
flowchart TB
    subgraph UI["表现与接入层 (Clients)"]
        Web["Prine Web (Next.js 15 + React 19)<br/>web/ · :1357"]
        CLI["Terminal REPL<br/>cli.py"]
        Eval["Offline Evaluation Runner<br/>evaluation/"]
    end

    subgraph Proxy["同源反向代理"]
        NextProxy["Next.js Route Handler<br/>web/app/prine-api/[...path]/route.ts"]
    end

    subgraph Service["服务接入层 (service/app/)"]
        FastAPI["FastAPI App<br/>main.py · :8000"]
        Ctrl["PrineServiceController &<br/>ServiceRuntimeManager (runtime.py)"]
    end

    subgraph Assembler["默认装配器 (harness/app.py)"]
        Asm["assemble_harness()"]
    end

    subgraph Kernel["微内核层 (harness/kernel/)"]
        Harness["PrineHarness (harness.py)"]
        Loop["StandardLoopDriver (loop.py)"]
        ToolRT["ToolRuntime (tool_runtime.py)"]
        Ctx["ContextBuilder & CompactionManager (context.py)"]
        GW["ModelGateway (model_gateway.py)<br/>OpenAI Responses / Compatible / Anthropic"]
        Reg["ExtensionRegistry & ScopedView (registry.py)"]
        Store["RuntimeStore (SQLite WAL) & EventBus (store.py)"]
        Blobs["BlobStore ($ref SHA-256) (blobs.py)"]
    end

    subgraph Extensions["内置扩展层 (harness/extensions/)"]
        ExtWS["WorkspaceExtension"]
        ExtHITL["GovernanceHitlExtension"]
        ExtSkill["SkillExtension"]
        ExtMCP["McpExtension"]
        ExtMem["MemoryExtension"]
        ExtSub["SubagentExtension"]
        ExtTel["TelemetryExtension"]
    end

    subgraph Env["执行环境层 (harness/environment/)"]
        LocalEnv["LocalWorkspaceEnv (路径沙箱 + 写前快照)"]
        Bwrap["BwrapSandboxDriver (OS 级 bubblewrap 隔离)"]
    end

    Web --> NextProxy --> FastAPI
    FastAPI --> Ctrl --> Asm --> Harness
    CLI --> Asm
    Eval --> Asm
    Harness --> Loop
    Harness --> Reg
    Harness --> Store
    Harness --> Blobs
    Loop --> Ctx
    Loop --> GW
    Loop --> ToolRT
    Reg -.-> Extensions
    ExtWS --> LocalEnv --> Bwrap
```

### 各层核心职责边界

| 层级 | 路径 | 职责边界 | 禁止事项 |
|---|---|---|---|
| **接入与表现层** | `web/`、`cli.py`、`evaluation/` | 渲染界面、发起 REST 请求、消费 SSE 流、执行评测打分 | 禁止直接操作 `.prine/runtime.sqlite` 或绕过 `PrineHarness` 内部私有状态 |
| **服务层** | `service/app/` | HTTP 路由、参数校验（Pydantic）、CORS、SSE 帧封装、应用生命周期管理 | 不含业务逻辑或工具实现，全部委托给 `PrineHarness` |
| **装配层** | `harness/app.py` | 根据 `PrineSettings` 组合微内核与各扩展，作为唯一的默认组装入口 | 不引入循环依赖；各可选扩展均可独立开关 |
| **微内核层** | `harness/kernel/` | 会话调度、Turn 循环、持久化日志、Blob 外置、上下文与压缩、多协议模型调用、Hook 分发 | 不硬编码具体工具（`list_files`/`write_file` 等）或业务策略（HITL/MCP/Memory） |
| **扩展层** | `harness/extensions/` | 通过 `Extension.setup(scope)` 注册工具、Prompt Section、生命周期 Hook 与事件监听器 | 必须通过 `DisposableScope` 注册副作用，支持无残留卸载与热重载 |
| **环境层** | `harness/environment/` | 物理文件系统路径防逃逸、线程隔离目录、写前快照回滚与 `bwrap` 命令隔离 | 不依赖 LLM 或上层会话模型 |

---

## 2. 一次用户请求的完整端到端时序

理解下面这条“提交消息 → 工具审批挂起 → 人工批准恢复 → 落盘与广播”的主链路，就能读懂整个 Prine 80% 的代码：

```mermaid
sequenceDiagram
    participant U as User / Web UI
    participant API as FastAPI (service/app)
    participant H as PrineHarness
    participant DB as RuntimeStore (SQLite WAL)
    participant L as StandardLoopDriver
    participant GW as ModelGateway
    participant TR as ToolRuntime & Extensions

    U->>API: POST /api/v1/conversations/{id}/submissions
    API->>H: submit(conv_id, content, request_id, when_busy)
    H->>DB: 校验 request_id 幂等性 & 写入 user entry
    DB-->>U: SSE event: user_entry (Commit-Driven)
    H->>L: 启动后台 asyncio.Task (带 ExecutionFence 代际栅栏)

    L->>TR: hooks.prepare_request (注入记忆/上下文状态)
    L->>GW: stream_turn(Static Frame + Entries + Volatile Tail)
    GW-->>U: SSE event: thinking_delta / text_delta
    L->>DB: 落盘 assistant entry (含 tool_calls / provider_items / usage)
    DB-->>U: SSE event: assistant_entry + usage_update

    L->>TR: execute_batch(tool_calls)
    TR->>TR: _dereference_args ($ref 解引) + hooks.before_tool (HITL 策略检查)
    alt 命中高/中风险审批策略
        TR-->>L: BeforeToolDecision(action="wait", wait_request)
        L->>DB: 写入 waits(status='pending') & conversation(status='waiting')
        DB-->>U: SSE event: wait_requested (释放后台协程，零资源占用)
        U->>API: POST /api/v1/conversations/{id}/waits/{wait_id} (approve)
        API->>H: resolve_wait(wait_id, resolution)
        H->>DB: 更新 wait='resolved' 并重新拉起后台 Loop
        L->>TR: 重放工具调用 (通过审批校验，执行真实工具)
    end
    TR->>DB: 落盘 tool_result (大输出自动外置为 $ref:<id>)
    DB-->>U: SSE event: tool_end + tool_result_entry
    L->>GW: 下一轮生成最终回复 -> 落盘 -> hooks.finish_turn (离线记忆蒸馏)
    DB-->>U: SSE event: turn_finished
```

---

## 3. 设计核心不变量（开发迭代必须守住的红线）

1. **Commit-Driven Observability（先落盘、后广播）**  
   任何持久状态变更（`user`、`assistant`、`tool_result`、`compaction`、`wait`、`policy_decision` 等）都必须先经由 `RuntimeStore` 写入 SQLite WAL 提交，再发布到 `EventBus` 推送给 SSE 客户端。前端断线重连时通过 `snapshot` 事件即可无损恢复状态。
2. **模型可见性与系统可观测性严格隔离（`model_visible`）**  
   `entries` 表同时记录模型对话轨迹（`model_visible = 1`）与系统治理行为（`model_visible = 0`，如 `policy_decision`、`sandbox_event`、`watchdog`、`memory_distill`）。`ContextBuilder` 绝不会把 `model_visible = 0` 的系统日志拼进 LLM Prompt，同时前端 `Activity` 视图与 `AuditSheet` 可以完整审计两条通道。
3. **KV Cache 静态帧字节不变性（Static Frame Invariance）**  
   System Prompt 被拆分为 **Static Frame**（`stability="static"`，如 `soul.md`、核心规则、工具定义、Skills 目录，不含秒级时间戳或易变数据）与 **Volatile Tail**（`stability="volatile"`，如当前目录、活跃延迟工具、时间与检索到的记忆，放到消息尾部或 Responses API 的 `instructions`）。这保证同一会话多步工具调用时 KV Cache 命中率可稳定在 80%–95%。
4. **可释放协程的 Durable Wait（持久化挂起）**  
   触发人工审批（HITL）或澄清时，运行时把挂起上下文落盘到 `waits` 表并立即退出当前 `asyncio.Task`，绝不在内存中阻塞协程。即便服务重启，未处理的审批依然有效且可在前端继续点击批准。
5. **Fail-Closed 安全默认**  
   路径越界检查、符号链接拦截、`$ref` 跨会话隔离、`bwrap` 缺失默认拒绝降级、MCP 工具 `schema_hash` 篡改升级高危审批——任何安全边界判断在异常或不确定时一律拒绝而非放行。

---

## 4. 仓库目录地图

```text
Prine/
├── cli.py                        # 终端交互式 REPL 客户端
├── config.yaml / config.example.yaml  # Prine v3 配置文件（含 profiles 覆写）
├── soul.md                       # Agent 默认身份与人格指引（Static Frame 注入）
├── requirements.txt              # Python 运行时与测试依赖
├── harness/                      # 核心运行时包
│   ├── app.py                    # assemble_harness() 默认装配入口
│   ├── tokenization.py           # Token 估算（tiktoken 优先 + 启发式回退）
│   ├── config/settings.py        # Pydantic/Dataclass v3 配置模型与加载器
│   ├── kernel/                   # 微内核（8 个核心模块）
│   │   ├── types.py              # 核心数据结构（Entry, ToolCall, ToolResult, WaitRecord 等）
│   │   ├── store.py              # SQLite WAL 持久化存储（6 张表）与 EventBus
│   │   ├── blobs.py              # 内容寻址 SHA-256 BlobStore 与 $ref 切片读取
│   │   ├── registry.py           # ExtensionRegistry, DisposableScope, ScopedView
│   │   ├── context.py            # ContextBuilder, RequestView 与 Region-Boundary 压缩
│   │   ├── model_gateway.py      # 3 套真实协议网关 + FauxModelGateway 测试替身
│   │   ├── tool_runtime.py       # 并行读/串行写调度、$ref 解引、大输出外置、内置工具
│   │   ├── loop.py               # StandardLoopDriver、双看门狗与 Usage 聚合
│   │   └── harness.py            # PrineHarness 对外统一门面、会话调度与模型热切换
│   ├── environment/              # 执行环境与 OS 沙箱
│   │   ├── base.py               # 异常与抽象接口
│   │   ├── local.py              # LocalWorkspaceEnv（路径防逃逸、线程目录、快照回滚）
│   │   └── sandbox.py            # BwrapSandboxDriver 与 HostProcessDriver
│   └── extensions/               # 7 大内置扩展
│       ├── workspace.py          # 文件读写、搜索、回滚、exec_bash 工具集
│       ├── hitl.py               # GovernanceHitlExtension（策略门控、审批解析、外操对账）
│       ├── skills.py             # SkillExtension（不可变快照、渐进披露）
│       ├── mcp.py                # McpExtension（单服隔离、延迟激活、schema_hash 防篡改）
│       ├── memory/               # MemoryExtension（FTS5 + 衰减 + 离锁蒸馏 + 反思）
│       ├── subagents.py          # SubagentExtension（并行委派、manifest 封存、3 态检查）
│       └── telemetry.py          # TelemetryExtension（严格白名单脱敏 NDJSON）
├── service/app/                  # FastAPI HTTP/SSE 服务层
│   ├── main.py                   # 路由注册与 Lifespan 管理
│   ├── runtime.py                # ServiceRuntimeManager 与 PrineServiceController
│   └── schemas.py                # REST 请求体 Pydantic Schema
├── web/                          # Next.js 15 + React 19 前端应用
│   ├── app/                      # App Router 页面、全局样式、favicon 与 /prine-api 代理
│   ├── components/               # Sidebar, ChatStage, CompanionPanel, DecisionCard 等
│   └── lib/                      # api.ts (REST+SSE), theme.ts, trajectory.ts
├── mcps/                         # 本地示例 MCP Server（stdio / Streamable HTTP / SSE）
├── skills/                       # 公共 Skills 目录（含 default_planning/SKILL.md）
├── tests/                        # 分层自动化测试（l0_unit / l1_durable / l2_loop）
├── evaluation/                   # 离线评测框架（case_loader / scorers / runners）
└── docs/development/             # 本套开发者文档
```
