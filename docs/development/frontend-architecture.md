# Web 前端架构与设计系统（`web/`）

Prine Web 基于 **Next.js 15（App Router）+ React 19 + TypeScript 5.8** 构建，零重型 UI 框架依赖，采用定制的 **Dots × Muse 桌面级设计系统**（原生 CSS Design Tokens + 轻量 SVG 图标 + `react-markdown` + `remark-gfm`）。

---

## 1. 界面信息架构与空间布局

Prine Web 在标准桌面分辨率（`1920×1080` / `1440×900`）下采用 **三段式呼吸感桌面壳层**：

```text
┌────┬──────────────┬────────────────────────────────────────┬──────────────────────┐
│ 56 │  248px (可折) │           居中主舞台 (flex: 1)         │   348px 悬浮浮卡     │
│ px │              │                                        │  CompanionPanel      │
│ 图 │  Chats 抽屉   │  [无硬边顶部渐变 + 居中 AgentOrb 锚点]   │  ┌────────────────┐  │
│ 标 │  - 搜索/⌘K   │                                        │  │ AgentOrb + 状态 │  │
│ 轨 │  - 待你确认   │  居中时间戳 · 柔灰 Agent 气泡 · 浅色用户  │  │ [动态|审批|状态|审计] │
│    │  - 进行中     │  L1 过程胶囊 -> L2 步骤 & 内联 Diff     │  │                │  │
│    │  - 最近对话   │  高信任 Muse 审批卡 DecisionCard        │  │  ✓ 里程碑时间线  │  │
│    │              │                                        │  │  / KERNEL&CONTEXT│  │
│    │  底部模型状态  │  [ + | 超薄单行全圆角药丸输入条 | ↑ ]    │  │  / L3 深度审计   │  │
└────┴──────────────┴────────────────────────────────────────┴──────────────────────┘
```

- **宽屏（`> 1180px`）**：伴随面板作为右侧圆角悬浮浮卡（`margin: 14px; border-radius: 22px`）与对话同屏并存；
- **中屏 / 窄屏（`<= 1180px` / `<= 960px`）**：伴随面板自动切换为 `position: fixed` 右侧浮层，左侧抽屉与右侧面板互斥展开，避免挤压中间阅读列；
- **进入 `Capabilities` 能力舱时**：自动隐藏右侧伴随面板，提供整页清爽的模块化配置空间。

---

## 2. 模块清单与职责划分

### 2.1 数据与领域层（`web/lib/`）

| 文件 | 核心职责 |
|---|---|
| `web/lib/api.ts` | 强类型 REST 客户端（全部请求统一走 `/prine-api/api/v1/*`）+ 指数退避自动重连 SSE 客户端 `subscribeConversationEvents()` |
| `web/lib/theme.ts` | `Warm Paper`（`light`）/ `Deep Ink`（`dark`）双主题、6 套 Dots **Accent Spill** 调色板（`cobalt` / `sage` / `amber` / `terracotta` / `plum` / `graphite`）与 `localStorage`（`prine.ui.prefs.v1`）持久化 |
| `web/lib/trajectory.ts` | 核心前端领域转换层：<br>• `buildChatSegments()`：将平铺轨迹聚合成 L1/L2 `ChatSegment`（用户消息、助手回复+可折叠过程步骤、压缩分割线）；<br>• `buildCompanionMilestones()`：提炼按 `Today / Yesterday` 分组的单色 `✓` 里程碑流；<br>• `deriveUsageStats()`：优先读取后端 `conversation.usage`，为空时自动从轨迹 `meta.usage` 回退聚合 Token 与 KV Cache；<br>• `humanizeToolName()`、`formatChatTimestamp()`、`formatShortTime()` |

### 2.2 根状态编排（`web/app/page.tsx`）

`PrineApp` 是单一数据源协调者，集中管理：
- 全局配置与健康态：`health`、`modelSettings`、`mcpCatalog`、`prefs`（主题/主色/Agent 名称）；
- 会话与轨迹态：`conversations`、`activeConvId`、`activeConv`、`entries`、游标分页（`hasMore` / `nextBeforeSeq`）；
- 流式实时态：`streamingText`、`streamingThinking`、`inFlightTools`；
- 布局与导航态：`activeTab`（`threads` / `activity` / `capabilities`）、`drawerOpen`、`companionOpen`、`companionTab`（`activity` / `approvals` / `status` / `audit`）、`paletteOpen`；
- 全局快捷键：`⌘K / Ctrl+K` 开关命令面板，`⌘. / Ctrl+.` 开关右侧伴随与审计面板，`Esc` 关闭浮层。

### 2.3 核心 UI 组件（`web/components/`）

