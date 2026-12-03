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

const KIND_STYLE: Record<string, { label: string; cls: string }> = {
  user: { label: "USER", cls: "pill-user" },
  assistant: { label: "ASSISTANT", cls: "pill-assistant" },
  tool_result: { label: "TOOL RESULT", cls: "pill-tool" },
  system_delta: { label: "SYSTEM DELTA", cls: "pill-delta" },
  compaction: { label: "COMPACTION", cls: "pill-compaction" },
  policy_decision: { label: "POLICY", cls: "pill-policy" },
  sandbox_event: { label: "SANDBOX", cls: "pill-sandbox" },
  memory_distill: { label: "MEMORY DISTILL", cls: "pill-memory" },
  watchdog: { label: "WATCHDOG", cls: "pill-watchdog" },
  wait: { label: "WAIT", cls: "pill-wait" },
  wait_resolution: { label: "WAIT RESOLVED", cls: "pill-wait" },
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
      return `${String(p.tool_name || "")} -> ${String(p.decision || "")} (${String(p.risk_level || "")}: ${String(p.reason || "")})`;
    case "sandbox_event":
      return `exec_bash [${String(p.sandbox_mode || "")}] exit=${String(p.exit_code ?? "-")}`;
    case "compaction":
      return `covers_until=#${String(p.covers_until_seq ?? "")} · saved ${String(p.saved_tokens ?? 0)} tokens`;
    case "watchdog":
      return `${String(p.event || "watchdog")} ${p.tool_name ? `(${String(p.tool_name)})` : ""}`;
    case "system_delta":
      return `delta keys: ${Object.keys((p.changes as Record<string, unknown>) || {}).join(", ") || "state"}`;
    case "memory_distill":
      return `distilled episode=${String(p.episode_id || "-")} evergreen=${String(p.evergreen_ops ?? 0)}`;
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

  const visibleEntries = useMemo(
    () => (includeSystem ? entries : entries.filter((e) => e.model_visible)),
    [entries, includeSystem]
  );

  // Group chronologically by turn_id
  const turnGroups = useMemo(() => {
    const groups: Array<{ turnId: string; items: TrajectoryEntry[] }> = [];
    for (const entry of visibleEntries) {
      const tid = entry.turn_id || "system";
      const last = groups[groups.length - 1];
      if (last && last.turnId === tid) {
        last.items.push(entry);
      } else {
        groups.push({ turnId: tid, items: [entry] });
      }
    }
    return groups;
  }, [visibleEntries]);

  useEffect(() => {
    if (tailTracking && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [visibleEntries.length, inFlightTools.length, tailTracking]);

  function handleScroll() {
    const el = scrollRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    setTailTracking(distanceFromBottom < 48);
  }

  return (
    <div className="trajectory-pane">
      <div className="trajectory-toolbar">
        <div className="toolbar-left">
          <label className="toggle-label">
            <input
              type="checkbox"
              checked={includeSystem}
              onChange={(e) => onToggleSystem(e.target.checked)}
            />
            <span>显示系统行为轨迹 (Policy / Sandbox / Compaction / Watchdog / Memory)</span>
          </label>
        </div>
        <div className="toolbar-right">
          <span className="muted">{visibleEntries.length} 条记录</span>
          {!tailTracking && (
            <button
              type="button"
              className="btn-small"
              onClick={() => {
                setTailTracking(true);
                if (scrollRef.current) {
                  scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
                }
              }}
            >
              回到底部 (Tail-Tracking)
            </button>
          )}
        </div>
      </div>

      <div className="trajectory-list" ref={scrollRef} onScroll={handleScroll}>
        {hasMore && (
          <div className="load-older-bar">
            <button
              type="button"
              className="btn-small"
              disabled={loadingOlder}
              onClick={onLoadOlder}
            >
              {loadingOlder ? "加载历史轨迹..." : "加载更早的轨迹页 (before_seq)"}
            </button>
          </div>
        )}

        {turnGroups.length === 0 && inFlightTools.length === 0 && (
          <div className="empty-state">暂无执行轨迹记录。发送一条消息开始观察模型与系统行为。</div>
        )}

        {turnGroups.map((group, gIdx) => (
          <div key={`${group.turnId}-${gIdx}`} className="turn-group">
            <div className="turn-group-header">
              <span>{group.turnId === "system" ? "System Lifecycle" : `Turn ${group.turnId}`}</span>
              <span className="muted">{group.items.length} events</span>
            </div>
            <div className="turn-group-items">
              {group.items.map((e) => {
                const st = KIND_STYLE[e.kind] || { label: e.kind.toUpperCase(), cls: "pill-delta" };
                const dur = typeof e.meta?.duration_ms === "number" ? `${e.meta.duration_ms.toFixed(0)}ms` : "";
                const nested = Boolean(e.parent_tool_call_id);
                const selected = e.entry_id === selectedEntryId;
                return (
                  <button
                    key={e.entry_id}
                    type="button"
                    className={`traj-row ${nested ? "nested" : ""} ${selected ? "selected" : ""} ${!e.model_visible ? "sys-row" : ""}`}
                    onClick={() => onSelectEntry(e)}
                  >
                    <span className="traj-seq">#{e.seq}</span>
                    <span className={`traj-pill ${st.cls}`}>{st.label}</span>
                    <span className="traj-summary">{summarizeEntry(e)}</span>
                    {dur && <span className="traj-dur">{dur}</span>}
                  </button>
                );
              })}
            </div>
          </div>
        ))}

        {inFlightTools.length > 0 && (
          <div className="turn-group inflight-group">
            <div className="turn-group-header">
              <span>In-Flight Tools</span>
              <span className="badge badge-inflight">Running</span>
            </div>
            <div className="turn-group-items">
              {inFlightTools.map((t) => (
                <button
                  key={t.tool_call_id}
                  type="button"
                  className="traj-row inflight-row"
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
