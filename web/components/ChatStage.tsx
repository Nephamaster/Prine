"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { McpCatalogResponse, ModelSettings, TrajectoryEntry, WaitRecord } from "../lib/api";
import {
  InFlightTool,
  ProcessStep,
  buildChatSegments,
  formatChatTimestamp,
  formatDuration,
  getGreetingByHour,
  humanizeToolName,
} from "../lib/trajectory";
import { AgentOrb, OrbState } from "./AgentOrb";
import { DecisionCard } from "./DecisionCard";

type Props = {
  agentName: string;
  orbState: OrbState;
  statusLabel: string;
  entries: TrajectoryEntry[];
  pendingWaits: WaitRecord[];
  isBusy: boolean;
  streamingText: string;
  streamingThinking: string;
  inFlightTools: InFlightTool[];
  modelSettings: ModelSettings | null;
  mcpCatalog: McpCatalogResponse | null;
  responseStyle: "natural" | "concise" | "detailed";
  onChangeResponseStyle: (style: "natural" | "concise" | "detailed") => void;
  onSubmit: (text: string, mode: "steer" | "follow_up") => Promise<void>;
  onAbort: () => Promise<void>;
  onTriggerCompact: () => Promise<void>;
  onResolveWait: (
    wait: WaitRecord,
    decision: "approve" | "deny" | "answer",
    opts?: { sessionGrant?: boolean; answer?: string }
  ) => Promise<void>;
  onInspectEntry: (entry: TrajectoryEntry) => void;
  onInspectInFlight: (tool: InFlightTool) => void;
  onOpenCapabilities: () => void;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  companionOpen: boolean;
  onToggleCompanion: () => void;
};

const STARTERS = [
  {
    title: "浏览当前工作区",
    subtitle: "查看 /workspace 目录与可用挂载点",
    prompt: "请列出 /workspace 目录文件并简要总结当前结构。",
  },
  {
    title: "发现扩展与 MCP 工具",
    subtitle: "按需搜索并激活延迟工具",
    prompt: "请使用 tool_search 搜索当前可用的扩展与 MCP 工具并告诉我结果。",
  },
  {
    title: "体验安全编辑与回滚",
    subtitle: "触发原生审批卡与写前快照",
    prompt: "在 /workspace 下新建一个 hello_prine.md 文件，写入 3 条项目特点。",
  },
  {
    title: "派发并行子代理",
    subtitle: "受控隔离目录 + 机械检查封存",
    prompt: "委派一个子代理检查当前工作区并输出一份简短摘要给我。",
  },
];

