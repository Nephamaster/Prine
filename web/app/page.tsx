"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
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
import {
  DEFAULT_PREFS,
  UiPreferences,
  applyThemeToDocument,
  loadUiPreferences,
  saveUiPreferences,
} from "../lib/theme";
import { InFlightTool } from "../lib/trajectory";
import { ActivityView } from "../components/ActivityView";
import { OrbState } from "../components/AgentOrb";
import { CapabilitiesView } from "../components/CapabilitiesView";
import { ChatStage } from "../components/ChatStage";
import { CommandPalette, PaletteAction } from "../components/CommandPalette";
import { CompanionPanel, CompanionTab } from "../components/CompanionPanel";
import { NavTab, Sidebar } from "../components/Sidebar";

export default function PrineApp() {
  const [prefs, setPrefs] = useState<UiPreferences>(DEFAULT_PREFS);
  const [drawerOpen, setDrawerOpen] = useState(true);
  const [activeTab, setActiveTab] = useState<NavTab>("threads");
  const [companionOpen, setCompanionOpen] = useState(true);
  const [companionTab, setCompanionTab] = useState<CompanionTab>("activity");
  const [paletteOpen, setPaletteOpen] = useState(false);

  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [modelSettings, setModelSettings] = useState<ModelSettings | null>(null);
  const [mcpCatalog, setMcpCatalog] = useState<McpCatalogResponse | null>(null);

  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [activeConv, setActiveConv] = useState<ConversationSummary | null>(null);

  const [entries, setEntries] = useState<TrajectoryEntry[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [nextBeforeSeq, setNextBeforeSeq] = useState<number | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);

  const [selectedEntry, setSelectedEntry] = useState<TrajectoryEntry | null>(null);
  const [selectedInFlight, setSelectedInFlight] = useState<InFlightTool | null>(null);

  const [responseStyle, setResponseStyle] = useState<"natural" | "concise" | "detailed">("natural");
  const [streamingText, setStreamingText] = useState("");
  const [streamingThinking, setStreamingThinking] = useState("");
  const [inFlightTools, setInFlightTools] = useState<InFlightTool[]>([]);
  const [toast, setToast] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  // Hydrate persisted theme, accent & agent name on client + responsive companion defaults
  useEffect(() => {
    const loaded = loadUiPreferences();
    setPrefs(loaded);
    applyThemeToDocument(loaded.theme, loaded.accent);
    if (window.innerWidth < 1260) {
      setCompanionOpen(false);
    }
    if (window.innerWidth < 960) {
      setDrawerOpen(false);
    }
  }, []);

  const updatePrefs = useCallback((patch: Partial<UiPreferences>) => {
    setPrefs((prev) => {
      const next = { ...prev, ...patch };
      applyThemeToDocument(next.theme, next.accent);
      saveUiPreferences(next);
      return next;
    });
  }, []);

  const flashToast = useCallback((kind: "ok" | "err", text: string) => {
    setToast({ kind, text });
  }, []);

  const refreshGlobal = useCallback(async () => {
    try {
      const [h, convsRes, mCfg, mcp] = await Promise.all([
        fetchHealth(),
        listConversations(),
        fetchModelSettings().catch(() => null),
        fetchMcpCatalog().catch(() => null),
      ]);
      setHealth(h);
      setConversations(convsRes.conversations || []);
      if (mCfg) setModelSettings(mCfg);
      if (mcp) setMcpCatalog(mcp);
      setActiveConvId((prev) => prev || convsRes.conversations[0]?.conversation_id || null);
    } catch (err) {
      flashToast("err", err instanceof Error ? err.message : String(err));
    }
  }, [flashToast]);

  useEffect(() => {
    void refreshGlobal();
  }, [refreshGlobal]);

  // Global keyboard shortcuts: ⌘K (Command Palette) & ⌘. (Companion / Audit Panel)
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      } else if ((e.metaKey || e.ctrlKey) && e.key === ".") {
        e.preventDefault();
        setCompanionOpen((v) => !v);
      } else if (e.key === "Escape") {
        setPaletteOpen(false);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Commit-Driven SSE Subscription for active conversation
  useEffect(() => {
    if (!activeConvId) return;
    setStreamingText("");
    setStreamingThinking("");
    setInFlightTools([]);
    setSelectedEntry(null);
    setSelectedInFlight(null);

    const unsub = subscribeConversationEvents(
      activeConvId,
      (eventType, data) => {
        if (eventType === "snapshot") {
          const conv = data.conversation as ConversationSummary | undefined;
          const traj = data.trajectory as
            | { entries?: TrajectoryEntry[]; has_more?: boolean; next_before_seq?: number | null }
            | undefined;
          if (conv) {
            setActiveConv(conv);
            setConversations((prev) =>
              prev.map((c) => (c.conversation_id === conv.conversation_id ? { ...c, status: conv.status, title: conv.title || c.title } : c))
            );
          }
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
            void getConversation(activeConvId)
              .then((c) => setActiveConv(c))
              .catch(() => null);
            void refreshGlobal();
          }
          return;
        }

        if (eventType === "turn_done" || eventType === "turn_cancelled") {
          setStreamingText("");
          setStreamingThinking("");
          setInFlightTools([]);
          void getConversation(activeConvId)
            .then((c) => setActiveConv(c))
            .catch(() => null);
          void refreshGlobal();
          return;
        }

        if (eventType === "error") {
          const p = (data.payload as { error_code?: string; message?: string }) || {};
          flashToast("err", `${p.error_code || "ERROR"}: ${p.message || "运行时错误"}`);
          setStreamingText("");
          setStreamingThinking("");
          setInFlightTools([]);
          void getConversation(activeConvId)
            .then((c) => setActiveConv(c))
            .catch(() => null);
        }
      },
      (err) => flashToast("err", err.message)
    );

    return unsub;
  }, [activeConvId, flashToast, refreshGlobal]);

  async function handleCreateConversation() {
    try {
      const conv = await createConversation("");
      setConversations((prev) => [conv, ...prev]);
      setActiveConvId(conv.conversation_id);
      setActiveConv(conv);
      setEntries([]);
      setActiveTab("threads");
    } catch (err) {
      flashToast("err", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleDeleteConversation(cid: string) {
    try {
      await deleteConversation(cid);
      const rest = conversations.filter((c) => c.conversation_id !== cid);
      setConversations(rest);
      if (activeConvId === cid) {
        setActiveConvId(rest[0]?.conversation_id ?? null);
        setActiveConv(null);
        setEntries([]);
      }
    } catch (err) {
      flashToast("err", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleSubmit(text: string, mode: "steer" | "follow_up") {
    setToast(null);
    let targetId = activeConvId;
    if (!targetId) {
      const created = await createConversation(text.slice(0, 48));
      setConversations((prev) => [created, ...prev]);
      setActiveConvId(created.conversation_id);
      setActiveConv(created);
      targetId = created.conversation_id;
    }
    try {
      await submitMessage(targetId, {
        content: text,
        whenBusy: mode,
        responseStyle,
      });
      setActiveConv((prev) => (prev ? { ...prev, status: "running" } : prev));
      setConversations((prev) =>
        prev.map((c) => (c.conversation_id === targetId ? { ...c, status: "running" } : c))
      );
    } catch (err) {
      flashToast("err", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleAbort() {
    if (!activeConvId) return;
    try {
      await triggerAbort(activeConvId);
      flashToast("ok", "已中止当前执行。");
    } catch (err) {
      flashToast("err", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleCompact() {
    if (!activeConvId) return;
    try {
      const res = await triggerCompact(activeConvId);
      flashToast("ok", res.compacted ? "上下文区域压缩已完成。" : "当前上下文尚短，无需压缩。");
    } catch (err) {
      flashToast("err", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleResolveWait(
    wait: WaitRecord,
    decision: "approve" | "deny" | "answer",
    opts?: { sessionGrant?: boolean; answer?: string }
  ) {
    if (!activeConvId) return;
    try {
      await resolveWait(activeConvId, wait.wait_id, {
        decision,
        sessionGrant: opts?.sessionGrant,
        answer: opts?.answer,
      });
    } catch (err) {
      flashToast("err", err instanceof Error ? err.message : String(err));
    }
  }

  async function handleLoadOlder() {
    if (!activeConvId || nextBeforeSeq == null || loadingOlder) return;
    setLoadingOlder(true);
    try {
      const page = await fetchTrajectory(activeConvId, {
        beforeSeq: nextBeforeSeq,
        limit: 50,
        includeSystem: true,
      });
      setEntries((prev) => {
        const ids = new Set(prev.map((e) => e.entry_id));
        const older = page.entries.filter((e) => !ids.has(e.entry_id));
        return [...older, ...prev].sort((a, b) => a.seq - b.seq);
      });
      setHasMore(page.has_more);
      setNextBeforeSeq(page.next_before_seq);
    } finally {
      setLoadingOlder(false);
    }
  }

  const toggleDrawer = useCallback(() => {
    setDrawerOpen((prev) => {
      const next = !prev;
      if (next && typeof window !== "undefined" && window.innerWidth <= 960) {
        setCompanionOpen(false);
      }
      return next;
    });
  }, []);

  const toggleCompanion = useCallback(() => {
    setCompanionOpen((prev) => {
      const next = !prev;
      if (next && typeof window !== "undefined" && window.innerWidth <= 960) {
        setDrawerOpen(false);
      }
      return next;
    });
  }, []);

  function inspectEntry(e: TrajectoryEntry) {
    setSelectedInFlight(null);
    setSelectedEntry(e);
    setCompanionTab("audit");
    setCompanionOpen(true);
    if (typeof window !== "undefined" && window.innerWidth <= 960) {
      setDrawerOpen(false);
    }
  }

  function inspectInFlight(t: InFlightTool) {
    setSelectedEntry(null);
    setSelectedInFlight(t);
    setCompanionTab("audit");
    setCompanionOpen(true);
    if (typeof window !== "undefined" && window.innerWidth <= 960) {
      setDrawerOpen(false);
    }
  }

  const pendingWaits = activeConv?.pending_waits || [];
  const isBusy = activeConv?.status === "running";
  const systemEventCount = useMemo(() => entries.filter((e) => !e.model_visible).length, [entries]);

  const orbState: OrbState = useMemo(() => {
    if (pendingWaits.length > 0 || activeConv?.status === "waiting") return "waiting";
    if (inFlightTools.length > 0) return "working";
    if (isBusy || streamingThinking || streamingText) return "thinking";
    if (activeConv?.status === "failed") return "error";
    return "idle";
  }, [activeConv?.status, inFlightTools.length, isBusy, pendingWaits.length, streamingText, streamingThinking]);

  const statusLabel = useMemo(() => {
    if (!health) return "连接后端中…";
    if (orbState === "waiting") return "等待你的确认";
    if (orbState === "working") return "正在执行工具";
    if (orbState === "thinking") return "正在思考回复";
    if (orbState === "error") return "上次执行异常";
    return "在线 · 随时待命";
  }, [health, orbState]);

  const paletteActions = useMemo<PaletteAction[]>(
    () => [
      {
        id: "new_thread",
        group: "操作",
        label: "新建对话",
        run: () => void handleCreateConversation(),
      },
      {
        id: "tab_threads",
        group: "导航",
        label: "前往 Threads（对话主轴）",
        run: () => setActiveTab("threads"),
      },
      {
        id: "tab_activity",
        group: "导航",
        label: "前往 Activity（活动与轨迹流）",
        run: () => setActiveTab("activity"),
      },
      {
        id: "tab_capabilities",
        group: "导航",
        label: "前往 Capabilities（模型、MCP 与外观）",
        run: () => setActiveTab("capabilities"),
      },
      {
        id: "toggle_audit",
        group: "工具",
        label: companionOpen ? "收起右侧伴随与审计面板" : "打开右侧伴随与审计面板",
        hint: "⌘.",
        run: () => setCompanionOpen((v) => !v),
      },
      {
        id: "toggle_theme",
        group: "外观",
        label: prefs.theme === "light" ? "切换深色 Deep Ink 主题" : "切换浅色 Warm Paper 主题",
        run: () => updatePrefs({ theme: prefs.theme === "light" ? "dark" : "light" }),
      },
      {
        id: "compact_now",
        group: "上下文",
        label: "手动精炼当前会话上下文 (/compact)",
        run: () => void handleCompact(),
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [companionOpen, prefs.theme, activeConvId]
  );

  const showCompanion = companionOpen && activeTab !== "capabilities";

  return (
    <div className={`prine-shell ${drawerOpen ? "drawer-open" : "drawer-closed"}`}>
      <Sidebar
        agentName={prefs.agentName}
        orbState={orbState}
        statusLabel={statusLabel}
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        drawerOpen={drawerOpen}
        onToggleDrawer={toggleDrawer}
        conversations={conversations}
        activeConvId={activeConvId}
        onSelectConversation={setActiveConvId}
        onCreateConversation={() => void handleCreateConversation()}
        onDeleteConversation={(id) => void handleDeleteConversation(id)}
        health={health}
        modelSettings={modelSettings}
        theme={prefs.theme}
        onToggleTheme={() => updatePrefs({ theme: prefs.theme === "light" ? "dark" : "light" })}
        onOpenCommandPalette={() => setPaletteOpen(true)}
        systemEventCount={systemEventCount}
      />

      <main className="prine-stage">
        {/* Only render minimal header on full-page Activity & Capabilities; Threads stays borderless (Dots × Muse) */}
        {activeTab !== "threads" && (
          <header className="stage-topbar">
            <div className="stage-topbar-left">
              {!drawerOpen && (
                <button
                  type="button"
                  className="muse-chats-pill"
                  onClick={() => setDrawerOpen(true)}
                  title="展开会话列表"
                >
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none">
                    <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h7" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
                  </svg>
                  <span>Chats</span>
                </button>
              )}

              <div className="stage-title-wrap">
                <strong className="stage-title">
                  {activeTab === "capabilities"
                    ? "Capabilities"
                    : `Activity · ${activeConv?.title || "当前会话"}`}
                </strong>
                {pendingWaits.length > 0 && activeTab !== "capabilities" && (
                  <span className="topbar-wait-pill">待确认 ({pendingWaits.length})</span>
                )}
              </div>
            </div>

            <div className="stage-topbar-right">
              {activeTab === "activity" && (
                <button
                  type="button"
                  className={`btn-ghost-sm ${companionOpen ? "active-pill" : ""}`}
                  onClick={() => setCompanionOpen((v) => !v)}
                  title="开关伴随与 L3 审计面板 (⌘.)"
                >
                  审计 <span className="kbd-inline">⌘.</span>
                </button>
              )}
            </div>
          </header>
        )}

        {toast && (
          <div className={`floating-toast ${toast.kind}`}>
            <span>{toast.text}</span>
            <button type="button" className="icon-ghost-btn" onClick={() => setToast(null)}>
              ✕
            </button>
          </div>
        )}

        <div className="stage-workspace">
          {activeTab === "threads" && (
            <ChatStage
              agentName={prefs.agentName}
              orbState={orbState}
              statusLabel={statusLabel}
              entries={entries}
              pendingWaits={pendingWaits}
              isBusy={isBusy}
              streamingText={streamingText}
              streamingThinking={streamingThinking}
              inFlightTools={inFlightTools}
              modelSettings={modelSettings}
              mcpCatalog={mcpCatalog}
              responseStyle={responseStyle}
              onChangeResponseStyle={setResponseStyle}
              onSubmit={handleSubmit}
              onAbort={handleAbort}
              onTriggerCompact={handleCompact}
              onResolveWait={handleResolveWait}
              onInspectEntry={inspectEntry}
              onInspectInFlight={inspectInFlight}
              onOpenCapabilities={() => setActiveTab("capabilities")}
              drawerOpen={drawerOpen}
              onToggleDrawer={toggleDrawer}
              companionOpen={companionOpen}
              onToggleCompanion={toggleCompanion}
            />
          )}

          {activeTab === "activity" && (
            <ActivityView
              conversation={activeConv}
              health={health}
              entries={entries}
              inFlightTools={inFlightTools}
              hasMore={hasMore}
              loadingOlder={loadingOlder}
              selectedEntryId={selectedEntry?.entry_id ?? null}
              onLoadOlder={() => void handleLoadOlder()}
              onSelectEntry={inspectEntry}
              onSelectInFlight={inspectInFlight}
              onTriggerCompact={handleCompact}
            />
          )}

          {activeTab === "capabilities" && (
            <CapabilitiesView
              prefs={prefs}
              onUpdatePrefs={updatePrefs}
              health={health}
              modelSettings={modelSettings}
              mcpCatalog={mcpCatalog}
              onModelSaved={(updated) => {
                setModelSettings(updated);
                void refreshGlobal();
              }}
              onMcpUpdated={(cat) => setMcpCatalog(cat)}
            />
          )}

          {showCompanion && (
            <CompanionPanel
              agentName={prefs.agentName}
              orbState={orbState}
              statusLabel={statusLabel}
              activeTab={companionTab}
              onSelectTab={setCompanionTab}
              onClose={() => setCompanionOpen(false)}
              conversation={activeConv}
              health={health}
              modelSettings={modelSettings}
              mcpCatalog={mcpCatalog}
              entries={entries}
              pendingWaits={pendingWaits}
              inFlightTools={inFlightTools}
              selectedEntry={selectedEntry}
              selectedInFlight={selectedInFlight}
              onInspectEntry={inspectEntry}
              onInspectInFlight={inspectInFlight}
              onResolveWait={handleResolveWait}
              onTriggerCompact={handleCompact}
              onOpenFullActivity={() => setActiveTab("activity")}
              onOpenCapabilities={() => setActiveTab("capabilities")}
              prefs={prefs}
              onUpdatePrefs={updatePrefs}
            />
          )}
        </div>
      </main>

      {drawerOpen && (
        <div
          className="mobile-drawer-scrim scrim-drawer"
          onClick={() => setDrawerOpen(false)}
          aria-hidden="true"
        />
      )}
      {showCompanion && (
        <div
          className="mobile-drawer-scrim scrim-companion"
          onClick={() => setCompanionOpen(false)}
          aria-hidden="true"
        />
      )}

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        conversations={conversations}
        actions={paletteActions}
        onSelectConversation={(id) => {
          setActiveConvId(id);
          setActiveTab("threads");
        }}
      />
    </div>
  );
}
