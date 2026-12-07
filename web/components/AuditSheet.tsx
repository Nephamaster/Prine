"use client";

import React, { useEffect, useState } from "react";
import { BlobSliceResponse, TrajectoryEntry, fetchBlobSlice } from "../lib/api";
import { InFlightTool, formatDuration } from "../lib/trajectory";

type Props = {
  entry: TrajectoryEntry | null;
  inFlightTool: InFlightTool | null;
  onClose?: () => void;
  embedded?: boolean;
};

/**
 * Layer 3 (Meta Muse Deep Audit Sheet):
 * Slides in on demand (⌘. or clicking any step/activity row) without cluttering Layer 1.
 */
export function AuditSheet({ entry, inFlightTool, onClose, embedded = false }: Props) {
  const [tab, setTab] = useState<"overview" | "raw">("overview");
  const [copied, setCopied] = useState(false);
  const [blob, setBlob] = useState<{
    loading: boolean;
    error: string | null;
    slice: BlobSliceResponse | null;
  }>({ loading: false, error: null, slice: null });

  const uiDetailsObj =
    entry && typeof entry.payload?.ui_details === "object" && entry.payload?.ui_details !== null
      ? (entry.payload.ui_details as Record<string, unknown>)
      : null;

  const blobRef =
    entry && typeof entry.payload?.blob_ref === "string"
      ? entry.payload.blob_ref
      : typeof uiDetailsObj?.offloaded_ref_id === "string"
        ? uiDetailsObj.offloaded_ref_id
        : typeof uiDetailsObj?.ref_id === "string"
          ? uiDetailsObj.ref_id
          : null;

  useEffect(() => {
    setTab("overview");
    setCopied(false);
    setBlob({ loading: false, error: null, slice: null });
  }, [entry?.entry_id, inFlightTool?.tool_call_id]);

  async function loadBlob(refId: string, offset = 0) {
    setBlob({ loading: true, error: null, slice: blob.slice });
    try {
      const slice = await fetchBlobSlice(refId, offset, 6000);
      setBlob({ loading: false, error: null, slice });
    } catch (err) {
      setBlob({
        loading: false,
        error: err instanceof Error ? err.message : String(err),
        slice: null,
      });
    }
  }

  function handleCopy(data: unknown) {
    const text = JSON.stringify(data, null, 2);
    const markCopied = () => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1400);
    };
    const fallbackCopy = () => {
      try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
        markCopied();
      } catch {
        // ignore clipboard errors in restricted environments
      }
    };
    if (navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(text).then(markCopied).catch(fallbackCopy);
    } else {
      fallbackCopy();
    }
  }

  const innerContent = (
    <>
      <div className={`audit-header ${embedded ? "embedded" : ""}`}>
        <div className="audit-heading">
          <span className="audit-eyebrow">DEEP AUDIT · LAYER 3</span>
          {inFlightTool && !entry ? (
            <strong>{inFlightTool.tool_name}</strong>
          ) : entry ? (
            <div className="audit-title-line">
              <strong>{entry.kind}</strong>
              <code className="audit-seq num-font">#{entry.seq}</code>
              <span className={`audit-vis ${entry.model_visible ? "model" : "sys"}`}>
                {entry.model_visible ? "Model" : "System"}
              </span>
            </div>
          ) : (
            <strong>执行审计面板</strong>
          )}
        </div>

        {!embedded && onClose && (
          <button type="button" className="icon-ghost-btn" onClick={onClose} aria-label="关闭审计面板">
            <svg width="15" height="15" viewBox="0 0 16 16" fill="none">
              <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
            </svg>
          </button>
        )}
      </div>

      {!entry && !inFlightTool ? (
        <div className="audit-empty">
          <p>点击对话中的任意过程步骤、工具记录或 Activity 节点，在此查看精确耗时、Token 分桶、Diff 与外置原文。</p>
          <span className="kbd-hint">快捷键 ⌘. 可随时开关此抽屉</span>
        </div>
      ) : inFlightTool && !entry ? (
        <div className="audit-body">
          <div className="audit-kv-card">
            <div className="kv-row">
              <span>状态</span>
              <span className="text-amber">执行中（完成后记录真实耗时）</span>
            </div>
            <div className="kv-row">
              <span>Call ID</span>
              <code>{inFlightTool.tool_call_id}</code>
            </div>
          </div>

          <section className="audit-section">
            <div className="audit-section-head">Arguments Preview</div>
            <pre className="audit-code">
              {JSON.stringify(inFlightTool.arguments_preview || {}, null, 2)}
            </pre>
          </section>
        </div>
      ) : (
        (() => {
          const rec = entry!;
          const meta = rec.meta || {};
          const payload = rec.payload || {};
          const usage = (meta.usage as Record<string, number> | undefined) || undefined;
          const uiDetails = (payload.ui_details as Record<string, unknown> | undefined) || undefined;
          const diffText = typeof uiDetails?.diff === "string" ? uiDetails.diff : null;
          const durationMs = typeof meta.duration_ms === "number" ? meta.duration_ms : null;

          const totalIn = usage
            ? (usage.input_uncached ?? 0) +
              (usage.input_cache_read ?? 0) +
              (usage.input_cache_write ?? 0)
            : 0;
          const cacheHitPct =
            usage && totalIn > 0
              ? Math.round(((usage.input_cache_read ?? 0) / totalIn) * 100)
              : 0;

          return (
            <>
              <div className="audit-tabs">
                <button
                  type="button"
                  className={tab === "overview" ? "active" : ""}
                  onClick={() => setTab("overview")}
                >
                  概览
                </button>
                <button
                  type="button"
                  className={tab === "raw" ? "active" : ""}
                  onClick={() => setTab("raw")}
                >
                  Raw JSON
                </button>
                <button
                  type="button"
                  className="audit-copy-btn"
                  onClick={() => handleCopy(rec)}
                >
                  {copied ? "已复制 ✓" : "复制"}
                </button>
              </div>

              <div className="audit-body">
                {tab === "overview" ? (
                  <>
                    <div className="audit-kv-card">
                      <div className="kv-row">
                        <span>真实耗时</span>
                        <strong className="num-font">
                          {durationMs !== null ? formatDuration(durationMs) : "—"}
                        </strong>
                      </div>
                      <div className="kv-row">
                        <span>时间戳</span>
                        <span className="num-font">
                          {new Date(rec.created_at * 1000).toLocaleTimeString()}
                        </span>
                      </div>
                      <div className="kv-row">
                        <span>Turn ID</span>
                        <code>{rec.turn_id || "—"}</code>
                      </div>
                      <div className="kv-row">
                        <span>Entry ID</span>
                        <code>{rec.entry_id}</code>
                      </div>
                      {rec.parent_tool_call_id && (
                        <div className="kv-row">
                          <span>Parent Call</span>
                          <code>{rec.parent_tool_call_id}</code>
                        </div>
                      )}
                    </div>

                    {usage && (
                      <section className="audit-section">
                        <div className="audit-section-head">
                          <span>Token 分桶</span>
                          <span className="text-green num-font">KV Cache {cacheHitPct}%</span>
                        </div>
                        <div className="audit-token-grid">
                          <div className="token-cell">
                            <span>Uncached</span>
                            <strong className="num-font">
                              {(usage.input_uncached ?? 0).toLocaleString()}
                            </strong>
                          </div>
                          <div className="token-cell">
                            <span>Cache Read</span>
                            <strong className="num-font text-green">
                              {(usage.input_cache_read ?? 0).toLocaleString()}
                            </strong>
                          </div>
                          <div className="token-cell">
                            <span>Output</span>
                            <strong className="num-font">
                              {(usage.output_tokens ?? 0).toLocaleString()}
                            </strong>
                          </div>
                          <div className="token-cell">
                            <span>Reasoning</span>
                            <strong className="num-font">
                              {(usage.reasoning_tokens ?? 0).toLocaleString()}
                            </strong>
                          </div>
                        </div>
                      </section>
                    )}

                    {diffText && (
                      <section className="audit-section">
                        <div className="audit-section-head">File Diff</div>
                        <pre className="audit-code">
                          {diffText.split("\n").map((line, i) => {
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
                      </section>
                    )}

                    {blobRef && (
                      <section className="audit-section">
                        <div className="audit-section-head">
                          <span>外置证据 ($ref:{blobRef})</span>
                          <button
                            type="button"
                            className="text-toggle-btn"
                            disabled={blob.loading}
                            onClick={() => void loadBlob(blobRef, 0)}
                          >
                            {blob.loading ? "加载中…" : "分页预览"}
                          </button>
                        </div>
                        {blob.error && <div className="audit-err">{blob.error}</div>}
                        {blob.slice && (
                          <div className="blob-panel">
                            <div className="blob-bar">
                              <span className="num-font">
                                {blob.slice.offset}–
                                {blob.slice.offset + blob.slice.content.length} /{" "}
                                {blob.slice.total_chars}
                              </span>
                              <div className="blob-nav">
                                <button
                                  type="button"
                                  className="btn-ghost-sm"
                                  disabled={blob.slice.offset <= 0 || blob.loading}
                                  onClick={() =>
                                    void loadBlob(blobRef, Math.max(0, blob.slice!.offset - 6000))
                                  }
                                >
                                  上一页
                                </button>
                                <button
                                  type="button"
                                  className="btn-ghost-sm"
                                  disabled={!blob.slice.has_more || blob.loading}
                                  onClick={() =>
                                    void loadBlob(blobRef, blob.slice!.offset + blob.slice!.limit)
                                  }
                                >
                                  下一页
                                </button>
                              </div>
                            </div>
                            <pre className="audit-code">{blob.slice.content}</pre>
                          </div>
                        )}
                      </section>
                    )}

                    <section className="audit-section">
                      <div className="audit-section-head">Three-Channel Payload</div>
                      <pre className="audit-code">{JSON.stringify(payload, null, 2)}</pre>
                    </section>
                  </>
                ) : (
                  <pre className="audit-code">{JSON.stringify(rec, null, 2)}</pre>
                )}
              </div>
            </>
          );
        })()
      )}
    </>
  );

  if (embedded) {
    return <div className="audit-embedded">{innerContent}</div>;
  }

  return (
    <aside className="audit-sheet" aria-label="深度审计抽屉">
      {innerContent}
    </aside>
  );
}
