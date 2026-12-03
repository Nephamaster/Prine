"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import { TrajectoryEntry } from "../lib/api";
import { InFlightTool } from "./RecordInspector";

type Props = {
  entries: TrajectoryEntry[];
  inFlightTools: InFlightTool[];
  hasMore: boolean;
  loadingOlder: boolean;
  includeSystem: boolean;
  selectedEntryId: string | null;
  onToggleSystem: (next: boolean) => void;
  onLoadOlder: () => void;
  onSelectEntry: (entry: TrajectoryEntry) => void;
  onSelectInFlight: (tool: InFlightTool) => void;
};

type FilterMode = "all" | "model" | "system";

const KIND_META: Record<string, { label: string; cls: string }> = {
  user: { label: "USER", cls: "pill-user" },
  assistant: { label: "ASSISTANT", cls: "pill-assistant" },
  tool_result: { label: "TOOL RESULT", cls: "pill-tool" },
  system_delta: { label: "SYSTEM DELTA", cls: "pill-delta" },
  compaction: { label: "COMPACTION", cls: "pill-compaction" },
  policy_decision: { label: "POLICY", cls: "pill-policy" },
  sandbox_event: { label: "SANDBOX", cls: "pill-sandbox" },
  memory_distill: { label: "MEMORY", cls: "pill-memory" },
  watchdog: { label: "WATCHDOG", cls: "pill-watchdog" },
  wait: { label: "WAIT", cls: "pill-wait" },
  wait_resolution: { label: "WAIT RES", cls: "pill-wait" },
  reset: { label: "RESET", cls: "pill-delta" },
};

function summarizeEntry(e: TrajectoryEntry): string {
  const p = e.payload || {};
  switch (e.kind) {
    case "user":
      return String(p.content || "").slice(0, 140);
    case "assistant": {
      const tcs = Array.isArray(p.tool_calls)
        ? (p.tool_calls as Array<{ name?: string }>).map((t) => t.name).filter(Boolean)
        : [];
      const text = String(p.content || "").trim().slice(0, 110);
      return tcs.length > 0 ? `${text ? text + " · " : ""}calls: ${tcs.join(", ")}` : text || "(empty)";
    }
    case "tool_result": {
      const err = p.is_error ? `ERR(${String(p.error_code || "ERROR")})` : "OK";
      const ref = p.blob_ref ? ` · $ref:${String(p.blob_ref)}` : "";
      return `${String(p.tool_name || "tool")} [${err}${ref}] — ${String(p.model_output || "").slice(0, 90)}`;
    }
    case "policy_decision":
      return `${String(p.tool_name || "")} → ${String(p.decision || "")} (${String(p.risk_level || "")}: ${String(p.reason || "")})`;
    case "sandbox_event":
      return `exec_bash [${String(p.sandbox_mode || "")}] exit=${String(p.exit_code ?? "-")}`;
    case "compaction":
      return `covers_until=#${String(p.covers_until_seq ?? "")} · saved ${String(p.saved_tokens ?? 0)} tokens`;
    case "watchdog":
      return `${String(p.event || "watchdog")} ${p.tool_name ? `(${String(p.tool_name)})` : ""}`;
    case "system_delta":
      return `delta: ${Object.keys((p.changes as Record<string, unknown>) || {}).join(", ") || "state"}`;
    case "memory_distill":
      return `episode=${String(p.episode_id || "-")} · evergreen=${String(p.evergreen_ops ?? 0)}`;
    case "wait":
      return `${String(p.kind || "wait")}: ${String(p.question || "").slice(0, 100)}`;
    case "wait_resolution":
      return `status=${String(p.status || "")}`;
    default:
      return JSON.stringify(p).slice(0, 120);
  }
}

