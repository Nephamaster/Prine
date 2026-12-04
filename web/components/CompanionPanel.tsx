"use client";

import React, { useMemo, useState } from "react";
import {
  ConversationSummary,
  HealthResponse,
  McpCatalogResponse,
  ModelSettings,
  TrajectoryEntry,
  WaitRecord,
} from "../lib/api";
import { ACCENT_PRESETS, AccentId, UiPreferences } from "../lib/theme";
import {
  InFlightTool,
  buildCompanionMilestones,
  deriveUsageStats,
  humanizeToolName,
} from "../lib/trajectory";
import { AgentOrb, OrbState } from "./AgentOrb";
import { AuditSheet } from "./AuditSheet";
import { DecisionCard } from "./DecisionCard";

export type CompanionTab = "activity" | "approvals" | "status" | "audit";

type Props = {
  agentName: string;
  orbState: OrbState;
  statusLabel: string;
  activeTab: CompanionTab;
  onSelectTab: (tab: CompanionTab) => void;
  onClose: () => void;
  conversation: ConversationSummary | null;
  health: HealthResponse | null;
  modelSettings: ModelSettings | null;
  mcpCatalog: McpCatalogResponse | null;
  entries: TrajectoryEntry[];
  pendingWaits: WaitRecord[];
  inFlightTools: InFlightTool[];
  selectedEntry: TrajectoryEntry | null;
  selectedInFlight: InFlightTool | null;
  onInspectEntry: (entry: TrajectoryEntry) => void;
  onInspectInFlight: (tool: InFlightTool) => void;
  onResolveWait: (
    wait: WaitRecord,
    decision: "approve" | "deny" | "answer",
    opts?: { sessionGrant?: boolean; answer?: string }
  ) => Promise<void>;
  onTriggerCompact: () => Promise<void>;
  onOpenFullActivity: () => void;
  onOpenCapabilities: () => void;
  prefs: UiPreferences;
  onUpdatePrefs: (patch: Partial<UiPreferences>) => void;
};

/**
 * Meta Muse × OpenAI Dots Companion Panel:
 * Floating inset right-hand Agent profile + 4 pill icon tabs
 * (Activity milestones | Approvals | Status collectible cards | L3 Deep Audit)
 */
