"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import { ConversationSummary, HealthResponse, TrajectoryEntry } from "../lib/api";
import { InFlightTool, formatDuration, summarizeEntryHuman } from "../lib/trajectory";

type Props = {
  conversation: ConversationSummary | null;
  health: HealthResponse | null;
  entries: TrajectoryEntry[];
  inFlightTools: InFlightTool[];
  hasMore: boolean;
  loadingOlder: boolean;
  selectedEntryId: string | null;
  onLoadOlder: () => void;
  onSelectEntry: (entry: TrajectoryEntry) => void;
  onSelectInFlight: (tool: InFlightTool) => void;
  onTriggerCompact: () => Promise<void>;
};

type FilterKind = "all" | "model" | "system";

const KIND_BADGE: Record<string, { label: string; tone: string }> = {
  user: { label: "User", tone: "tone-accent" },
  assistant: { label: "Assistant", tone: "tone-green" },
  tool_result: { label: "Tool", tone: "tone-blue" },
  system_delta: { label: "Delta", tone: "tone-muted" },
  compaction: { label: "Compact", tone: "tone-purple" },
  policy_decision: { label: "Policy", tone: "tone-amber" },
  sandbox_event: { label: "Sandbox", tone: "tone-cyan" },
  memory_distill: { label: "Memory", tone: "tone-green" },
  watchdog: { label: "Watchdog", tone: "tone-red" },
  wait: { label: "Wait", tone: "tone-amber" },
  wait_resolution: { label: "Resolved", tone: "tone-amber" },
  reset: { label: "Reset", tone: "tone-muted" },
};

