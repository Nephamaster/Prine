"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ConversationSummary,
  HealthResponse,
  McpCatalogResponse,
  ModelSettings,
  TrajectoryEntry,
  WaitRecord,
  createConversation,
  deleteConversation,
  fetchHealth,
  fetchMcpCatalog,
  fetchModelSettings,
  fetchTrajectory,
  getConversation,
  listConversations,
  resolveWait,
  submitMessage,
  subscribeConversationEvents,
  triggerAbort,
  triggerCompact,
} from "../lib/api";
import { McpCatalogModal } from "../components/McpCatalogModal";
import { ModelSettingsModal } from "../components/ModelSettingsModal";
import { InFlightTool, RecordInspector } from "../components/RecordInspector";
import { TrajectoryView } from "../components/TrajectoryView";

const DEFAULT_API_BASE = "/falco-api";

const STARTER_PROMPTS = [
  {
    title: "探索工作区",
    desc: "列出当前目录并总结项目结构",
    prompt: "列出当前 workspace 目录文件，并简要说明你看到的目录结构。",
  },
  {
    title: "测试 MCP 工具发现",
    desc: "通过 tool_search 按需激活延迟 MCP 工具",
    prompt: "请使用 tool_search 搜索可用的 MCP 工具，并告诉我发现了哪些工具。",
  },
  {
    title: "安全编辑与快照回滚",
    desc: "演示 HITL 审批与写前 Blob 快照机制",
    prompt: "在 workspace 下新建一个 demo_note.md 文件，写入三行 Falco v2 架构亮点。",
  },
  {
    title: "并行子代理调研",
    desc: "单步并行派发 delegate_subagent 与三态检查",
    prompt: "委派一个子代理检查当前工作区，并生成简短报告汇总给我。",
  },
];