export function CompanionPanel({
  agentName,
  orbState,
  statusLabel,
  activeTab,
  onSelectTab,
  onClose,
  conversation,
  health,
  modelSettings,
  mcpCatalog,
  entries,
  pendingWaits,
  inFlightTools,
  selectedEntry,
  selectedInFlight,
  onInspectEntry,
  onInspectInFlight,
  onResolveWait,
  onTriggerCompact,
  onOpenFullActivity,
  onOpenCapabilities,
  prefs,
  onUpdatePrefs,
}: Props) {
  const [activityFilter, setActivityFilter] = useState<"all" | "system">("all");
  const [compacting, setCompacting] = useState(false);

  const milestones = useMemo(() => buildCompanionMilestones(entries), [entries]);
  const filteredMilestones = useMemo(() => {
    if (activityFilter === "system") return milestones.filter((m) => m.isSystem);
    return milestones;
  }, [milestones, activityFilter]);

  const groupedMilestones = useMemo(() => {
    const groups: Array<{ bucket: string; items: typeof filteredMilestones }> = [];
    for (const m of filteredMilestones) {
      const prev = groups[groups.length - 1];
      if (prev && prev.bucket === m.dayBucket) {
        prev.items.push(m);
      } else {
        groups.push({ bucket: m.dayBucket, items: [m] });
      }
    }
    return groups;
  }, [filteredMilestones]);

  const resolvedApprovals = useMemo(
    () =>
      entries
        .filter((e) => e.kind === "wait" || e.kind === "wait_resolution")
        .slice(-12)
        .reverse(),
    [entries]
  );

  const usage = useMemo(() => deriveUsageStats(conversation, entries), [conversation, entries]);
  const blockingLimit = health?.compaction_thresholds?.blocking_tokens ?? 36000;
  const watermarkPct = Math.min(100, Math.round((usage.lastContextTokens / Math.max(1, blockingLimit)) * 100));
  const kvPct = (usage.kvHitRatio * 100).toFixed(1);
  const todayStamp = useMemo(() => {
    const d = new Date();
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const yy = String(d.getFullYear()).slice(-2);
    return `${mm}.${dd}.${yy}`;
  }, []);

  const mcpServers = mcpCatalog?.servers || [];
  const connectedMcpCount = mcpServers.filter((s) => s.status === "connected").length;

  async function handleCompact() {
    setCompacting(true);
    try {
      await onTriggerCompact();
    } finally {
      setCompacting(false);
    }
  }

  return (
    <aside className="companion-panel audit-sheet" aria-label="智能体伴随面板">
      <button
        type="button"
        className="companion-close-btn icon-ghost-btn"
        onClick={onClose}
        title="收起伴随面板 (⌘.)"
        aria-label="收起伴随面板"
      >
        <svg width="15" height="15" viewBox="0 0 16 16" fill="none">
          <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        </svg>
      </button>

      {/* Muse-inspired Agent Profile Anchor */}
      <div className="companion-profile">
        <AgentOrb state={orbState} size={52} />
        <strong className="companion-name">{agentName}</strong>
        <div className="companion-status-line">
          <span className={`companion-status-dot state-${orbState}`} />
          <span>{statusLabel}</span>
        </div>
      </div>

      {/* 4 Equal-Width Pill Icon Tabs (Meta Muse Desktop Signature) */}
      <div className="companion-tabs" role="tablist" aria-label="伴随面板视图">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "activity"}
          className={`companion-tab ${activeTab === "activity" ? "active" : ""}`}
          onClick={() => onSelectTab("activity")}
          title="动态里程碑 (Activity)"
        >
          <svg width="16" height="16" viewBox="0 0 20 20" fill="none">
            <path d="M4 5.5h12M4 10h12M4 14.5h8" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "approvals"}
          className={`companion-tab ${activeTab === "approvals" ? "active" : ""}`}
          onClick={() => onSelectTab("approvals")}
          title="审批中心 (Approvals)"
        >
          <svg width="16" height="16" viewBox="0 0 20 20" fill="none">
            <path
              d="M10 3l6 2.5v4.6c0 3.7-2.5 6.4-6 7.4-3.5-1-6-3.7-6-7.4V5.5L10 3Z"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinejoin="round"
            />
            <path d="M7.6 10.2l1.6 1.6 3.3-3.4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          {pendingWaits.length > 0 && (
            <span className="companion-tab-badge num-font">{pendingWaits.length}</span>
          )}
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "status"}
          className={`companion-tab ${activeTab === "status" ? "active" : ""}`}
          onClick={() => onSelectTab("status")}
          title="内核与记忆状态 (Identity & Context)"
        >
          <svg width="16" height="16" viewBox="0 0 20 20" fill="none">
            <path
              d="M10 3.5a6.5 6.5 0 0 1 6.5 6.5c0 2.5-1.1 4.8-3 6.2M6.5 16.2A6.5 6.5 0 0 1 3.5 10 6.5 6.5 0 0 1 10 3.5"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
            />
            <path
              d="M7 10a3 3 0 0 1 6 0c0 2-.8 3.6-2 4.8M10 10v3.5"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
            />
          </svg>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "audit"}
          className={`companion-tab ${activeTab === "audit" ? "active" : ""}`}
          onClick={() => onSelectTab("audit")}
          title="L3 深度审计 (Deep Audit)"
        >
          <svg width="16" height="16" viewBox="0 0 20 20" fill="none">
            <path d="M7 6L3.5 10 7 14M13 6l3.5 4-3.5 4M11.2 4.5l-2.4 11" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
        </button>
      </div>

      {/* Tab Body */}
      <div className="companion-body">
        {activeTab === "activity" && (
          <div className="companion-activity">
            <div className="companion-subbar">
              <div className="mini-seg">
                <button
                  type="button"
                  className={activityFilter === "all" ? "active" : ""}
                  onClick={() => setActivityFilter("all")}
                >
                  全部 ({milestones.length})
                </button>
                <button
                  type="button"
                  className={activityFilter === "system" ? "active" : ""}
                  onClick={() => setActivityFilter("system")}
                >
                  系统
                </button>
              </div>
              <button
                type="button"
                className="text-toggle-btn"
                onClick={onOpenFullActivity}
              >
                全屏视图 ↗
              </button>
            </div>

            {inFlightTools.length > 0 && (
              <div className="milestone-group">
                <div className="milestone-day">Running now</div>
                {inFlightTools.map((t) => (
                  <button
                    key={t.tool_call_id}
                    type="button"
                    className="milestone-row live"
                    onClick={() => {
                      onInspectInFlight(t);
                      onSelectTab("audit");
                    }}
                  >
                    <span className="milestone-icon live" />
                    <div className="milestone-copy">
                      <strong>{humanizeToolName(t.tool_name)}</strong>
                      <span>正在执行中…</span>
                    </div>
                  </button>
                ))}
              </div>
            )}

            {groupedMilestones.length === 0 && inFlightTools.length === 0 ? (
              <div className="companion-empty">
                <p>当前会话暂无动态记录</p>
                <span>发起任务后，所有步骤与系统事件都会按时间线实时呈现。</span>
              </div>
            ) : (
              groupedMilestones.map((g) => (
                <div key={g.bucket} className="milestone-group">
                  <div className="milestone-day">{g.bucket}</div>
                  {g.items.map((m) => {
                    const active = selectedEntry?.entry_id === m.entry.entry_id;
                    return (
                      <button
                        key={m.id}
                        type="button"
                        className={`milestone-row ${active ? "selected" : ""}`}
                        onClick={() => {
                          onInspectEntry(m.entry);
                          onSelectTab("audit");
                        }}
                      >
                        <span className={`milestone-icon status-${m.status}`}>
                          {m.status === "err" ? "!" : m.status === "wait" ? "?" : "✓"}
                        </span>
                        <div className="milestone-copy">
                          <strong>{m.title}</strong>
                          <span>{m.detail}</span>
                          {m.timeLabel && <time className="num-font">{m.timeLabel}</time>}
                        </div>
                      </button>
                    );
                  })}
                </div>
              ))
            )}
          </div>
        )}

        {activeTab === "approvals" && (
          <div className="companion-approvals">
            {pendingWaits.length > 0 ? (
              <div className="companion-wait-stack">
                <div className="milestone-day">Pending · {pendingWaits.length}</div>
                {pendingWaits.map((w) => (
                  <DecisionCard key={w.wait_id} wait={w} onResolve={onResolveWait} />
                ))}
              </div>
            ) : (
              <div className="companion-empty centered">
                <svg width="26" height="26" viewBox="0 0 24 24" fill="none">
                  <path
                    d="M12 3l7 3v5.5c0 4.4-3 7.7-7 9-4-1.3-7-4.6-7-9V6l7-3Z"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinejoin="round"
                  />
                  <path d="M9 12.2l2 2 4-4.2" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
                </svg>
                <strong>Approvals</strong>
                <span>当前没有待确认的高风险操作</span>
              </div>
            )}

            {resolvedApprovals.length > 0 && (
              <div className="milestone-group">
                <div className="milestone-day">Recent decisions</div>
                {resolvedApprovals.map((e) => (
                  <button
                    key={e.entry_id}
                    type="button"
                    className="milestone-row"
                    onClick={() => {
                      onInspectEntry(e);
                      onSelectTab("audit");
                    }}
                  >
                    <span className="milestone-icon status-ok">✓</span>
                    <div className="milestone-copy">
                      <strong>{e.kind === "wait" ? "触发确认门控" : "确认已处理"}</strong>
                      <span>{String(e.payload?.question || e.payload?.status || "resolved").slice(0, 72)}</span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>
        )}

        {activeTab === "status" && (
          <div className="companion-status-tab">
            {/* Compact Identity Quick Bar */}
            <div className="identity-mini-card">
              <span>{agentName}</span>
              <button type="button" className="identity-edit-btn" onClick={onOpenCapabilities}>
                编辑模型与能力
              </button>
            </div>

            {/* Meta Muse Signature: Two Tactile Collectible Status Cards */}
            <div className="collectible-grid">
              <div className="collectible-card card-kernel" onClick={onOpenCapabilities} role="button" tabIndex={0}>
                <div className="collectible-top">
                  <strong>KERNEL</strong>
                  <span className="mono-cap">LOCAL SANDBOX</span>
                </div>
                <div className="collectible-mid">
                  <div className="collectible-stat">{modelSettings?.id || health?.model || "auto"}</div>
                  <div className="collectible-sub">
                    {conversation?.sandbox_mode || health?.sandbox_mode || "bwrap"} · MCP {connectedMcpCount}/{mcpServers.length}
                  </div>
                </div>
                <div className="collectible-foot num-font">
                  <span>{todayStamp}</span>
                  <span className="collectible-dot" />
                </div>
              </div>

              <div className="collectible-card card-context">
                <div className="collectible-top">
                  <strong>CONTEXT</strong>
                  <span className="mono-cap">ACCESS WITH CARE</span>
                </div>
                <div className="collectible-mid">
                  <div className="collectible-stat num-font">{usage.totalTokens.toLocaleString()}</div>
                  <div className="collectible-sub num-font">
                    KV {kvPct}% · 水位 {watermarkPct}%
                  </div>
                </div>
                <div className="collectible-foot num-font">
                  <span>{todayStamp}</span>
                  {conversation && (
                    <button
                      type="button"
                      className="collectible-action"
                      disabled={compacting}
                      onClick={() => void handleCompact()}
                    >
                      {compacting ? "精炼中" : "精炼"}
                    </button>
                  )}
                </div>
              </div>
            </div>

            {/* Quick Dots Accent Spill Palette Picker */}
            <div className="quick-accent-box">
              <div className="quick-accent-head">
                <span>主色浸润</span>
                <span className="muted-text">{prefs.accent}</span>
              </div>
              <div className="quick-accent-dots">
                {ACCENT_PRESETS.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    className={`quick-accent-dot ${prefs.accent === p.id ? "active" : ""}`}
                    style={{ background: `linear-gradient(135deg, ${p.orbFrom}, ${p.orbTo})` }}
                    title={`${p.name} · ${p.tagline}`}
                    aria-label={p.name}
                    onClick={() => onUpdatePrefs({ accent: p.id as AccentId })}
                  />
                ))}
              </div>
            </div>
          </div>
        )}

        {activeTab === "audit" && (
          <div className="companion-audit-wrap">
            <AuditSheet
              entry={selectedEntry}
              inFlightTool={selectedInFlight}
              embedded
            />
          </div>
        )}
      </div>
    </aside>
  );
}