export function TrajectoryView({
  entries,
  inFlightTools,
  hasMore,
  loadingOlder,
  includeSystem,
  selectedEntryId,
  onToggleSystem,
  onLoadOlder,
  onSelectEntry,
  onSelectInFlight,
}: Props) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [tailTracking, setTailTracking] = useState(true);
  const [filterMode, setFilterMode] = useState<FilterMode>(includeSystem ? "all" : "model");
  const [query, setQuery] = useState("");
  const [collapsedTurns, setCollapsedTurns] = useState<Record<string, boolean>>({});

  function selectFilter(mode: FilterMode) {
    setFilterMode(mode);
    onToggleSystem(mode !== "model");
  }

  const filteredEntries = useMemo(() => {
    const q = query.trim().toLowerCase();
    return entries.filter((e) => {
      if (filterMode === "model" && !e.model_visible) return false;
      if (filterMode === "system" && e.model_visible) return false;
      if (!q) return true;
      const hay = `${e.kind} ${summarizeEntry(e)} ${e.turn_id || ""}`.toLowerCase();
      return hay.includes(q);
    });
  }, [entries, filterMode, query]);

  const turnGroups = useMemo(() => {
    const groups: Array<{
      key: string;
      turnId: string;
      items: TrajectoryEntry[];
      toolCount: number;
      sysCount: number;
    }> = [];
    for (const entry of filteredEntries) {
      const tid = entry.turn_id || "system";
      const last = groups[groups.length - 1];
      if (last && last.turnId === tid) {
        last.items.push(entry);
        if (entry.kind === "tool_result") last.toolCount += 1;
        if (!entry.model_visible) last.sysCount += 1;
      } else {
        groups.push({
          key: `${tid}-${groups.length}`,
          turnId: tid,
          items: [entry],
          toolCount: entry.kind === "tool_result" ? 1 : 0,
          sysCount: entry.model_visible ? 0 : 1,
        });
      }
    }
    return groups;
  }, [filteredEntries]);

  useEffect(() => {
    if (tailTracking && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [filteredEntries.length, inFlightTools.length, tailTracking]);

  function handleScroll() {
    const el = scrollRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    setTailTracking(distanceFromBottom < 48);
  }

  return (
    <div className="trajectory-pane">
      <div className="trajectory-toolbar">
        <div className="segmented-sm">
          <button
            type="button"
            className={filterMode === "all" ? "active" : ""}
            onClick={() => selectFilter("all")}
          >
            全部 ({entries.length})
          </button>
          <button
            type="button"
            className={filterMode === "model" ? "active" : ""}
            onClick={() => selectFilter("model")}
          >
            模型轨迹
          </button>
          <button
            type="button"
            className={filterMode === "system" ? "active" : ""}
            onClick={() => selectFilter("system")}
          >
            系统行为
          </button>
        </div>

        <input
          type="search"
          className="traj-search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="搜索工具名 / kind / 摘要..."
        />

        <div className="toolbar-right">
          {tailTracking ? (
            <span className="tail-badge">● Tail-Tracking</span>
          ) : (
            <button
              type="button"
              className="btn-ghost-xs"
              onClick={() => {
                setTailTracking(true);
                if (scrollRef.current) {
                  scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
                }
              }}
            >
              ↓ 回到实时尾部
            </button>
          )}
        </div>
      </div>

      <div className="trajectory-list" ref={scrollRef} onScroll={handleScroll}>
        {hasMore && (
          <div className="load-older-bar">
            <button
              type="button"
              className="btn-ghost"
              disabled={loadingOlder}
              onClick={onLoadOlder}
            >
              {loadingOlder ? "正在拉取历史页..." : "↑ 加载更早的历史轨迹 (before_seq)"}
            </button>
          </div>
        )}

        {turnGroups.length === 0 && inFlightTools.length === 0 && (
          <div className="empty-placeholder">
            <div className="empty-glyph">◎</div>
            <p>暂无符合条件的轨迹记录。发送一条指令即可实时观察模型推理、工具调用与系统治理行为。</p>
          </div>
        )}

        {turnGroups.map((group) => {
          const isCollapsed = Boolean(collapsedTurns[group.key]);
          return (
            <div key={group.key} className="turn-card">
              <button
                type="button"
                className="turn-card-header"
                onClick={() =>
                  setCollapsedTurns((prev) => ({ ...prev, [group.key]: !prev[group.key] }))
                }
              >
                <span className="turn-chevron">{isCollapsed ? "▸" : "▾"}</span>
                <strong className="turn-title">
                  {group.turnId === "system" ? "System Lifecycle" : `Turn · ${group.turnId}`}
                </strong>
                <div className="turn-stats">
                  <span className="count-pill">{group.items.length} events</span>
                  {group.toolCount > 0 && (
                    <span className="count-pill">{group.toolCount} tools</span>
                  )}
                  {group.sysCount > 0 && (
                    <span className="count-pill pill-sys-count">{group.sysCount} sys</span>
                  )}
                </div>
              </button>

              {!isCollapsed && (
                <div className="turn-card-rows">
                  {group.items.map((e) => {
                    const st = KIND_META[e.kind] || { label: e.kind.toUpperCase(), cls: "pill-delta" };
                    const dur =
                      typeof e.meta?.duration_ms === "number"
                        ? `${e.meta.duration_ms.toFixed(0)}ms`
                        : "";
                    const nested = Boolean(e.parent_tool_call_id);
                    const selected = e.entry_id === selectedEntryId;
                    return (
                      <button
                        key={e.entry_id}
                        type="button"
                        className={`traj-row ${nested ? "nested" : ""} ${selected ? "selected" : ""} ${!e.model_visible ? "sys-row" : ""}`}
                        onClick={() => onSelectEntry(e)}
                      >
                        <span className="traj-seq num-font">#{e.seq}</span>
                        <span className={`traj-pill ${st.cls}`}>{st.label}</span>
                        <span className="traj-summary">{summarizeEntry(e)}</span>
                        {dur && <span className="traj-dur num-font">{dur}</span>}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          );
        })}

        {inFlightTools.length > 0 && (
          <div className="turn-card inflight-card">
            <div className="turn-card-header static">
              <span className="pulse-dot" />
              <strong className="turn-title">In-Flight Execution</strong>
              <span className="status-chip chip-amber">Running</span>
            </div>
            <div className="turn-card-rows">
              {inFlightTools.map((t) => (
                <button
                  key={t.tool_call_id}
                  type="button"
                  className="traj-row"
                  onClick={() => onSelectInFlight(t)}
                >
                  <span className="pulse-dot" />
                  <span className="traj-pill pill-tool">RUNNING</span>
                  <span className="traj-summary">{t.tool_name}</span>
                  <span className="traj-dur">进行中</span>
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