| 组件 | 设计角色与关键交互 |
|---|---|
| `Sidebar.tsx` | `56px` 图标主轨 + `248px` 无硬边柔灰会话抽屉；按 `待你确认`（琥珀置顶）→ `进行中` → `最近对话` 分组，支持实时过滤、新建、删除与底栏模型快捷跳转 |
| `ChatStage.tsx` | 无硬边顶部渐变浮层（收起抽屉时呈现 `≡ Chats` 胶囊、居中轻量 `AgentOrb` 锚点）、IM 时间戳与气泡流、L1 过程胶囊展开 L2 步骤/内联 Diff/子代理检查徽章、以及 `52px` 超薄药丸输入栏与 `+` 向上浮出能力菜单（风格/模型/`/compact`/MCP 速览） |
| `CompanionPanel.tsx` | 顶部居中 `AgentOrb + 名称 + 实时状态点` + 4 等宽胶囊图标 Tab：`Activity`（单色 `✓` 里程碑流）、`Approvals`（待审批 + 历史决策）、`Status`（Muse 同款深红 `KERNEL` 与深钴蓝 `CONTEXT` 实体收藏卡 + 快捷 6 色圆点）、`Audit`（嵌入式 L3 深度审计） |
| `DecisionCard.tsx` | 高信任审批/澄清卡：纯白大圆角高浮影无告警硬框、主谓宾权限意图句（如 `Prine 想要执行「写入文件」`）、可折叠参数 JSON、全宽胶囊主按钮 `批准本次` + 中性次按钮 `本会话同类放行` / `拒绝` |
| `AuditSheet.tsx` | 支持独立抽屉与 `embedded` 嵌入双模式：提供 `概览 / Raw JSON` 切换、带降级回退的安全剪贴板复制、精确耗时、四维 Token 分桶网格、Unified Diff 高亮与 `$ref` Blob 分页回读 |
| `ActivityView.tsx` | 全屏工程师可观测视图：顶部 4 张遥测卡（累计 Token / KV Cache 命中率 / 上下文水位+手动精炼 / 沙箱与活跃延迟工具）、`全部 / 模型轨迹 / 系统行为` 过滤、关键词搜索、尾追踪与 `before_seq` 历史分页 |
| `CapabilitiesView.tsx` | 模块化能力控制中心（4 张大卡）：身份与 6 色 Accent Spill、多协议模型网关热切换（OpenAI Responses / OpenAI 兼容 / Anthropic Claude 预设 + 临时内存 Key + 可选写回 `config.yaml`）、MCP 服务状态与原子热重载、运行时与安全边界概览 |
| `CommandPalette.tsx` | `⌘K` 全局命令与会话快速检索浮卡，支持 `ArrowUp` / `ArrowDown` / `Enter` / `Esc` 全键盘操作 |
| `AgentOrb.tsx` | 纯 SVG 动态几何生命体，通过 CSS 变量实时响应 6 套 Accent Spill 主色与 `idle / thinking / working / waiting / error` 5 种生命态 |

---

## 3. 三层渐进披露（Progressive Disclosure）实现

Prine Web 通过三层披露同时满足“日常极简阅读”与“工程师深度排错”：

1. **Layer 1（对话默认层）**：思考与工具调用全部折叠为单行安静胶囊（如 `✓ 1 项操作 · 5.1s ▾`），正文保持纯粹 IM 气泡阅读体验。
2. **Layer 2（过程展开层）**：点击 L1 胶囊原地展开结构化步骤时间线，直接呈现工具耗时、彩色内联 Unified Diff、子代理三态检查徽章与 `$ref` 标签；同时右侧 `CompanionPanel` 的 `Activity` Tab 持续呈现单色 `✓` 里程碑流。
3. **Layer 3（深度审计层）**：点击任意步骤的 `审计 →`、压缩分割线或 Activity 节点，自动切入右侧 `Audit` Tab，展示真实毫秒耗时、四维 Token 分桶、完整三通道 Payload、`$ref` Blob 原文分页与一键复制 Raw JSON。

---

## 4. Design System Tokens（`web/app/globals.css`）

- **画布基调**：浅色 Warm Paper 使用 `#FCFCFC` 画布 + `#F7F7F7` 侧栏 + `#F2F2F3` Agent 气泡 + `rgba(0,0,0,0.045)` 无边框柔灰输入底；深色 Deep Ink 使用 `#0C0E12` 画布 + `#111319` 侧栏 + `#1A1E28` Agent 气泡，并通过 `color-scheme: light / dark` 与细自定义滚动条保证明暗模式视觉完全统一。
- **Accent Spill 机制**：通过根元素 `<html data-theme="..." data-accent="...">` 动态切换 `--accent`、`--accent-ink`、`--accent-soft`、`--accent-border`、`--orb-from`、`--orb-to` 6 个核心 Token，自动浸润生命体、发送圆键、用户气泡、聚焦环与选中态。
- **扩展样式约定**：优先复用现有 CSS 变量，不硬编码十六进制色值；新增卡片/表单输入遵循“柔灰底面 + 轻阴影 + 少硬边框”原则，并同步检查暗色模式与 `1024px` / `768px` 窄屏响应式表现。
