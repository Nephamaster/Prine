# Prine / Falco v2 (Falco Next)

Prine v2 是一个基于纯 Python `asyncio` 打造的**极简持久微内核 + 可组合扩展（Microkernel + Composable Extensions）** Agent Runtime。

## 核心架构特性

- **零 LangGraph / 零 LangChain 依赖**：自研异步持久微内核（Transcript + Atomic Commit + `LoopDriver` + 8 Lifecycle Hooks + Durable Wait），LLM 直连原生 `AsyncOpenAI` SDK，MCP 直连官方 `mcp` Python SDK。
- **双 SQLite WAL + 内容寻址 Blob 存储**：
  - `.falco/runtime.sqlite`：会话、Transcript、系统行为轨迹（`model_visible=0`）、文档状态、幂等 `submissions`、持久化 `waits`、`external_operations` 账本与启动 `reconcile_crash_tail()`。
  - `.falco/memory.sqlite`：跨会话长期记忆（Daily Episodes + Evergreen 槽位演进 `ADD/UPDATE/SUPERSEDE` + 独立 Reflexion 治理 + FTS5 BM25 与可选本地向量 RRF 融合）。
  - `.falco/blobs/<sha256>`：超长工具输出自动外置（`$ref:<id>` 自动解引用与 `read_evidence` 分页回读）与文件写前精确回滚快照。
- **Cache-First 四段上下文 + Region-Boundary Compaction**：
  - 静态前缀严格无秒级时间戳污染；状态变更通过追加式 `system_delta` 记录。
  - 双阈值异步后台/硬压缩，切点严守原子区域边界（绝不拆散 `assistant(tool_calls) + tool_results` 配对），并附带 `stale` 保护与 `RequestView` 2 次自愈收缩。
- **轻量 OS 沙箱（Linux Bubblewrap `bwrap`）与三级治理 HITL**：
  - `LocalWorkspaceEnv` 统一 `realpath` 路径/符号链接守卫；`exec_bash` 默认优先启用 `bwrap` 命名空间隔离（无 `bwrap` 时 fail-closed）。
  - `low / medium / high` 三级治理策略 + Session Grant + 外部操作防盲重放对账（`outcome_unknown`）。
- **可逆插件作用域（Disposable Scope）+ 双重看门狗**：
  - `ExtensionRegistry` 支持 `install / uninstall / reload` 原子回滚与 `ScopedView` 会话级隔离。
  - 拆分 `ttft_timeout_s` 与 `stream_idle_timeout_s` 的流看门狗 + 连续相同工具错误熔断的停滞看门狗。
- **Chat + Trajectory & System Behavior DevTools**：
  - FastAPI Commit-Driven 真 SSE 事件流（`/api/v1/conversations/{id}/events`）与游标分页轨迹接口（`/api/v1/conversations/{id}/trajectory?before_seq=`）。
  - Next.js 双视图工作台：Chat 对话 + Trajectory 时间线账本 + Record Inspector（Token 分桶、真实耗时、Diff 高亮、`$ref` Blob 预览）+ Steer / Follow-up / Abort 控制。

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml
```

设置模型 API Key（按 `config.yaml` 中 `model.api_key_env` 配置）：

```bash
export LLM_API_KEY="your-api-key"
```

### 2. 启动交互式 CLI

```bash
python3 cli.py --config config.yaml --profile default
```

支持命令：`/sessions`, `/new`, `/switch`, `/trace`, `/compact`, `/abort`, `/mcp`, `/reload-mcp`, `/memory <query>`, `/rollback <snapshot_id>`。

### 3. 启动 FastAPI 后端与 Web DevTools

```bash
uvicorn service.app.main:app --host 127.0.0.1 --port 8000
cd web && npm install && npm run dev
```

打开 `http://127.0.0.1:1357` 即可使用 Chat 与 Trajectory DevTools 双视图工作台。

### 4. 运行自动化测试与离线评测

```bash
# 运行全部 L0 / L1 / L2 零费用自动化测试（标准库 unittest，无需外部 API Key）
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p "test_*.py" -v

# 验证 L3 Eval 用例加载与离线 Faux 回归
PYTHONDONTWRITEBYTECODE=1 python3 -m evaluation.runners.run_eval --suite smoke,memory,subagents --dry-run
PYTHONDONTWRITEBYTECODE=1 python3 -m evaluation.runners.run_eval --suite smoke,subagents --faux --no-llm-judge
```