export default function HomePage() {
  const [apiBase] = useState(DEFAULT_API_BASE);
  const [theme, setTheme] = useState<"dark" | "light">("dark");
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [inspectorOpen, setInspectorOpen] = useState(false);

  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [modelSettings, setModelSettings] = useState<ModelSettings | null>(null);
  const [mcpCatalog, setMcpCatalog] = useState<McpCatalogResponse | null>(null);
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [convSearch, setConvSearch] = useState("");
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [activeConv, setActiveConv] = useState<ConversationSummary | null>(null);

  const [entries, setEntries] = useState<TrajectoryEntry[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [nextBeforeSeq, setNextBeforeSeq] = useState<number | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);

  const [viewMode, setViewMode] = useState<"chat" | "trajectory">("chat");
  const [includeSystem, setIncludeSystem] = useState(true);
  const [selectedEntry, setSelectedEntry] = useState<TrajectoryEntry | null>(null);
  const [selectedInFlight, setSelectedInFlight] = useState<InFlightTool | null>(null);

  const [modelModalOpen, setModelModalOpen] = useState(false);
  const [mcpModalOpen, setMcpModalOpen] = useState(false);
  const [responseStyle, setResponseStyle] = useState<"natural" | "concise" | "detailed">("natural");

  const [streamingText, setStreamingText] = useState("");
  const [streamingThinking, setStreamingThinking] = useState("");
  const [inFlightTools, setInFlightTools] = useState<InFlightTool[]>([]);
  const [inputText, setInputText] = useState("");
  const [clarifyInputs, setClarifyInputs] = useState<Record<string, string>>({});
  const [toast, setToast] = useState<{ kind: "error" | "ok"; text: string } | null>(null);

  const chatEndRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
  }, [theme]);

  const showToast = useCallback((kind: "error" | "ok", text: string) => {
    setToast({ kind, text });
  }, []);

  const refreshMeta = useCallback(async () => {
    try {
      const [h, listRes, mCfg, mcp] = await Promise.all([
        fetchHealth(apiBase),
        listConversations(apiBase),
        fetchModelSettings(apiBase).catch(() => null),
        fetchMcpCatalog(apiBase).catch(() => null),
      ]);
      setHealth(h);
      setConversations(listRes.conversations || []);
      if (mCfg) setModelSettings(mCfg);
      if (mcp) setMcpCatalog(mcp);
      setActiveConvId((prev) => prev || listRes.conversations[0]?.conversation_id || null);
    } catch (err) {
      showToast("error", err instanceof Error ? err.message : String(err));
    }
  }, [apiBase, showToast]);

  useEffect(() => {
    void refreshMeta();
  }, [refreshMeta]);

  useEffect(() => {
    if (!activeConvId) return;
    setStreamingText("");
    setStreamingThinking("");
    setInFlightTools([]);
    setSelectedEntry(null);
    setSelectedInFlight(null);

    const unsubscribe = subscribeConversationEvents(
      apiBase,
      activeConvId,
      (eventType, data) => {
        if (eventType === "snapshot") {
          const conv = data.conversation as ConversationSummary | undefined;
          const traj = data.trajectory as
            | { entries?: TrajectoryEntry[]; has_more?: boolean; next_before_seq?: number | null }
            | undefined;
          if (conv) setActiveConv(conv);
          if (traj) {
            setEntries(traj.entries || []);
            setHasMore(Boolean(traj.has_more));
            setNextBeforeSeq(traj.next_before_seq ?? null);
          }
          return;
        }

        if (eventType === "text_delta") {
          const d = (data.payload as { delta?: string } | undefined)?.delta;
          if (d) setStreamingText((prev) => prev + d);
          return;
        }

        if (eventType === "thinking_delta") {
          const d = (data.payload as { delta?: string } | undefined)?.delta;
          if (d) setStreamingThinking((prev) => prev + d);
          return;
        }

        if (eventType === "tool_start") {
          const p = (data.payload as Record<string, unknown>) || {};
          const tcid = String(p.tool_call_id || "");
          if (tcid) {
            setInFlightTools((prev) => [
              ...prev.filter((x) => x.tool_call_id !== tcid),
              {
                tool_call_id: tcid,
                tool_name: String(p.tool_name || "tool"),
                turn_id: (data.turn_id as string | null) ?? null,
                started_at: Date.now(),
                arguments_preview: p.arguments_preview as Record<string, unknown> | undefined,
              },
            ]);
          }
          return;
        }

        if (eventType === "tool_end") {
          const p = (data.payload as Record<string, unknown>) || {};
          const tcid = String(p.tool_call_id || "");
          setInFlightTools((prev) => prev.filter((x) => x.tool_call_id !== tcid));
          return;
        }

        if (eventType === "usage_update") {
          const u = data.payload as ConversationSummary["usage"];
          setActiveConv((prev) => (prev ? { ...prev, usage: u } : prev));
          return;
        }

        if (
          eventType === "user_entry" ||
          eventType === "assistant_entry" ||
          eventType === "tool_result_entry" ||
          eventType === "system_behavior" ||
          eventType === "compaction" ||
          eventType === "wait_created" ||
          eventType === "wait_resolved"
        ) {
          const entry = data.payload as unknown as TrajectoryEntry;
          if (entry && typeof entry.seq === "number") {
            setEntries((prev) =>
              prev.some((e) => e.entry_id === entry.entry_id)
                ? prev
                : [...prev, entry].sort((a, b) => a.seq - b.seq)
            );
          }
          if (eventType === "assistant_entry") {
            setStreamingText("");
            setStreamingThinking("");
          }
          if (eventType === "wait_created" || eventType === "wait_resolved") {
            void getConversation(apiBase, activeConvId)
              .then((c) => setActiveConv(c))
              .catch(() => null);
            void refreshMeta();
          }
          return;
        }

        if (eventType === "turn_done" || eventType === "turn_cancelled") {
          setStreamingText("");
          setStreamingThinking("");
          setInFlightTools([]);
          void getConversation(apiBase, activeConvId)
            .then((c) => setActiveConv(c))
            .catch(() => null);
          void refreshMeta();
          return;
        }

        if (eventType === "error") {
          const p = (data.payload as { error_code?: string; message?: string }) || {};
          showToast("error", `${p.error_code || "ERROR"}: ${p.message || "Unknown runtime error"}`);
          setStreamingText("");
          setStreamingThinking("");
          setInFlightTools([]);
          void getConversation(apiBase, activeConvId)
            .then((c) => setActiveConv(c))
            .catch(() => null);
        }
      },
      (err) => showToast("error", err.message)
    );

    return unsubscribe;
  }, [apiBase, activeConvId, refreshMeta, showToast]);

  useEffect(() => {
    if (viewMode === "chat") {
      chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }, [entries.length, streamingText, viewMode]);

  async function handleNewConversation() {
    try {
      const conv = await createConversation(apiBase, "");
      setConversations((prev) => [conv, ...prev]);
      setActiveConvId(conv.conversation_id);
      setActiveConv(conv);
      setEntries([]);
      setViewMode("chat");
      textareaRef.current?.focus();
    } catch (err) {
      showToast("error", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleDeleteConversation(cid: string) {
    try {
      await deleteConversation(apiBase, cid);
      const remaining = conversations.filter((c) => c.conversation_id !== cid);
      setConversations(remaining);
      if (activeConvId === cid) {
        setActiveConvId(remaining[0]?.conversation_id ?? null);
        setActiveConv(null);
        setEntries([]);
      }
    } catch (err) {
      showToast("error", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleLoadOlder() {
    if (!activeConvId || nextBeforeSeq == null || loadingOlder) return;
    setLoadingOlder(true);
    try {
      const page = await fetchTrajectory(apiBase, activeConvId, {
        beforeSeq: nextBeforeSeq,
        limit: 50,
        includeSystem: true,
      });
      setEntries((prev) => {
        const ids = new Set(prev.map((e) => e.entry_id));
        const prepended = page.entries.filter((e) => !ids.has(e.entry_id));
        return [...prepended, ...prev].sort((a, b) => a.seq - b.seq);
      });
      setHasMore(page.has_more);
      setNextBeforeSeq(page.next_before_seq);
    } finally {
      setLoadingOlder(false);
    }
  }

  async function handleSubmit(mode: "steer" | "follow_up", overrideText?: string) {
    const text = (overrideText ?? inputText).trim();
    if (!text) return;
    setToast(null);

    let targetId = activeConvId;
    if (!targetId) {
      const created = await createConversation(apiBase, text.slice(0, 48));
      setConversations((prev) => [created, ...prev]);
      setActiveConvId(created.conversation_id);
      setActiveConv(created);
      targetId = created.conversation_id;
    }

    if (overrideText === undefined) setInputText("");
    try {
      await submitMessage(apiBase, targetId, {
        content: text,
        whenBusy: mode,
        responseStyle,
      });
      setActiveConv((prev) => (prev ? { ...prev, status: "running" } : prev));
    } catch (err) {
      showToast("error", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleCompact() {
    if (!activeConvId) return;
    try {
      const res = await triggerCompact(apiBase, activeConvId);
      if (res.compacted) {
        showToast("ok", "已完成一次 Region-Boundary 上下文压缩。");
      } else {
        showToast("ok", "当前上下文较短，无需压缩。");
      }
    } catch (err) {
      showToast("error", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleResolveWait(
    wait: WaitRecord,
    decision: "approve" | "deny" | "answer",
    sessionGrant = false
  ) {
    if (!activeConvId) return;
    try {
      await resolveWait(apiBase, activeConvId, wait.wait_id, {
        decision,
        sessionGrant,
        answer: decision === "answer" ? clarifyInputs[wait.wait_id] || "" : undefined,
      });
    } catch (err) {
      showToast("error", err instanceof Error ? err.message : String(err));
    }
  }

  function inspectEntry(e: TrajectoryEntry) {
    setSelectedInFlight(null);
    setSelectedEntry(e);
    setInspectorOpen(true);
  }

  function inspectInFlight(t: InFlightTool) {
    setSelectedEntry(null);
    setSelectedInFlight(t);
    setInspectorOpen(true);
  }

  const filteredConversations = useMemo(() => {
    const q = convSearch.trim().toLowerCase();
    if (!q) return conversations;
    return conversations.filter(
      (c) =>
        (c.title || "").toLowerCase().includes(q) ||
        c.conversation_id.toLowerCase().includes(q)
    );
  }, [conversations, convSearch]);

  const chatEntries = useMemo(
    () =>
      entries.filter(
        (e) => e.kind === "user" || e.kind === "assistant" || e.kind === "tool_result"
      ),
    [entries]
  );

  const systemEventCount = useMemo(
    () => entries.filter((e) => !e.model_visible).length,
    [entries]
  );

  const usageTotal = activeConv?.usage?.total;
  const totalTokens = usageTotal
    ? usageTotal.input_uncached +
      usageTotal.input_cache_read +
      usageTotal.input_cache_write +
      usageTotal.output_tokens
    : 0;
  const kvHitPct = ((activeConv?.usage?.kv_cache_hit_ratio ?? 0) * 100).toFixed(1);
  const ctxTokens = activeConv?.usage?.last_context_tokens ?? 0;
  const blockingLimit = health?.compaction_thresholds?.blocking_tokens ?? 36000;
  const watermarkPct = Math.min(100, Math.round((ctxTokens / Math.max(1, blockingLimit)) * 100));
  const isBusy = activeConv?.status === "running";
  const pendingWaits = activeConv?.pending_waits || [];

  const mcpServers = mcpCatalog?.servers || [];
  const mcpConnected = mcpServers.filter((s) => s.status === "connected").length;
  const showInspector = inspectorOpen || viewMode === "trajectory";

  return (
    <div className={`studio-shell ${sidebarOpen ? "" : "sidebar-collapsed"}`}>
      {/* Left Navigation Sidebar */}
      <aside className="studio-sidebar">
        <div className="sidebar-brand-bar">
          <div className="brand-lockup">
            <span className="brand-mark">F</span>
            <div className="brand-copy">
              <strong>Falco Studio</strong>
              <span>
                <i className={`dot ${health?.sqlite_ok ? "dot-green" : "dot-amber"}`} />
                {health ? `${health.profile} · v2` : "连接中..."}
              </span>
            </div>
          </div>
          <button
            type="button"
            className="btn-icon-solid"
            title="新建会话"
            onClick={() => void handleNewConversation()}
          >
            ＋
          </button>
        </div>

        <div className="sidebar-search-wrap">
          <input
            type="search"
            className="sidebar-search"
            value={convSearch}
            onChange={(e) => setConvSearch(e.target.value)}
            placeholder="搜索会话..."
          />
        </div>

        <div className="conv-list">
          {filteredConversations.length === 0 ? (
            <div className="conv-empty">暂无历史会话，点击右上角 ＋ 创建</div>
          ) : (
            filteredConversations.map((c) => {
              const active = c.conversation_id === activeConvId;
              return (
                <div
                  key={c.conversation_id}
                  className={`conv-item ${active ? "active" : ""}`}
                  onClick={() => setActiveConvId(c.conversation_id)}
                >
                  <div className="conv-item-top">
                    <span className={`dot dot-status-${c.status}`} />
                    <span className="conv-title">
                      {c.title || `会话 ${c.conversation_id.slice(0, 10)}`}
                    </span>
                    <button
                      type="button"
                      className="conv-del"
                      title="删除会话"
                      onClick={(e) => {
                        e.stopPropagation();
                        void handleDeleteConversation(c.conversation_id);
                      }}
                    >
                      ✕
                    </button>
                  </div>
                  <div className="conv-sub">
                    <span>{c.status}</span>
                    <span className="num-font">
                      {new Date(c.updated_at * 1000).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                      })}
                    </span>
                  </div>
                </div>
              );
            })
          )}
        </div>

        {/* Bottom Control Cards */}
        <div className="sidebar-controls">
          <button
            type="button"
            className="control-card"
            onClick={() => setModelModalOpen(true)}
          >
            <div className="control-card-head">
              <span className="control-label">模型与协议</span>
              <span
                className={`dot ${modelSettings?.api_key_configured ? "dot-green" : "dot-amber"}`}
                title={modelSettings?.api_key_configured ? "API Key 已就绪" : "未检测到 API Key"}
              />
            </div>
            <div className="control-card-val">
              <strong>{modelSettings?.id || health?.model || "未配置"}</strong>
              <code>{modelSettings?.resolved_api || health?.model_api || "auto"}</code>
            </div>
          </button>

          <button
            type="button"
            className="control-card"
            onClick={() => setMcpModalOpen(true)}
          >
            <div className="control-card-head">
              <span className="control-label">MCP 扩展</span>
              <span className="mono-tag num-font">
                {mcpConnected}/{mcpServers.length} 在线
              </span>
            </div>
            <div className="control-card-sub">点击查看工具目录与原子热重载</div>
          </button>

          <div className="sidebar-bottom-bar">
            <button
              type="button"
              className="btn-ghost-xs full-w"
              onClick={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
            >
              {theme === "dark" ? "☀ 切换浅色 Paper" : "☾ 切换深色 Obsidian"}
            </button>
          </div>
        </div>
      </aside>

      {/* Main Workspace */}
      <main className="studio-main">
        {/* Top Precision Telemetry Bar */}
        <header className="studio-topbar">
          <div className="topbar-left">
            <button
              type="button"
              className="icon-btn"
              title={sidebarOpen ? "收起侧栏" : "展开侧栏"}
              onClick={() => setSidebarOpen((v) => !v)}
            >
              ☰
            </button>

            <div className="segmented-nav">
              <button
                type="button"
                className={viewMode === "chat" ? "active" : ""}
                onClick={() => setViewMode("chat")}
              >
                Chat 对话
              </button>
              <button
                type="button"
                className={viewMode === "trajectory" ? "active" : ""}
                onClick={() => setViewMode("trajectory")}
              >
                Trajectory DevTools
                {systemEventCount > 0 && (
                  <span className="nav-badge num-font">{systemEventCount}</span>
                )}
              </button>
            </div>
          </div>

          <div className="topbar-metrics">
            <div className="metric-pill" title="本会话累计消耗 Token">
              <span>Tokens</span>
              <strong className="num-font">{totalTokens.toLocaleString()}</strong>
            </div>
            <div className="metric-pill" title="Prompt Prefix KV Cache 命中率">
              <span>KV Cache</span>
              <strong className="num-font text-green">{kvHitPct}%</strong>
            </div>
            <div className="metric-pill watermark-pill" title={`当前上下文约 ${ctxTokens} / ${blockingLimit} tokens`}>
              <span>Ctx {watermarkPct}%</span>
              <div className="watermark-track">
                <div className="watermark-fill" style={{ width: `${watermarkPct}%` }} />
              </div>
            </div>
            <div className="metric-pill" title="当前命令沙箱模式">
              <span>Sandbox</span>
              <code>{activeConv?.sandbox_mode || health?.sandbox_mode || "auto"}</code>
            </div>

            <div className="topbar-actions">
              {activeConvId && (
                <button
                  type="button"
                  className="btn-ghost-xs"
                  onClick={() => void handleCompact()}
                >
                  /compact
                </button>
              )}
              <button
                type="button"
                className={`btn-ghost-xs ${showInspector ? "active-outline" : ""}`}
                onClick={() => setInspectorOpen((v) => !v)}
              >
                Inspector
              </button>
            </div>
          </div>
        </header>

        {toast && (
          <div className={`toast-bar ${toast.kind === "error" ? "toast-err" : "toast-ok"}`}>
            <span>{toast.text}</span>
            <button type="button" className="icon-btn" onClick={() => setToast(null)}>
              ✕
            </button>
          </div>
        )}

        <div className="studio-stage">
          {viewMode === "chat" ? (
            <section className="chat-stage">
              <div className="chat-scroll">
                <div className="chat-column">
                  {chatEntries.length === 0 && !streamingText && !streamingThinking && inFlightTools.length === 0 ? (
                    <div className="welcome-hero">
                      <div className="hero-badge">FALCO NEXT · DURABLE MICROKERNEL</div>
                      <h1>准备好开始协作</h1>
                      <p>
                        当前模型{" "}
                        <button
                          type="button"
                          className="inline-link-chip"
                          onClick={() => setModelModalOpen(true)}
                        >
                          {modelSettings?.id || health?.model || "未配置"} ·{" "}
                          {modelSettings?.resolved_api || health?.model_api || "auto"}
                        </button>
                        ，支持多协议热切换、原生审批门控与实时轨迹检视。
                      </p>

                      <div className="starter-grid">
                        {STARTER_PROMPTS.map((item) => (
                          <button
                            key={item.title}
                            type="button"
                            className="starter-card"
                            onClick={() => void handleSubmit("follow_up", item.prompt)}
                          >
                            <strong>{item.title}</strong>
                            <span>{item.desc}</span>
                          </button>
                        ))}
                      </div>
                    </div>
                  ) : (
                    <>
                      {chatEntries.map((e) => {
                        if (e.kind === "user") {
                          return (
                            <div key={e.entry_id} className="msg-row msg-row-user">
                              <div className="user-bubble">
                                {e.payload.mode === "steer" && (
                                  <span className="steer-tag">STEER</span>
                                )}
                                <div className="user-text">{String(e.payload.content || "")}</div>
                              </div>
                            </div>
                          );
                        }

                        if (e.kind === "assistant") {
                          const thinking = String(e.payload.thinking || "");
                          const content = String(e.payload.content || "");
                          const tcs =
                            (e.payload.tool_calls as Array<{ call_id: string; name: string }>) || [];
                          const dur =
                            typeof e.meta?.duration_ms === "number"
                              ? `${(e.meta.duration_ms / 1000).toFixed(2)}s`
                              : null;

                          return (
                            <article key={e.entry_id} className="msg-row msg-row-assistant">
                              <div className="assistant-avatar">F</div>
                              <div className="assistant-body">
                                <div className="assistant-meta">
                                  <strong>Falco</strong>
                                  {dur && <span className="num-font muted-copy">{dur}</span>}
                                  <button
                                    type="button"
                                    className="meta-inspect-btn"
                                    onClick={() => inspectEntry(e)}
                                  >
                                    #{e.seq} 检视
                                  </button>
                                </div>

                                {thinking && (
                                  <details className="thinking-disclosure">
                                    <summary>思考过程 (Reasoning)</summary>
                                    <pre>{thinking}</pre>
                                  </details>
                                )}

                                {tcs.length > 0 && (
                                  <div className="tool-chip-strip">
                                    {tcs.map((tc) => (
                                      <span key={tc.call_id} className="tool-call-pill">
                                        ⚙ {tc.name}
                                      </span>
                                    ))}
                                  </div>
                                )}

                                {content && (
                                  <div className="markdown-prose">
                                    <ReactMarkdown remarkPlugins={[remarkGfm]}>
                                      {content}
                                    </ReactMarkdown>
                                  </div>
                                )}
                              </div>
                            </article>
                          );
                        }

                        if (e.kind === "tool_result") {
                          const isErr = Boolean(e.payload.is_error);
                          return (
                            <div key={e.entry_id} className="tool-result-row">
                              <button
                                type="button"
                                className={`tool-result-pill ${isErr ? "err" : ""}`}
                                onClick={() => inspectEntry(e)}
                              >
                                <span className={`tool-state-icon ${isErr ? "err" : "ok"}`}>
                                  {isErr ? "✕" : "✓"}
                                </span>
                                <strong>{String(e.payload.tool_name || "tool")}</strong>
                                {typeof e.meta?.duration_ms === "number" && (
                                  <span className="num-font muted-copy">
                                    {e.meta.duration_ms.toFixed(0)}ms
                                  </span>
                                )}
                                {Boolean(e.payload.blob_ref) && (
                                  <code className="ref-tag">$ref:{String(e.payload.blob_ref)}</code>
                                )}
                                <span className="pill-arrow">→</span>
                              </button>
                            </div>
                          );
                        }

                        return null;
                      })}

                      {(streamingThinking || streamingText || inFlightTools.length > 0) && (
                        <article className="msg-row msg-row-assistant">
                          <div className="assistant-avatar streaming-avatar">F</div>
                          <div className="assistant-body">
                            <div className="assistant-meta">
                              <strong>Falco</strong>
                              <span className="streaming-label">生成中...</span>
                            </div>

                            {streamingThinking && (
                              <details className="thinking-disclosure" open>
                                <summary>正在深度思考...</summary>
                                <pre>{streamingThinking}</pre>
                              </details>
                            )}

                            {inFlightTools.length > 0 && (
                              <div className="tool-chip-strip">
                                {inFlightTools.map((t) => (
                                  <button
                                    key={t.tool_call_id}
                                    type="button"
                                    className="tool-call-pill running"
                                    onClick={() => inspectInFlight(t)}
                                  >
                                    <span className="pulse-dot" />
                                    {t.tool_name}
                                  </button>
                                ))}
                              </div>
                            )}

                            {streamingText && (
                              <div className="markdown-prose">
                                <ReactMarkdown remarkPlugins={[remarkGfm]}>
                                  {streamingText}
                                </ReactMarkdown>
                              </div>
                            )}
                          </div>
                        </article>
                      )}
                    </>
                  )}

                  {/* Durable Wait HITL Governance Cards */}
                  {pendingWaits.map((w) => {
                    const allowGrant = Boolean(w.payload?.allow_session_grant);
                    const options = Array.isArray(w.payload?.options)
                      ? (w.payload.options as string[])
                      : [];
                    const risk = String(
                      (w.payload?.payload as Record<string, unknown> | undefined)?.risk_level ||
                        w.payload?.risk_level ||
                        "medium"
                    ).toUpperCase();
                    return (
                      <div key={w.wait_id} className="hitl-card">
                        <div className="hitl-head">
                          <span className="status-chip chip-amber">
                            {w.kind.toUpperCase()} · {risk}
                          </span>
                          <code>{String(w.payload?.tool_name || "")}</code>
                        </div>
                        <p className="hitl-question">{String(w.payload?.question || "")}</p>
                        {w.kind === "clarification" ? (
                          <div className="hitl-clarify">
                            {options.length > 0 && (
                              <div className="option-strip">
                                {options.map((opt) => (
                                  <button
                                    key={opt}
                                    type="button"
                                    className="btn-ghost-xs"
                                    onClick={() =>
                                      setClarifyInputs((p) => ({ ...p, [w.wait_id]: opt }))
                                    }
                                  >
                                    {opt}
                                  </button>
                                ))}
                              </div>
                            )}
                            <div className="clarify-row">
                              <input
                                type="text"
                                value={clarifyInputs[w.wait_id] || ""}
                                onChange={(e) =>
                                  setClarifyInputs((p) => ({ ...p, [w.wait_id]: e.target.value }))
                                }
                                placeholder="输入澄清答复..."
                              />
                              <button
                                type="button"
                                className="btn-primary-sm"
                                onClick={() => void handleResolveWait(w, "answer")}
                              >
                                提交回答
                              </button>
                            </div>
                          </div>
                        ) : (
                          <div className="hitl-actions">
                            <button
                              type="button"
                              className="btn-approve"
                              onClick={() => void handleResolveWait(w, "approve", false)}
                            >
                              ✓ 批准本次
                            </button>
                            {allowGrant && (
                              <button
                                type="button"
                                className="btn-grant"
                                onClick={() => void handleResolveWait(w, "approve", true)}
                              >
                                ⚡ 本会话同类放行
                              </button>
                            )}
                            <button
                              type="button"
                              className="btn-deny"
                              onClick={() => void handleResolveWait(w, "deny", false)}
                            >
                              ✕ 拒绝
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}

                  <div ref={chatEndRef} />
                </div>
              </div>

              {/* Floating Studio Composer */}
              <div className="composer-dock">
                <div className="composer-card">
                  <textarea
                    ref={textareaRef}
                    rows={2}
                    value={inputText}
                    onChange={(e) => setInputText(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.shiftKey) {
                        e.preventDefault();
                        void handleSubmit(isBusy ? "steer" : "follow_up");
                      }
                    }}
                    placeholder={
                      isBusy
                        ? "任务运行中：Enter 实时 Steer 纠偏，或点击 Follow-up 排队..."
                        : "向 Falco 发送任务指令（Enter 发送 · Shift+Enter 换行）..."
                    }
                  />

                  <div className="composer-bar">
                    <div className="composer-bar-left">
                      <select
                        className="composer-select"
                        value={responseStyle}
                        title="回答风格"
                        onChange={(e) =>
                          setResponseStyle(e.target.value as "natural" | "concise" | "detailed")
                        }
                      >
                        <option value="natural">风格 · 自然</option>
                        <option value="concise">风格 · 精简</option>
                        <option value="detailed">风格 · 详细</option>
                      </select>

                      <button
                        type="button"
                        className="composer-model-btn"
                        onClick={() => setModelModalOpen(true)}
                      >
                        {modelSettings?.id || health?.model || "配置模型"}
                      </button>
                    </div>

                    <div className="composer-bar-right">
                      {isBusy ? (
                        <>
                          <button
                            type="button"
                            className="btn-grant"
                            onClick={() => void handleSubmit("steer")}
                          >
                            Steer 纠偏
                          </button>
                          <button
                            type="button"
                            className="btn-ghost"
                            onClick={() => void handleSubmit("follow_up")}
                          >
                            Follow-up
                          </button>
                          <button
                            type="button"
                            className="btn-deny"
                            onClick={() => activeConvId && void triggerAbort(apiBase, activeConvId)}
                          >
                            Abort
                          </button>
                        </>
                      ) : (
                        <button
                          type="button"
                          className="btn-send"
                          disabled={!inputText.trim()}
                          onClick={() => void handleSubmit("follow_up")}
                        >
                          发送 ↵
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              </div>
            </section>
          ) : (
            <TrajectoryView
              entries={entries}
              inFlightTools={inFlightTools}
              hasMore={hasMore}
              loadingOlder={loadingOlder}
              includeSystem={includeSystem}
              selectedEntryId={selectedEntry?.entry_id ?? null}
              onToggleSystem={setIncludeSystem}
              onLoadOlder={() => void handleLoadOlder()}
              onSelectEntry={inspectEntry}
              onSelectInFlight={inspectInFlight}
            />
          )}

          {showInspector && (
            <RecordInspector
              apiBase={apiBase}
              entry={selectedEntry}
              inFlightTool={selectedInFlight}
              onClose={() => {
                setSelectedEntry(null);
                setSelectedInFlight(null);
                setInspectorOpen(false);
              }}
            />
          )}
        </div>
      </main>

      <ModelSettingsModal
        apiBase={apiBase}
        open={modelModalOpen}
        onClose={() => setModelModalOpen(false)}
        onSaved={(updated) => {
          setModelSettings(updated);
          void refreshMeta();
        }}
      />

      <McpCatalogModal
        apiBase={apiBase}
        open={mcpModalOpen}
        onClose={() => setMcpModalOpen(false)}
        onReloaded={(cat) => setMcpCatalog(cat)}
      />
    </div>
  );
}
