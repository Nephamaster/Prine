"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ConversationSummary,
  HealthResponse,
  McpCatalogResponse,
  TrajectoryEntry,
  WaitRecord,
  createConversation,
  deleteConversation,
  fetchHealth,
  fetchMcpCatalog,
  fetchTrajectory,
  listConversations,
  reloadMcp,
  resolveWait,
  submitMessage,
  subscribeConversationEvents,
  triggerAbort,
  triggerCompact,
} from "../lib/api";
import { InFlightTool, RecordInspector } from "../components/RecordInspector";
import { TrajectoryView } from "../components/TrajectoryView";

const DEFAULT_API_BASE = "/falco-api";

export default function HomePage() {
  const [apiBase] = useState(DEFAULT_API_BASE);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [mcpCatalog, setMcpCatalog] = useState<McpCatalogResponse | null>(null);
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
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

  // Live streaming ephemeral buffers
  const [streamingText, setStreamingText] = useState("");
  const [streamingThinking, setStreamingThinking] = useState("");
  const [inFlightTools, setInFlightTools] = useState<InFlightTool[]>([]);
  const [inputText, setInputText] = useState("");
  const [clarifyInputs, setClarifyInputs] = useState<Record<string, string>>({});
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  const chatEndRef = useRef<HTMLDivElement | null>(null);

  const refreshSidebar = useCallback(async () => {
    try {
      const [h, listRes, mcp] = await Promise.all([
        fetchHealth(apiBase),
        listConversations(apiBase),
        fetchMcpCatalog(apiBase).catch(() => null),
      ]);
      setHealth(h);
      setConversations(listRes.conversations || []);
      if (mcp) setMcpCatalog(mcp);
      if (!activeConvId && listRes.conversations.length > 0) {
        setActiveConvId(listRes.conversations[0].conversation_id);
      }
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : String(err));
    }
  }, [apiBase, activeConvId]);

  useEffect(() => {
    void refreshSidebar();
  }, [refreshSidebar]);

  // Subscribe to server-authoritative Commit-Driven SSE for active conversation
  useEffect(() => {
    if (!activeConvId) return;
    setStreamingText("");
    setStreamingThinking("");
    setInFlightTools([]);
    setSelectedEntry(null);
    setSelectedInFlight(null);
    setErrorBanner(null);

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
            void refreshSidebar();
            // Refresh conversation waits
            void fetchTrajectory(apiBase, activeConvId, { limit: 1 }).catch(() => null);
            void import("../lib/api").then(({ getConversation }) =>
              getConversation(apiBase, activeConvId)
                .then((c) => setActiveConv(c))
                .catch(() => null)
            );
          }
          return;
        }

        if (eventType === "turn_done" || eventType === "turn_cancelled") {
          setStreamingText("");
          setStreamingThinking("");
          setInFlightTools([]);
          void refreshSidebar();
          void import("../lib/api").then(({ getConversation }) =>
            getConversation(apiBase, activeConvId)
              .then((c) => setActiveConv(c))
              .catch(() => null)
          );
          return;
        }

        if (eventType === "error") {
          const p = (data.payload as { error_code?: string; message?: string }) || {};
          setErrorBanner(`${p.error_code || "ERROR"}: ${p.message || "Unknown runtime error"}`);
          setStreamingText("");
          setStreamingThinking("");
          setInFlightTools([]);
        }
      },
      (err) => setErrorBanner(err.message)
    );

    return unsubscribe;
  }, [apiBase, activeConvId, refreshSidebar]);

  useEffect(() => {
    if (viewMode === "chat") {
      chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }, [entries.length, streamingText, viewMode]);

  async function handleNewConversation() {
    try {
      const conv = await createConversation(apiBase, "新会话");
      setConversations((prev) => [conv, ...prev]);
      setActiveConvId(conv.conversation_id);
      setActiveConv(conv);
      setEntries([]);
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : String(err));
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
      setErrorBanner(err instanceof Error ? err.message : String(err));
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

  async function handleSubmit(mode: "steer" | "follow_up") {
    const text = inputText.trim();
    if (!text) return;
    setErrorBanner(null);

    let targetId = activeConvId;
    if (!targetId) {
      const created = await createConversation(apiBase, text.slice(0, 40));
      setConversations((prev) => [created, ...prev]);
      setActiveConvId(created.conversation_id);
      setActiveConv(created);
      targetId = created.conversation_id;
    }

    setInputText("");
    try {
      await submitMessage(apiBase, targetId, {
        content: text,
        whenBusy: mode,
      });
      setActiveConv((prev) => (prev ? { ...prev, status: "running" } : prev));
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : String(err));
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
      setErrorBanner(err instanceof Error ? err.message : String(err));
    }
  }

  // Metrics computation for top live bar
  const usageTotal = activeConv?.usage?.total;
  const totalTokens = usageTotal
    ? usageTotal.input_uncached + usageTotal.input_cache_read + usageTotal.input_cache_write + usageTotal.output_tokens
    : 0;
  const kvHitPct = ((activeConv?.usage?.kv_cache_hit_ratio ?? 0) * 100).toFixed(1);
  const ctxTokens = activeConv?.usage?.last_context_tokens ?? 0;
  const blockingLimit = health?.compaction_thresholds?.blocking_tokens ?? 36000;
  const watermarkPct = Math.min(100, Math.round((ctxTokens / Math.max(1, blockingLimit)) * 100));
  const isBusy = activeConv?.status === "running";
  const pendingWaits = activeConv?.pending_waits || [];

  const chatEntries = useMemo(
    () => entries.filter((e) => e.kind === "user" || e.kind === "assistant" || e.kind === "tool_result"),
    [entries]
  );

  return (
    <div className="workspace-shell">
      {/* Left Sidebar: Server-authoritative Conversations */}
      <aside className="sidebar">
        <div className="sidebar-header">
          <div className="brand">
            <span className="brand-dot" />
            <span>Falco v2</span>
          </div>
          <button type="button" className="btn-primary-sm" onClick={() => void handleNewConversation()}>
            + 新会话
          </button>
        </div>

        <div className="conv-list">
          {conversations.map((c) => (
            <div
              key={c.conversation_id}
              className={`conv-item ${c.conversation_id === activeConvId ? "active" : ""}`}
              onClick={() => setActiveConvId(c.conversation_id)}
            >
              <div className="conv-title">{c.title || c.conversation_id.slice(0, 14)}</div>
              <div className="conv-meta">
                <span className={`status-dot status-${c.status}`} />
                <span>{c.status}</span>
                <button
                  type="button"
                  className="conv-del"
                  title="删除会话"
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleDeleteConversation(c.conversation_id);
                  }}
                >
                  ×
                </button>
              </div>
            </div>
          ))}
        </div>

        <div className="sidebar-footer">
          <div className="sidebar-stat">
            <span>Model</span>
            <code>{health?.model || "—"}</code>
          </div>
          <div className="sidebar-stat">
            <span>MCP Servers</span>
            <span>{mcpCatalog?.servers?.length ?? 0}</span>
          </div>
          <button
            type="button"
            className="btn-small full-w"
            onClick={() => void reloadMcp(apiBase).then(() => refreshSidebar())}
          >
            热重载 MCP
          </button>
        </div>
      </aside>

      {/* Center Main Workbench */}
      <main className="main-area">
        {/* Top Live Metrics Bar */}
        <header className="metrics-bar">
          <div className="view-tabs">
            <button
              type="button"
              className={`tab-btn ${viewMode === "chat" ? "active" : ""}`}
              onClick={() => setViewMode("chat")}
            >
              Chat 对话
            </button>
            <button
              type="button"
              className={`tab-btn ${viewMode === "trajectory" ? "active" : ""}`}
              onClick={() => setViewMode("trajectory")}
            >
              Trajectory & System DevTools
            </button>
          </div>

          <div className="metrics-chips">
            <div className="metric-chip">
              <span className="metric-label">Tokens</span>
              <strong>{totalTokens.toLocaleString()}</strong>
            </div>
            <div className="metric-chip">
              <span className="metric-label">KV Cache</span>
              <strong className="accent-green">{kvHitPct}%</strong>
            </div>
            <div className="metric-chip watermark-chip">
              <span className="metric-label">Context {watermarkPct}%</span>
              <div className="watermark-bar">
                <div className="watermark-fill" style={{ width: `${watermarkPct}%` }} />
              </div>
            </div>
            <div className="metric-chip">
              <span className="metric-label">Sandbox</span>
              <code>{activeConv?.sandbox_mode || health?.sandbox_mode || "auto"}</code>
            </div>
            <div className="metric-chip">
              <span className="metric-label">Active Tools</span>
              <strong>{activeConv?.agent?.active_tools?.length ?? 0}</strong>
            </div>
            {activeConvId && (
              <button
                type="button"
                className="btn-small"
                onClick={() => void triggerCompact(apiBase, activeConvId)}
              >
                /compact
              </button>
            )}
          </div>
        </header>

        {errorBanner && (
          <div className="error-banner">
            <span>{errorBanner}</span>
            <button type="button" className="icon-btn" onClick={() => setErrorBanner(null)}>
              ×
            </button>
          </div>
        )}

        <div className="workbench-body">
          {viewMode === "chat" ? (
            <section className="chat-pane">
              <div className="chat-messages">
                {chatEntries.map((e) => {
                  if (e.kind === "user") {
                    return (
                      <div key={e.entry_id} className="msg-bubble msg-user">
                        <div className="msg-role">
                          User {e.payload.mode === "steer" ? "(Steer)" : ""}
                        </div>
                        <div className="msg-text">{String(e.payload.content || "")}</div>
                      </div>
                    );
                  }
                  if (e.kind === "assistant") {
                    const thinking = String(e.payload.thinking || "");
                    const content = String(e.payload.content || "");
                    const tcs = (e.payload.tool_calls as Array<{ call_id: string; name: string }>) || [];
                    return (
                      <div key={e.entry_id} className="msg-bubble msg-assistant">
                        <div className="msg-role">
                          <span>Falco</span>
                          <button
                            type="button"
                            className="link-inspect"
                            onClick={() => {
                              setSelectedInFlight(null);
                              setSelectedEntry(e);
                            }}
                          >
                            #{e.seq} 检视
                          </button>
                        </div>
                        {thinking && (
                          <details className="thinking-box">
                            <summary>思考过程 (Thinking)</summary>
                            <pre>{thinking}</pre>
                          </details>
                        )}
                        {tcs.length > 0 && (
                          <div className="tool-chip-row">
                            {tcs.map((tc) => (
                              <span key={tc.call_id} className="tool-chip">
                                ⚙ {tc.name}
                              </span>
                            ))}
                          </div>
                        )}
                        {content && (
                          <div className="markdown-body">
                            <ReactMarkdown remarkPlugins={[remarkGfm]}>{content}</ReactMarkdown>
                          </div>
                        )}
                      </div>
                    );
                  }
                  if (e.kind === "tool_result") {
                    const isErr = Boolean(e.payload.is_error);
                    return (
                      <button
                        key={e.entry_id}
                        type="button"
                        className={`tool-result-chip ${isErr ? "err" : ""}`}
                        onClick={() => {
                          setSelectedInFlight(null);
                          setSelectedEntry(e);
                        }}
                      >
                        <span>{isErr ? "✕" : "✓"}</span>
                        <strong>{String(e.payload.tool_name || "tool")}</strong>
                        {typeof e.meta?.duration_ms === "number" && (
                          <span className="muted">{e.meta.duration_ms.toFixed(0)}ms</span>
                        )}
                        {Boolean(e.payload.blob_ref) && (
                          <code>$ref:{String(e.payload.blob_ref)}</code>
                        )}
                      </button>
                    );
                  }
                  return null;
                })}

                {/* Live streaming tokens & in-flight tools */}
                {(streamingThinking || streamingText || inFlightTools.length > 0) && (
                  <div className="msg-bubble msg-assistant streaming">
                    <div className="msg-role">Falco (Streaming...)</div>
                    {streamingThinking && (
                      <details className="thinking-box" open>
                        <summary>思考中...</summary>
                        <pre>{streamingThinking}</pre>
                      </details>
                    )}
                    {inFlightTools.length > 0 && (
                      <div className="tool-chip-row">
                        {inFlightTools.map((t) => (
                          <button
                            key={t.tool_call_id}
                            type="button"
                            className="tool-chip running"
                            onClick={() => {
                              setSelectedEntry(null);
                              setSelectedInFlight(t);
                            }}
                          >
                            <span className="pulse-dot" />
                            {t.tool_name}
                          </button>
                        ))}
                      </div>
                    )}
                    {streamingText && (
                      <div className="markdown-body">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>{streamingText}</ReactMarkdown>
                      </div>
                    )}
                  </div>
                )}

                {/* Native Durable Wait HITL Cards */}
                {pendingWaits.map((w) => {
                  const allowGrant = Boolean(w.payload?.allow_session_grant);
                  const options = Array.isArray(w.payload?.options)
                    ? (w.payload.options as string[])
                    : [];
                  return (
                    <div key={w.wait_id} className="hitl-card">
                      <div className="hitl-header">
                        <span className="badge badge-wait">{w.kind.toUpperCase()}</span>
                        <strong>{String(w.payload?.tool_name || "")}</strong>
                      </div>
                      <p className="hitl-question">{String(w.payload?.question || "")}</p>
                      {w.kind === "clarification" ? (
                        <div className="hitl-clarify">
                          {options.length > 0 && (
                            <div className="option-row">
                              {options.map((opt) => (
                                <button
                                  key={opt}
                                  type="button"
                                  className="btn-small"
                                  onClick={() => {
                                    setClarifyInputs((p) => ({ ...p, [w.wait_id]: opt }));
                                  }}
                                >
                                  {opt}
                                </button>
                              ))}
                            </div>
                          )}
                          <div className="clarify-input-row">
                            <input
                              type="text"
                              value={clarifyInputs[w.wait_id] || ""}
                              onChange={(e) =>
                                setClarifyInputs((p) => ({ ...p, [w.wait_id]: e.target.value }))
                              }
                              placeholder="输入澄清回答..."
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
                            批准本次
                          </button>
                          {allowGrant && (
                            <button
                              type="button"
                              className="btn-grant"
                              onClick={() => void handleResolveWait(w, "approve", true)}
                            >
                              本会话同类放行
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn-deny"
                            onClick={() => void handleResolveWait(w, "deny", false)}
                          >
                            拒绝
                          </button>
                        </div>
                      )}
                    </div>
                  );
                })}
                <div ref={chatEndRef} />
              </div>

              {/* Composer with Steer / Follow-up / Abort */}
              <div className="composer">
                <textarea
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
                      ? "运行中：输入纠偏指令 (Steer) 或排队追加任务 (Follow-up)..."
                      : "向 Falco 发送指令（Enter 发送，Shift+Enter 换行）..."
                  }
                />
                <div className="composer-actions">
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
                        className="btn-small"
                        onClick={() => void handleSubmit("follow_up")}
                      >
                        Follow-up 排队
                      </button>
                      <button
                        type="button"
                        className="btn-deny"
                        onClick={() => activeConvId && void triggerAbort(apiBase, activeConvId)}
                      >
                        Abort 中止
                      </button>
                    </>
                  ) : (
                    <button
                      type="button"
                      className="btn-primary-sm"
                      onClick={() => void handleSubmit("follow_up")}
                    >
                      发送
                    </button>
                  )}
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
              onSelectEntry={(e) => {
                setSelectedInFlight(null);
                setSelectedEntry(e);
              }}
              onSelectInFlight={(t) => {
                setSelectedEntry(null);
                setSelectedInFlight(t);
              }}
            />
          )}

          {/* Right Record Inspector Drawer */}
          {(viewMode === "trajectory" || selectedEntry || selectedInFlight) && (
            <RecordInspector
              apiBase={apiBase}
              entry={selectedEntry}
              inFlightTool={selectedInFlight}
              onClose={() => {
                setSelectedEntry(null);
                setSelectedInFlight(null);
              }}
            />
          )}
        </div>
      </main>
    </div>
  );
}