export function ActivityView({
  conversation,
  health,
  entries,
  inFlightTools,
  hasMore,
  loadingOlder,
  selectedEntryId,
  onLoadOlder,
  onSelectEntry,
  onSelectInFlight,
  onTriggerCompact,
}: Props) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [filter, setFilter] = useState<FilterKind>("all");
  const [query, setQuery] = useState("");
  const [tailTracking, setTailTracking] = useState(true);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [compacting, setCompacting] = useState(false);

  const derivedUsage = useMemo(() => {
    let inputUncached = 0;
    let inputCacheRead = 0;
    let inputCacheWrite = 0;
    let outputTokens = 0;
    let modelCalls = 0;
    let lastContextTokens = 0;

    for (const e of entries) {
      const u = e.meta?.usage as Record<string, number> | undefined;
      if (!u || typeof u !== "object") continue;
      const iu = Number(u.input_uncached ?? 0);
      const icr = Number(u.input_cache_read ?? 0);
      const icw = Number(u.input_cache_write ?? 0);
      const out = Number(u.output_tokens ?? 0);
      if (iu + icr + icw + out > 0) {
        inputUncached += iu;
        inputCacheRead += icr;
        inputCacheWrite += icw;
        outputTokens += out;
        modelCalls += 1;
        lastContextTokens = iu + icr + icw;
      }
    }

    const totalIn = inputUncached + inputCacheRead + inputCacheWrite;
    return {
      totalTokens: totalIn + outputTokens,
      modelCalls,
      kvRatio: totalIn > 0 ? inputCacheRead / totalIn : 0,
      lastContextTokens,
    };
  }, [entries]);

  const hasBackendUsage = (conversation?.usage?.model_calls ?? 0) > 0;
  const usageTotal = conversation?.usage?.total;
  const totalTokens = hasBackendUsage && usageTotal
    ? usageTotal.input_uncached +
      usageTotal.input_cache_read +
      usageTotal.input_cache_write +
      usageTotal.output_tokens
    : derivedUsage.totalTokens;
  const modelCalls = hasBackendUsage
    ? (conversation?.usage?.model_calls ?? 0)
    : derivedUsage.modelCalls;
  const kvPct = (
    (hasBackendUsage
      ? (conversation?.usage?.kv_cache_hit_ratio ?? 0)
      : derivedUsage.kvRatio) * 100
  ).toFixed(1);
  const ctxTokens = hasBackendUsage
    ? (conversation?.usage?.last_context_tokens ?? 0)
    : derivedUsage.lastContextTokens;
  const blockingLimit = health?.compaction_thresholds?.blocking_tokens ?? 36000;
  const watermarkPct = Math.min(100, Math.round((ctxTokens / Math.max(1, blockingLimit)) * 100));

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return entries.filter((e) => {
      if (filter === "model" && !e.model_visible) return false;
      if (filter === "system" && e.model_visible) return false;
      if (!q) return true;
      const text = `${e.kind} ${summarizeEntryHuman(e)} ${e.turn_id || ""}`.toLowerCase();
      return text.includes(q);
    });
  }, [entries, filter, query]);

  const groups = useMemo(() => {
    const out: Array<{
      key: string;
      turnId: string;
      items: TrajectoryEntry[];
      toolCount: number;
      sysCount: number;
    }> = [];
    for (const e of filtered) {
      const tid = e.turn_id || "lifecycle";
      const prev = out[out.length - 1];
      if (prev && prev.turnId === tid) {
        prev.items.push(e);
        if (e.kind === "tool_result") prev.toolCount += 1;
        if (!e.model_visible) prev.sysCount += 1;
      } else {
        out.push({
          key: `${tid}_${out.length}`,
          turnId: tid,
          items: [e],
          toolCount: e.kind === "tool_result" ? 1 : 0,
          sysCount: e.model_visible ? 0 : 1,
        });
      }
    }
    return out;
  }, [filtered]);

  useEffect(() => {
    if (tailTracking && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [filtered.length, inFlightTools.length, tailTracking]);

  function onScroll() {
    const el = scrollRef.current;
    if (!el) return;
    setTailTracking(el.scrollHeight - el.scrollTop - el.clientHeight < 48);
  }

  async function handleCompact() {
    setCompacting(true);
    try {
      await onTriggerCompact();
    } finally {
      setCompacting(false);
    }
  }

  return (
    <section className="activity-view">
      {/* Telemetry Strip (Lives cleanly here instead of cluttering Chat view) */}
      <div className="activity-metrics-strip">
        <div className="telemetry-card">
          <span className="telemetry-label">本会话累计 Tokens</span>
          <strong className="num-font">{totalTokens.toLocaleString()}</strong>
          <span className="telemetry-sub num-font">
            模型调用 {modelCalls} 次
          </span>
        </div>

        <div className="telemetry-card">
          <span className="telemetry-label">KV Cache 命中率</span>
          <strong className="num-font text-green">{kvPct}%</strong>
          <div className="mini-bar">
            <div className="mini-bar-fill green" style={{ width: `${Math.min(100, Number(kvPct))}%` }} />
          </div>
        </div>

        <div className="telemetry-card">
          <div className="telemetry-card-row">
            <span className="telemetry-label">上下文水位</span>
            {conversation && (
              <button
                type="button"
                className="text-toggle-btn"
                disabled={compacting}
                onClick={() => void handleCompact()}
              >
                {compacting ? "压缩中…" : "手动精炼"}
              </button>
            )}
          </div>
          <strong className="num-font">{watermarkPct}%</strong>
          <div className="mini-bar">
            <div className="mini-bar-fill accent" style={{ width: `${watermarkPct}%` }} />
          </div>
        </div>

        <div className="telemetry-card">
          <span className="telemetry-label">安全沙箱 & 活跃工具</span>
          <strong>{conversation?.sandbox_mode || health?.sandbox_mode || "auto"}</strong>
          <span className="telemetry-sub num-font">
            已激活延迟工具 {conversation?.agent?.active_tools?.length ?? 0} 项
          </span>
        </div>
      </div>

      {/* Filter & Search Bar */}
      <div className="activity-toolbar">
        <div className="segmented-control">
          <button
            type="button"
            className={filter === "all" ? "active" : ""}
            onClick={() => setFilter("all")}
          >
            全部 ({entries.length})
          </button>
          <button
            type="button"
            className={filter === "model" ? "active" : ""}
            onClick={() => setFilter("model")}
          >
            模型轨迹
          </button>
          <button
            type="button"
            className={filter === "system" ? "active" : ""}
            onClick={() => setFilter("system")}
          >
            系统行为
          </button>
        </div>

        <input
          type="search"
          className="activity-search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="搜索工具、策略决策、沙箱或看门狗事件…"
        />

        <div className="activity-toolbar-end">
          {tailTracking ? (
            <span className="tail-indicator">● 实时尾追踪</span>
          ) : (
            <button
              type="button"
              className="btn-ghost-sm"
              onClick={() => {
                setTailTracking(true);
                if (scrollRef.current) {
                  scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
                }
              }}
            >
              ↓ 回到最新
            </button>
          )}
        </div>
      </div>

      {/* Turn-Aware Timeline */}
      <div className="activity-scroll" ref={scrollRef} onScroll={onScroll}>
        <div className="activity-column">
          {hasMore && (
            <div className="load-more-wrap">
              <button
                type="button"
                className="btn-soft"
                disabled={loadingOlder}
                onClick={onLoadOlder}
              >
                {loadingOlder ? "拉取历史页…" : "↑ 加载更早的历史轨迹"}
              </button>
            </div>
          )}

          {groups.length === 0 && inFlightTools.length === 0 && (
            <div className="activity-empty">
              <p>当前会话尚无活动轨迹。在 Threads 中发起任务后，所有模型推理、工具调用与系统治理记录都将实时呈现在此。</p>
            </div>
          )}

          {groups.map((g) => {
            const isClosed = Boolean(collapsed[g.key]);
            return (
              <div key={g.key} className="turn-section">
                <button
                  type="button"
                  className="turn-section-head"
                  onClick={() => setCollapsed((p) => ({ ...p, [g.key]: !p[g.key] }))}
                >
                  <span className="turn-arrow">{isClosed ? "▸" : "▾"}</span>
                  <strong title={g.turnId}>
                    {g.turnId === "lifecycle"
                      ? "System Lifecycle"
                      : `Turn · ${g.turnId.replace(/^turn_/, "").slice(0, 8)}`}
                  </strong>
                  <div className="turn-pills">
                    <span className="num-font">{g.items.length} 条记录</span>
                    {g.toolCount > 0 && <span className="num-font">{g.toolCount} 工具</span>}
                    {g.sysCount > 0 && <span className="sys-pill num-font">{g.sysCount} 系统行为</span>}
                  </div>
                </button>

                {!isClosed && (
                  <div className="turn-timeline-rows">
                    {g.items.map((e) => {
                      const badge = KIND_BADGE[e.kind] || { label: e.kind, tone: "tone-muted" };
                      const dur =
                        typeof e.meta?.duration_ms === "number"
                          ? formatDuration(e.meta.duration_ms)
                          : "";
                      const isNested = Boolean(e.parent_tool_call_id);
                      const isSelected = e.entry_id === selectedEntryId;
                      return (
                        <button
                          key={e.entry_id}
                          type="button"
                          className={`timeline-row ${isNested ? "nested" : ""} ${isSelected ? "selected" : ""} ${!e.model_visible ? "is-system" : ""}`}
                          onClick={() => onSelectEntry(e)}
                        >
                          <span className="timeline-seq num-font">#{e.seq}</span>
                          <span className={`kind-chip ${badge.tone}`}>{badge.label}</span>
                          <span className="timeline-desc">{summarizeEntryHuman(e)}</span>
                          {dur && <span className="timeline-dur num-font">{dur}</span>}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}

          {inFlightTools.length > 0 && (
            <div className="turn-section inflight">
              <div className="turn-section-head static">
                <span className="live-pulse" />
                <strong>正在执行</strong>
              </div>
              <div className="turn-timeline-rows">
                {inFlightTools.map((t) => (
                  <button
                    key={t.tool_call_id}
                    type="button"
                    className="timeline-row"
                    onClick={() => onSelectInFlight(t)}
                  >
                    <span className="live-pulse" />
                    <span className="kind-chip tone-amber">Running</span>
                    <span className="timeline-desc">{t.tool_name}</span>
                    <span className="timeline-dur">进行中</span>
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
