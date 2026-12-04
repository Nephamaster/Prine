"use client";

import React, { useState } from "react";
import { WaitRecord } from "../lib/api";
import { humanizeToolName } from "../lib/trajectory";

type Props = {
  wait: WaitRecord;
  onResolve: (
    wait: WaitRecord,
    decision: "approve" | "deny" | "answer",
    opts?: { sessionGrant?: boolean; answer?: string }
  ) => Promise<void>;
};

/**
 * OpenAI Dots & Meta Muse inspired Decision Card:
 * clearly separates an Agent's Proposal from Execution with calm, unambiguous actions.
 */
export function DecisionCard({ wait, onResolve }: Props) {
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

  const kindLabel =
    wait.kind === "clarification"
      ? "需要你的补充"
      : wait.kind === "external_reconcile"
        ? "外部操作对账确认"
        : "等待你的批准";

  return (
    <section className={`decision-card risk-${risk}`}>
      <div className="decision-header">
        <div className="decision-kicker">
          <span className="decision-dot" />
          <span>{kindLabel}</span>
          {wait.kind !== "clarification" && (
            <span className={`risk-tag risk-${risk}`}>{risk.toUpperCase()}</span>
          )}
        </div>
        {toolName && <code className="decision-tool">{humanizeToolName(toolName)}</code>}
      </div>

      <p className="decision-question">{question}</p>

      {toolArgs && Object.keys(toolArgs).length > 0 && (
        <div className="decision-args-wrap">
          <button
            type="button"
            className="text-toggle-btn"
            onClick={() => setShowArgs((v) => !v)}
          >
            {showArgs ? "收起操作参数 ▴" : "查看操作参数 ▾"}
          </button>
          {showArgs && (
            <pre className="mini-code-block">{JSON.stringify(toolArgs, null, 2)}</pre>
          )}
        </div>
      )}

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
        <div className="decision-actions">
          <button
            type="button"
            className="btn-accent"
            disabled={busy}
            onClick={() => void act("approve", { sessionGrant: false })}
          >
            批准本次
          </button>
          {allowSessionGrant && (
            <button
              type="button"
              className="btn-soft"
              disabled={busy}
              onClick={() => void act("approve", { sessionGrant: true })}
            >
              本会话同类放行
            </button>
          )}
          <button
            type="button"
            className="btn-danger-ghost"
            disabled={busy}
            onClick={() => void act("deny")}
          >
            拒绝
          </button>
        </div>
      )}
    </section>
  );
}