function ProcessDisclosure({
  steps,
  totalDurationMs,
  onInspectEntry,
}: {
  steps: ProcessStep[];
  totalDurationMs: number;
  onInspectEntry: (e: TrajectoryEntry) => void;
}) {
  const [expanded, setExpanded] = useState(false);

  const toolSteps = steps.filter((s) => s.kind === "tool");
  const hasThinking = steps.some((s) => s.kind === "thinking");
  const errCount = toolSteps.filter((s) => s.isError).length;

  const summaryParts: string[] = [];
  if (hasThinking) summaryParts.push("思考");
  if (toolSteps.length > 0) summaryParts.push(`${toolSteps.length} 项操作`);
  if (errCount > 0) summaryParts.push(`${errCount} 项异常`);

  const summaryLabel = summaryParts.join(" · ") || "执行过程";
  const durStr = formatDuration(totalDurationMs);

  return (
    <div className={`process-block ${expanded ? "open" : ""}`}>
      {/* Layer 1: Quiet single-line surface pill */}
      <button
        type="button"
        className="process-pill"
        onClick={() => setExpanded((v) => !v)}
      >
        <span className={`process-check ${errCount > 0 ? "warn" : "ok"}`}>
          {errCount > 0 ? "!" : "✓"}
        </span>
        <span className="process-summary-text">{summaryLabel}</span>
        {durStr && <span className="process-dur num-font">{durStr}</span>}
        <span className="process-chevron">{expanded ? "▴" : "▾"}</span>
      </button>

      {/* Layer 2: Structured step breakdown (inline diff, subagent checks, $ref) */}
      {expanded && (
        <div className="process-timeline">
          {steps.map((step, idx) => (
            <div key={`${step.entry.entry_id}-${idx}`} className="process-step">
              <div className="process-step-row">
                <span className={`step-node ${step.kind === "thinking" ? "think" : step.isError ? "err" : "ok"}`} />
                <button
                  type="button"
                  className="step-main-btn"
                  onClick={() => onInspectEntry(step.entry)}
                >
                  <strong>{step.label}</strong>
                  {step.durationMs !== null && (
                    <span className="num-font muted-text">{formatDuration(step.durationMs)}</span>
                  )}
                  {step.blobRef && (
                    <code className="ref-pill">$ref:{step.blobRef}</code>
                  )}
                  <span className="step-inspect-hint">审计 →</span>
                </button>
              </div>

              {step.kind === "thinking" && step.detail && (
                <p className="step-thought-text">{step.detail}</p>
              )}

              {step.diff && (
                <pre className="inline-diff">
                  {step.diff.split("\n").slice(0, 14).map((line, i) => {
                    const cls = line.startsWith("+")
                      ? "diff-add"
                      : line.startsWith("-")
                        ? "diff-del"
                        : line.startsWith("@@")
                          ? "diff-hunk"
                          : "";
                    return (
                      <div key={i} className={cls}>
                        {line || " "}
                      </div>
                    );
                  })}
                </pre>
              )}

              {step.checks && step.checks.length > 0 && (
                <div className="check-strip">
                  {step.checks.map((c, ci) => (
                    <span
                      key={ci}
                      className={`check-badge status-${String(c.status).toLowerCase()}`}
                    >
                      {c.status} · {c.type || "check"}
                    </span>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * OpenAI Dots × Meta Muse Desktop Chat Stage:
 * - Soft top gradient fade with floating centered AgentOrb + Name (zero hard border line)
 * - IM-grade rhythm: centered gray timestamps, borderless soft-gray Agent bubbles, low-sat Accent user bubbles
 * - Ultra-thin single-row pill Composer (~50px) with Dots-style '+' upward capability popover
 */
export function ChatStage({
  agentName,
  orbState,
  statusLabel,
  entries,
  pendingWaits,
  isBusy,
  streamingText,
  streamingThinking,
  inFlightTools,
  modelSettings,
  mcpCatalog,
  responseStyle,
  onChangeResponseStyle,
  onSubmit,
  onAbort,
  onTriggerCompact,
  onResolveWait,
  onInspectEntry,
  onInspectInFlight,
  onOpenCapabilities,
  drawerOpen,
  onToggleDrawer,
  companionOpen,
  onToggleCompanion,
}: Props) {
  const [draft, setDraft] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [plusMenuOpen, setPlusMenuOpen] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const plusWrapRef = useRef<HTMLDivElement | null>(null);
  const stickBottomRef = useRef(true);

  const segments = useMemo(() => buildChatSegments(entries), [entries]);
  const greeting = useMemo(() => getGreetingByHour(), []);

  // Close '+' popover when clicking outside or pressing Escape
  useEffect(() => {
    if (!plusMenuOpen) return;
    function onDocClick(e: MouseEvent) {
      if (plusWrapRef.current && !plusWrapRef.current.contains(e.target as Node)) {
        setPlusMenuOpen(false);
      }
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setPlusMenuOpen(false);
    }
    document.addEventListener("mousedown", onDocClick);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      window.removeEventListener("keydown", onKey);
    };
  }, [plusMenuOpen]);

  // Auto-resize composer textarea cleanly
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "24px";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [draft]);

  useEffect(() => {
    if (stickBottomRef.current && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [segments.length, streamingText, streamingThinking, inFlightTools.length, pendingWaits.length]);

  function onScroll() {
    const el = scrollRef.current;
    if (!el) return;
    stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 96;
  }

  async function send(mode: "steer" | "follow_up" = "follow_up", overrideText?: string) {
    const text = (overrideText ?? draft).trim();
    if (!text || submitting) return;
    setSubmitting(true);
    setPlusMenuOpen(false);
    try {
      if (overrideText === undefined) setDraft("");
      stickBottomRef.current = true;
      await onSubmit(text, mode);
    } finally {
      setSubmitting(false);
    }
  }

  const isEmpty =
    segments.length === 0 &&
    !streamingText &&
    !streamingThinking &&
    inFlightTools.length === 0 &&
    pendingWaits.length === 0;

  const liveStatusText =
    inFlightTools.length > 0
      ? `正在${humanizeToolName(inFlightTools[inFlightTools.length - 1].tool_name)}…`
      : streamingThinking
        ? "正在梳理思路…"
        : streamingText
          ? "正在回复…"
          : "正在准备…";

  const mcpServers = mcpCatalog?.servers || [];
  const styleLabelMap = { natural: "自然", concise: "精炼", detailed: "详尽" } as const;

  let lastTimestamp = 0;

  return (
    <section className="chat-stage">
      {/* Borderless Floating Top Overlay (Dots gradient fade + Muse Chats pill + Companion toggle) */}
      <div className="chat-floating-header">
        <div className="chat-float-left">
          {!drawerOpen && (
            <button
              type="button"
              className="muse-chats-pill"
              onClick={onToggleDrawer}
              title="展开会话列表"
            >
              <svg width="14" height="14" viewBox="0 0 16 16" fill="none">
                <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h7" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
              </svg>
              <span>Chats</span>
            </button>
          )}
        </div>

        {!isEmpty ? (
          <button
            type="button"
            className="dots-center-anchor"
            onClick={onToggleCompanion}
            title={`${agentName} · ${statusLabel}`}
          >
            <AgentOrb state={orbState} size={26} />
            <span className="dots-anchor-name">{agentName}</span>
          </button>
        ) : (
          <div />
        )}

        <div className="chat-float-right">
          {pendingWaits.length > 0 && (
            <button
              type="button"
              className="topbar-wait-pill"
              onClick={onToggleCompanion}
            >
              待确认 ({pendingWaits.length})
            </button>
          )}
          <button
            type="button"
            className={`icon-ghost-btn float-icon-btn ${companionOpen ? "active" : ""}`}
            onClick={onToggleCompanion}
            title={companionOpen ? "收起伴随面板 (⌘.)" : "展开伴随面板与审计 (⌘.)"}
            aria-label="切换伴随面板"
          >
            <svg width="17" height="17" viewBox="0 0 20 20" fill="none">
              <rect x="2.5" y="3.5" width="15" height="13" rx="2.5" stroke="currentColor" strokeWidth="1.5" />
              <path d="M12.5 3.5v13" stroke="currentColor" strokeWidth="1.5" />
            </svg>
          </button>
        </div>
      </div>

      {/* Scrollable Message Canvas */}
      <div className="chat-scroll" ref={scrollRef} onScroll={onScroll}>
        <div className="reading-column">
          {isEmpty ? (
            <div className="hero-empty">
              <AgentOrb state={orbState} size={62} />
              <h1>{greeting}</h1>
              <p className="hero-sub">
                我是 <strong>{agentName}</strong>，你的本地持久智能体。当前连接{" "}
                <button type="button" className="inline-model-link" onClick={onOpenCapabilities}>
                  {modelSettings?.id || "默认模型"} · {modelSettings?.resolved_api || "auto"}
                </button>
              </p>

              <div className="intent-grid">
                {STARTERS.map((s) => (
                  <button
                    key={s.title}
                    type="button"
                    className="intent-card"
                    onClick={() => void send("follow_up", s.prompt)}
                  >
                    <strong>{s.title}</strong>
                    <span>{s.subtitle}</span>
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="message-flow">
              {segments.map((seg) => {
                const segTs =
                  seg.type === "compaction" ? seg.entry.created_at : seg.createdAt;
                const showTimestamp =
                  segTs > 0 && (lastTimestamp === 0 || segTs - lastTimestamp >= 600);
                if (segTs > 0) lastTimestamp = segTs;

                const tsDivider = showTimestamp ? (
                  <div className="chat-ts-divider num-font">
                    {formatChatTimestamp(segTs)}
                  </div>
                ) : null;

                if (seg.type === "compaction") {
                  return (
                    <React.Fragment key={seg.id}>
                      {tsDivider}
                      <div className="compaction-divider">
                        <button
                          type="button"
                          className="compaction-chip"
                          onClick={() => onInspectEntry(seg.entry)}
                          title="点击在右侧审计查看压缩摘要"
                        >
                          上下文已精炼 · 释放 {seg.savedTokens.toLocaleString()} tokens · 查看摘要
                        </button>
                      </div>
                    </React.Fragment>
                  );
                }

                if (seg.type === "user") {
                  return (
                    <React.Fragment key={seg.id}>
                      {tsDivider}
                      <div className="msg-row msg-user">
                        <div className={`user-bubble ${seg.isSteer ? "steer" : ""}`}>
                          {seg.isSteer && <span className="steer-pill">实时引导</span>}
                          <p>{seg.content}</p>
                        </div>
                      </div>
                    </React.Fragment>
                  );
                }

                // Assistant block: Dots × Muse borderless soft-gray bubble (no repetitive avatar!)
                return (
                  <React.Fragment key={seg.id}>
                    {tsDivider}
                    <div className="msg-row msg-assistant">
                      <div className="assistant-stack">
                        {seg.steps.length > 0 && (
                          <ProcessDisclosure
                            steps={seg.steps}
                            totalDurationMs={seg.totalDurationMs}
                            onInspectEntry={onInspectEntry}
                          />
                        )}

                        {seg.content && (
                          <div
                            className="agent-bubble"
                            onDoubleClick={() => seg.finalEntry && onInspectEntry(seg.finalEntry)}
                          >
                            <div className="prose-body">
                              <ReactMarkdown remarkPlugins={[remarkGfm]}>
                                {seg.content}
                              </ReactMarkdown>
                            </div>
                          </div>
                        )}
                      </div>
                    </div>
                  </React.Fragment>
                );
              })}

              {/* Live Breathing Execution State */}
              {(isBusy || streamingText || streamingThinking || inFlightTools.length > 0) && (
                <div className="msg-row msg-assistant live-row">
                  <div className="assistant-stack">
                    <div className="live-pill">
                      <span className="live-pulse-dot" />
                      <span>{liveStatusText}</span>
                      {inFlightTools.length > 0 && (
                        <button
                          type="button"
                          className="live-inspect-link"
                          onClick={() => onInspectInFlight(inFlightTools[inFlightTools.length - 1])}
                        >
                          查看入参
                        </button>
                      )}
                    </div>

                    {streamingThinking && !streamingText && (
                      <div className="live-thinking-excerpt">{streamingThinking}</div>
                    )}

                    {streamingText && (
                      <div className="agent-bubble">
                        <div className="prose-body streaming">
                          <ReactMarkdown remarkPlugins={[remarkGfm]}>
                            {streamingText}
                          </ReactMarkdown>
                        </div>
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* High-Trust Decision Cards */}
              {pendingWaits.map((w) => (
                <div key={w.wait_id} className="decision-slot">
                  <DecisionCard wait={w} agentName={agentName} onResolve={onResolveWait} />
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Ultra-Thin Single-Row Pill Composer + Dots-Style '+' Upward Capability Popover */}
      <div className="composer-shell">
        <div className="composer-anchor" ref={plusWrapRef}>
          {plusMenuOpen && (
            <div className="composer-popover" role="menu" aria-label="输入与能力快捷菜单">
              <div className="popover-section">
                <div className="popover-label">回复风格</div>
                <div className="popover-style-row">
                  {(["natural", "concise", "detailed"] as const).map((s) => (
                    <button
                      key={s}
                      type="button"
                      className={`popover-style-pill ${responseStyle === s ? "active" : ""}`}
                      onClick={() => onChangeResponseStyle(s)}
                    >
                      {styleLabelMap[s]}
                    </button>
                  ))}
                </div>
              </div>

              <div className="popover-section">
                <div className="popover-label">模型与上下文</div>
                <button
                  type="button"
                  className="popover-item"
                  onClick={() => {
                    setPlusMenuOpen(false);
                    onOpenCapabilities();
                  }}
                >
                  <span className="popover-item-icon">◈</span>
                  <div className="popover-item-copy">
                    <strong>{modelSettings?.id || "配置模型"}</strong>
                    <span>{modelSettings?.resolved_api || "auto"} · 点击热切换协议与模型</span>
                  </div>
                </button>
                <button
                  type="button"
                  className="popover-item"
                  onClick={() => {
                    setPlusMenuOpen(false);
                    void onTriggerCompact();
                  }}
                >
                  <span className="popover-item-icon">✦</span>
                  <div className="popover-item-copy">
                    <strong>精炼上下文 (/compact)</strong>
                    <span>释放历史上下文窗口，保留核心任务记忆</span>
                  </div>
                </button>
              </div>

              {mcpServers.length > 0 && (
                <div className="popover-section">
                  <div className="popover-label">已挂载 MCP 连接器</div>
                  {mcpServers.slice(0, 5).map((srv) => (
                    <button
                      key={srv.name}
                      type="button"
                      className="popover-item"
                      onClick={() => {
                        setPlusMenuOpen(false);
                        onOpenCapabilities();
                      }}
                    >
                      <span className={`popover-mcp-dot status-${srv.status}`} />
                      <div className="popover-item-copy">
                        <strong>{srv.name}</strong>
                        <span>
                          {srv.transport || "mcp"} · {srv.status} · {srv.tool_count ?? 0} 工具
                        </span>
                      </div>
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}

          <div className="composer-capsule">
            <button
              type="button"
              className={`composer-plus-btn ${plusMenuOpen ? "open" : ""}`}
              onClick={() => setPlusMenuOpen((v) => !v)}
              title="回复风格、模型与 MCP 能力"
              aria-label="打开快捷能力菜单"
            >
              <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                <path d="M8 3.2v9.6M3.2 8h9.6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
              </svg>
            </button>

            <textarea
              ref={textareaRef}
              rows={1}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void send(isBusy ? "steer" : "follow_up");
                }
              }}
              placeholder={
                isBusy
                  ? "输入实时引导（Enter 注入，或点右侧排队）…"
                  : `给 ${agentName} 发消息…`
              }
            />

            <div className="composer-actions">
              {responseStyle !== "natural" && !isBusy && (
                <button
                  type="button"
                  className="composer-style-badge"
                  onClick={() => setPlusMenuOpen(true)}
                  title="当前回复风格"
                >
                  {styleLabelMap[responseStyle]}
                </button>
              )}

              {isBusy ? (
                <>
                  <button
                    type="button"
                    className="btn-soft-sm"
                    disabled={!draft.trim() || submitting}
                    onClick={() => void send("steer")}
                  >
                    引导
                  </button>
                  <button
                    type="button"
                    className="btn-soft-sm"
                    disabled={!draft.trim() || submitting}
                    onClick={() => void send("follow_up")}
                  >
                    排队
                  </button>
                  <button
                    type="button"
                    className="btn-stop"
                    onClick={() => void onAbort()}
                  >
                    停止
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="btn-send-orb"
                  disabled={!draft.trim() || submitting}
                  onClick={() => void send("follow_up")}
                  aria-label="发送"
                  title="发送 (Enter)"
                >
                  <svg width="15" height="15" viewBox="0 0 16 16" fill="none">
                    <path
                      d="M8 12.8V3.4M3.8 7.4L8 3.2l4.2 4.2"
                      stroke="currentColor"
                      strokeWidth="1.8"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
