# Prine 开发者文档总览

欢迎来到 **Prine** 开发者文档中心。本套文档面向初次接触本项目的工程师，目标是帮助你从零理解 Prine 的整体架构、微内核设计、7 大内置扩展、HTTP/SSE 服务接口、Web 前端工程以及本地开发与测试流程，并能迅速上手进行功能迭代。

---

## 1. Prine 是什么？

**Prine** 是一个采用 **微内核 + 可逆扩展（Microkernel + Disposable Extensions）** 架构打造的本地持久个人 AI Agent 运行时与交互工作台，包含：

- **可持久化的 Agent 微内核（`harness/kernel/`）**：基于 SQLite WAL 持久化会话、轨迹、待审批挂起项（Durable Wait）与外部操作状态，内置内容寻址 `BlobStore`（`$ref:<id>` 大输出自动外置）、KV Cache 友好的 Static Frame / Volatile Tail 上下文构建、Region-Boundary 上下文压缩与双看门狗（TTFT / Stream Idle / Stagnation Breaker）。
- **多协议模型网关（`harness/kernel/model_gateway.py`）**：原生支持 **OpenAI Responses API（GPT-6.2+ `/v1/responses`）**、**OpenAI Compatible Chat Completions（vLLM / Qwen / DeepSeek / MiniMax）** 与 **Anthropic Messages API（`/v1/messages`）**，支持运行时热切换与内存临时 API Key 覆写。
- **7 大内置扩展（`harness/extensions/`）**：受控工作区与 `bwrap` OS 沙箱、策略治理与人工审批门控（HITL）、Skills 不可变快照与渐进披露、MCP 单服隔离与原子热重载、三层长期记忆（SQLite FTS5 + 衰减 + 反思治理）、并行子代理委派与机械检查封存、脱敏可观测遥测（Telemetry）。
- **FastAPI 运行时服务与交互式 CLI（`service/`、`cli.py`）**：提供 14 个 REST/SSE 端点（Commit-Driven SSE 事件流、游标分页轨迹、模型热切换、MCP 重载、Blob 切片读取）以及完整本地终端 REPL。
- **Dots × Muse 风格 Web 前端（`web/`）**：基于 Next.js 15 + React 19，采用双轨导航、伴随式 4-Tab 智能体控制面板、三层渐进披露（L1 摘要 → L2 结构化步骤/内联 Diff → L3 深度审计）、Warm Paper / Deep Ink 双主题与 6 套 Accent Spill 主色。

---

## 2. 文档导航与阅读路线

建议按以下顺序阅读，约 30 分钟即可通盘掌握项目全貌：

| 文档 | 核心内容 | 适合读者 |
|---|---|---|
| [01. 整体架构与目录地图](./architecture.md) | 系统分层、端到端请求与事件流（Mermaid 图）、仓库目录职责映射与核心工程不变量 | 所有新加入开发者（必读） |
| [02. 微内核与运行时原理](./kernel-and-runtime.md) | `PrineHarness`、`StandardLoopDriver`、SQLite WAL 6 表结构、`BlobStore` `$ref`、KV Cache 优化、Region Compaction、多协议网关与崩溃恢复 | 后端 / Agent Runtime 开发者 |
| [03. 扩展机制与治理体系](./extensions-and-governance.md) | `ExtensionRegistry` / `DisposableScope` / `ScopedView`、8 个生命周期 Hook、Workspace + `bwrap`、HITL 审批、Skills、MCP、Memory、Subagents、Telemetry | 新增工具、插件与安全策略开发者 |
| [04. 服务层、API 与配置参考](./service-and-api.md) | FastAPI 14 个端点明细、Commit-Driven SSE 帧格式、Next.js `/prine-api` 反向代理、`config.yaml` v3 全量字段与 CLI 命令 | 前后端联调、运维与集成开发者 |
| [05. Web 前端架构与设计系统](./frontend-architecture.md) | Dots × Muse 双轨壳层、`CompanionPanel`、三层渐进披露实现、SSE 状态同步、Design Tokens 与组件扩展规范 | 前端 / UI 开发者 |
| [06. 本地开发、扩展实战与测试指南](./development-and-testing.md) | 环境搭建、手把手新增 Extension/Tool/Gateway/前端模块、L0/L1/L2 单测、Evaluation Runner、浏览器 E2E 测试与排错手册 | 日常开发与提交前验证（必读） |

---

## 3. 五分钟本地跑起来

### 前置依赖
- **Python 3.12+**（仓库当前本地验证环境为 Python 3.14，`requirements.txt` 完整兼容）
- **Node.js 20+**（推荐 Node 22/24，用于 Next.js 15 前端）
- **Linux `bwrap`（bubblewrap）**（可选但强烈推荐；若未安装且配置 `allow_unsandboxed_fallback: false`，`exec_bash` 将按安全默认 Fail-Closed）

### 快速启动步骤

```bash
# 1. 安装 Python 依赖
python3 -m venv env
source env/bin/activate
pip install -r requirements.txt

# 2. 准备配置文件（如尚无 config.yaml）
cp config.example.yaml config.yaml
# 按你的模型提供商设置对应环境变量，例如：
export OPENAI_API_KEY="sk-..."   # 或 LLM_API_KEY / ANTHROPIC_API_KEY

# 3. 终端 1：启动后端 API 服务（默认端口 8000）
uvicorn service.app.main:app --host 0.0.0.0 --port 8000 --reload

# 4. 终端 2：安装并启动 Web 前端（默认端口 1357）
cd web
npm install
npm run dev
```

启动后访问 **http://127.0.0.1:1357**，或在另一终端直接运行交互式 CLI：

```bash
python3 cli.py
```

### 一键验证当前代码库健康度

```bash
# 后端全量 L0/L1/L2 单元与集成测试（完全离线，约 1.5s）
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p "test_*.py" -v

# 离线评测套件自检（FauxModelGateway，无需外部 API Key）
PYTHONDONTWRITEBYTECODE=1 python3 -m evaluation.runners.run_eval --suite smoke --faux

# 前端 TypeScript 类型检查
cd web && ./node_modules/.bin/tsc --noEmit
```
