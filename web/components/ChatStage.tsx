"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { ModelSettings, TrajectoryEntry, WaitRecord } from "../lib/api";
import {
  InFlightTool,
  ProcessStep,
  buildChatSegments,
  formatDuration,
  getGreetingByHour,
  humanizeToolName,
} from "../lib/trajectory";
import { AgentOrb, OrbState } from "./AgentOrb";
import { DecisionCard } from "./DecisionCard";

type Props = {
  agentName: string;
  orbState: OrbState;
  entries: TrajectoryEntry[];
  pendingWaits: WaitRecord[];
  isBusy: boolean;
  streamingText: string;
  streamingThinking: string;
  inFlightTools: InFlightTool[];
  modelSettings: ModelSettings | null;
  responseStyle: "natural" | "concise" | "detailed";
  onChangeResponseStyle: (style: "natural" | "concise" | "detailed") => void;
  onSubmit: (text: string, mode: "steer" | "follow_up") => Promise<void>;
  onAbort: () => Promise<void>;
  onResolveWait: (
    wait: WaitRecord,
    decision: "approve" | "deny" | "answer",
    opts?: { sessionGrant?: boolean; answer?: string }
  ) => Promise<void>;
  onInspectEntry: (entry: TrajectoryEntry) => void;
  onInspectInFlight: (tool: InFlightTool) => void;
  onOpenCapabilities: () => void;
};

