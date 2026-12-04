"use client";

import React, { useState } from "react";
import { WaitRecord } from "../lib/api";
import { humanizeToolName } from "../lib/trajectory";

type Props = {
  wait: WaitRecord;
  agentName?: string;
  onResolve: (
    wait: WaitRecord,
    decision: "approve" | "deny" | "answer",
    opts?: { sessionGrant?: boolean; answer?: string }
  ) => Promise<void>;
};

/**
 * Meta Muse × OpenAI Dots High-Trust Approval Card:
 * Calm pure-white elevated surface (no harsh alarm borders), clear Subject-Verb-Object intent,
 * soft-gray summary bar, and clean pill Allow / Deny actions.
 */
export function DecisionCard({ wait, agentName = "Prine", onResolve }: Props) {
  const [answer, setAnswer] = useState("");
  const [busy, setBusy] = useState(false);
  const [showArgs, setShowArgs] = useState(false);

  const payload = wait.payload || {};
  const inner = (payload.payload as Record<string, unknown> | undefined) || {};
  const toolName = String(payload.tool_name || inner.tool_name || "");
  const question = String(payload.question || "请确认是否继续执行此操作");
  const risk = String(inner.risk_level || payload.risk_level || "medium").toLowerCase();
  const allowSessionGrant = Boolean(payload.allow_session_grant);
  const options = Array.isArray(payload.options) ? (payload.options as string[]) : [];
  const toolArgs =
    (payload.tool_arguments as Record<string, unknown> | undefined) ||
    (inner.arguments as Record<string, unknown> | undefined);

  async function act(
    decision: "approve" | "deny" | "answer",
    opts?: { sessionGrant?: boolean; answer?: string }
  ) {
    setBusy(true);
    try {
      await onResolve(wait, decision, opts);
    } finally {
      setBusy(false);
    }
  }

  const intentHeadline =
    wait.kind === "clarification"
      ? `${agentName} 需要你的补充`
      : toolName
        ? `${agentName} 想要执行「${humanizeToolName(toolName)}」`
        : wait.kind === "external_reconcile"
          ? `${agentName} 请求对账确认外部操作`
          : `${agentName} 请求执行确认`;

  const argKeys = toolArgs ? Object.keys(toolArgs) : [];

  return (
    <section className={`decision-card risk-${risk}`}>
      <div className="decision-header">
        <div className="decision-intent-row">
          <span className="decision-icon-badge" aria-hidden="true">
            {wait.kind === "clarification" ? (
              <svg width="15" height="15" viewBox="0 0 20 20" fill="none">
                <circle cx="10" cy="10" r="7.5" stroke="currentColor" strokeWidth="1.5" />
                <path d="M8.3 7.8a1.9 1.9 0 0 1 3.6.7c0 1.2-1.9 1.6-1.9 2.8M10 14.3h.01" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
              </svg>
            ) : (
              <svg width="15" height="15" viewBox="0 0 20 20" fill="none">
                <path
                  d="M10 3l6 2.5v4.6c0 3.7-2.5 6.4-6 7.4-3.5-1-6-3.7-6-7.4V5.5L10 3Z"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinejoin="round"
                />
                <path d="M7.6 10.2l1.6 1.6 3.3-3.4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            )}
          </span>
          <strong className="decision-headline">{intentHeadline}</strong>
        </div>

        {wait.kind !== "clarification" && (
          <span className={`risk-tag risk-${risk}`}>{risk.toUpperCase()}</span>
        )}
      </div>

      <div className="decision-summary-box">
        <p className="decision-question">{question}</p>
        {argKeys.length > 0 && (
          <div className="decision-args-wrap">
            <button
              type="button"
              className="text-toggle-btn"
              onClick={() => setShowArgs((v) => !v)}
            >
              {showArgs ? "收起参数详情 ▴" : `查看参数 (${argKeys.length} 项) ▾`}
            </button>
            {showArgs && (
              <pre className="mini-code-block">{JSON.stringify(toolArgs, null, 2)}</pre>
            )}
          </div>
        )}
      </div>

      {wait.kind === "clarification" ? (
        <div className="decision-clarify">
          {options.length > 0 && (
            <div className="clarify-options">
              {options.map((opt) => (
                <button
                  key={opt}
                  type="button"
                  className="chip-btn"
                  disabled={busy}
                  onClick={() => void act("answer", { answer: opt })}
                >
                  {opt}
                </button>
              ))}
            </div>
          )}
          <form
            className="clarify-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (answer.trim()) void act("answer", { answer: answer.trim() });
            }}
          >
            <input
              type="text"
              value={answer}
              onChange={(e) => setAnswer(e.target.value)}
              placeholder="输入你的回复并回车…"
              disabled={busy}
            />
            <button type="submit" className="btn-accent" disabled={busy || !answer.trim()}>
              提交回复
            </button>
          </form>
        </div>
      ) : (
        <div className="decision-actions-muse">
          <button
            type="button"
            className="btn-muse-allow"
            disabled={busy}
            onClick={() => void act("approve", { sessionGrant: false })}
          >
            批准本次
          </button>
          <div className="decision-actions-secondary">
            {allowSessionGrant && (
              <button
                type="button"
                className="btn-muse-neutral"
                disabled={busy}
                onClick={() => void act("approve", { sessionGrant: true })}
              >
                本会话同类放行
              </button>
            )}
            <button
              type="button"
              className="btn-muse-neutral"
              disabled={busy}
              onClick={() => void act("deny")}
            >
              拒绝
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