const STARTERS = [
  {
    title: "浏览当前工作区",
    subtitle: "了解项目目录与关键代码模块",
    prompt: "请列出 workspace 目录文件并简要总结当前结构。",
  },
  {
    title: "发现扩展与 MCP 工具",
    subtitle: "按需搜索并激活延迟工具",
    prompt: "请使用 tool_search 搜索当前可用的扩展与 MCP 工具并告诉我结果。",
  },
  {
    title: "体验安全编辑与回滚",
    subtitle: "触发原生审批卡与写前快照",
    prompt: "在 workspace 下新建一个 hello_prine.md 文件，写入 3 条项目特点。",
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

export function ChatStage({
  agentName,
  orbState,
  entries,
  pendingWaits,
  isBusy,
  streamingText,
  streamingThinking,
  inFlightTools,
  modelSettings,
  responseStyle,
  onChangeResponseStyle,
  onSubmit,
  onAbort,
  onResolveWait,
  onInspectEntry,
  onInspectInFlight,
  onOpenCapabilities,
}: Props) {
  const [input, setInput] = useState("");
  const [greeting, setGreeting] = useState("随时可以开始。");
  const scrollEndRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    setGreeting(getGreetingByHour());
  }, []);

  const segments = useMemo(() => buildChatSegments(entries), [entries]);
  const isEmpty =
    segments.length === 0 &&
    !streamingText &&
    !streamingThinking &&
    inFlightTools.length === 0 &&
    pendingWaits.length === 0;

  useEffect(() => {
    scrollEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [segments.length, streamingText, inFlightTools.length, pendingWaits.length]);

  function autoResize(el: HTMLTextAreaElement) {
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  }

  async function send(mode: "steer" | "follow_up", override?: string) {
    const text = (override ?? input).trim();
    if (!text) return;
    if (override === undefined) {
      setInput("");
      if (textareaRef.current) textareaRef.current.style.height = "auto";
    }
    await onSubmit(text, mode);
  }

  // Live L1 status copy during streaming
  const liveStatusText = useMemo(() => {
    if (inFlightTools.length > 0) {
      return `正在${humanizeToolName(inFlightTools[inFlightTools.length - 1].tool_name)}…`;
    }
    if (streamingThinking && !streamingText) {
      return "正在深入思考…";
    }
    return "正在整理回复…";
  }, [inFlightTools, streamingThinking, streamingText]);

  return (
    <section className="chat-stage">
      <div className="chat-scroll">
        <div className="reading-column">
          {isEmpty ? (
            <div className="hero-empty">
              <AgentOrb state={orbState} size={52} />
              <h1>{greeting}</h1>
              <p className="hero-sub">
                我是 <strong>{agentName}</strong>，你的本地持久智能体。当前连接{" "}
                <button
                  type="button"
                  className="hero-model-chip"
                  onClick={onOpenCapabilities}
                >
                  {modelSettings?.id || "未配置模型"} · {modelSettings?.resolved_api || "auto"}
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
                if (seg.type === "compaction") {
                  return (
                    <div key={seg.id} className="compaction-divider">
                      <button
                        type="button"
                        className="compaction-chip"
                        onClick={() => onInspectEntry(seg.entry)}
                      >
                        上下文已精炼 · 释放 {seg.savedTokens.toLocaleString()} tokens · 查看摘要
                      </button>
                    </div>
                  );
                }

                if (seg.type === "user") {
                  return (
                    <div key={seg.id} className="msg-user-wrap">
                      <div className="msg-user-bubble">
                        {seg.isSteer && <span className="steer-pill">实时纠偏</span>}
                        <div className="msg-user-text">{seg.content}</div>
                      </div>
                    </div>
                  );
                }

                return (
                  <article key={seg.id} className="msg-agent-row">
                    <div className="msg-agent-gutter">
                      <AgentOrb state="idle" size={24} />
                    </div>
                    <div className="msg-agent-body">
                      <div className="msg-agent-head">
                        <span className="agent-label">{agentName}</span>
                        {seg.finalEntry && (
                          <button
                            type="button"
                            className="quiet-inspect-link"
                            onClick={() => onInspectEntry(seg.finalEntry!)}
                          >
                            审计 #{seg.finalEntry.seq}
                          </button>
                        )}
                      </div>

                      {seg.steps.length > 0 && (
                        <ProcessDisclosure
                          steps={seg.steps}
                          totalDurationMs={seg.totalDurationMs}
                          onInspectEntry={onInspectEntry}
                        />
                      )}

                      {seg.content && (
                        <div className="prose-body">
                          <ReactMarkdown remarkPlugins={[remarkGfm]}>
                            {seg.content}
                          </ReactMarkdown>
                        </div>
                      )}
                    </div>
                  </article>
                );
              })}

              {/* Live L1 Breathing Status + Streaming Prose */}
              {(isBusy || streamingText || streamingThinking || inFlightTools.length > 0) && (
                <article className="msg-agent-row live">
                  <div className="msg-agent-gutter">
                    <AgentOrb
                      state={inFlightTools.length > 0 ? "working" : "thinking"}
                      size={24}
                    />
                  </div>
                  <div className="msg-agent-body">
                    <div className="live-status-pill">
                      <span className="live-pulse" />
                      <span>{liveStatusText}</span>
                      {inFlightTools.map((t) => (
                        <button
                          key={t.tool_call_id}
                          type="button"
                          className="inflight-chip"
                          onClick={() => onInspectInFlight(t)}
                        >
                          {t.tool_name}
                        </button>
                      ))}
                    </div>

                    {streamingThinking && !streamingText && (
                      <div className="live-thought-preview">{streamingThinking.slice(-360)}</div>
                    )}

                    {streamingText && (
                      <div className="prose-body streaming-prose">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>
                          {streamingText}
                        </ReactMarkdown>
                      </div>
                    )}
                  </div>
                </article>
              )}

              {/* Dots-inspired Native Decision Cards */}
              {pendingWaits.map((w) => (
                <div key={w.wait_id} className="decision-slot">
                  <DecisionCard wait={w} onResolve={onResolveWait} />
                </div>
              ))}
            </div>
          )}

          <div ref={scrollEndRef} />
        </div>
      </div>

      {/* Floating Capsule Composer */}
      <div className="composer-shell">
        <div className="composer-capsule">
          <textarea
            ref={textareaRef}
            rows={1}
            value={input}
            onChange={(e) => {
              setInput(e.target.value);
              autoResize(e.target);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void send(isBusy ? "steer" : "follow_up");
              }
            }}
            placeholder={
              isBusy
                ? `正在运行：输入即可实时 Steer 纠偏，或点 Follow-up 排队…`
                : `给 ${agentName} 发消息…`
            }
          />

          <div className="composer-footer">
            <div className="composer-meta">
              <select
                className="subtle-select"
                value={responseStyle}
                aria-label="回答风格"
                onChange={(e) =>
                  onChangeResponseStyle(e.target.value as "natural" | "concise" | "detailed")
                }
              >
                <option value="natural">自然</option>
                <option value="concise">精简</option>
                <option value="detailed">详细</option>
              </select>

              <button
                type="button"
                className="subtle-chip-btn"
                onClick={onOpenCapabilities}
              >
                {modelSettings?.id || "配置模型"}
              </button>
            </div>

            <div className="composer-actions">
              {isBusy ? (
                <>
                  <button
                    type="button"
                    className="btn-soft"
                    disabled={!input.trim()}
                    onClick={() => void send("steer")}
                  >
                    Steer 纠偏
                  </button>
                  <button
                    type="button"
                    className="btn-ghost-sm"
                    disabled={!input.trim()}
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
                  disabled={!input.trim()}
                  onClick={() => void send("follow_up")}
                  aria-label="发送消息"
                >
                  <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                    <path
                      d="M8 12.5V3.5M8 3.5L4.2 7.3M8 3.5L11.8 7.3"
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
