"use client";

import React, { useEffect, useState } from "react";
import { BlobSliceResponse, TrajectoryEntry, fetchBlobSlice } from "../lib/api";

export type InFlightTool = {
  tool_call_id: string;
  tool_name: string;
  turn_id?: string | null;
  started_at: number;
  arguments_preview?: Record<string, unknown>;
};

type Props = {
  apiBase: string;
  entry: TrajectoryEntry | null;
  inFlightTool?: InFlightTool | null;
  onClose: () => void;
};

export function RecordInspector({ apiBase, entry, inFlightTool, onClose }: Props) {
  const [tab, setTab] = useState<"overview" | "raw">("overview");
  const [copied, setCopied] = useState(false);
  const [blobState, setBlobState] = useState<{
    refId: string;
    loading: boolean;
    error: string | null;
    slice: BlobSliceResponse | null;
  }>({ refId: "", loading: false, error: null, slice: null });

  const blobRef =
    entry && typeof entry.payload?.blob_ref === "string"
      ? entry.payload.blob_ref
      : entry &&
          typeof entry.payload?.ui_details === "object" &&
          entry.payload?.ui_details !== null &&
          typeof (entry.payload.ui_details as Record<string, unknown>).offloaded_ref_id === "string"
        ? String((entry.payload.ui_details as Record<string, unknown>).offloaded_ref_id)
        : null;

  useEffect(() => {
    setBlobState({ refId: blobRef || "", loading: false, error: null, slice: null });
    setTab("overview");
    setCopied(false);
  }, [entry?.entry_id, blobRef]);

  async function loadBlob(refId: string, offset = 0) {
    setBlobState((prev) => ({ ...prev, refId, loading: true, error: null }));
    try {
      const sl = await fetchBlobSlice(apiBase, refId, offset, 6000);
      setBlobState({ refId, loading: false, error: null, slice: sl });
    } catch (err) {
      setBlobState({
        refId,
        loading: false,
        error: err instanceof Error ? err.message : String(err),
        slice: null,
      });
    }
  }

  function copyJson(obj: unknown) {
    try {
      void navigator.clipboard.writeText(JSON.stringify(obj, null, 2));
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // ignore clipboard restrictions
    }
  }

  if (!entry && !inFlightTool) {
    return (
      <aside className="inspector-drawer">
        <div className="inspector-header">
          <div className="inspector-title">
            <span className="modal-eyebrow">RECORD INSPECTOR</span>
            <strong>检视面板</strong>
          </div>
          <button className="icon-btn" onClick={onClose} type="button" aria-label="Close inspector">
            ✕
          </button>
        </div>
        <div className="inspector-empty">
          <div className="empty-glyph">⌘</div>
          <p>点击任意消息、工具胶囊或轨迹节点，即可在此检视精确耗时、Token 分桶、文件 Diff 与外置 `$ref` 原文。</p>
        </div>
      </aside>
    );
  }

  if (inFlightTool && !entry) {
    return (
      <aside className="inspector-drawer">
        <div className="inspector-header">
          <div className="inspector-title">
            <span className="status-chip chip-amber">IN-FLIGHT · RUNNING</span>
            <strong>{inFlightTool.tool_name}</strong>
          </div>
          <button className="icon-btn" onClick={onClose} type="button">
            ✕
          </button>
        </div>
        <div className="inspector-body">
          <div className="meta-card">
            <div className="meta-row">
              <span>Tool Call ID</span>
              <code>{inFlightTool.tool_call_id}</code>
            </div>
            <div className="meta-row">
              <span>执行耗时</span>
              <span className="text-amber">进行中（完成后写入真实耗时）</span>
            </div>
          </div>
          <section className="inspector-section">
            <div className="section-heading">
              <span>Arguments Preview</span>
            </div>
            <pre className="code-block">
              {JSON.stringify(inFlightTool.arguments_preview || {}, null, 2)}
            </pre>
          </section>
        </div>
      </aside>
    );
  }

  const rec = entry!;
  const meta = rec.meta || {};
  const payload = rec.payload || {};
  const usage = (meta.usage as Record<string, number> | undefined) || undefined;
  const uiDetails = (payload.ui_details as Record<string, unknown> | undefined) || undefined;
  const diffText = typeof uiDetails?.diff === "string" ? uiDetails.diff : null;
  const durationMs = typeof meta.duration_ms === "number" ? meta.duration_ms : null;

  const totalInput =
    usage ? (usage.input_uncached ?? 0) + (usage.input_cache_read ?? 0) + (usage.input_cache_write ?? 0) : 0;
  const cachePct = totalInput > 0 && usage ? Math.round(((usage.input_cache_read ?? 0) / totalInput) * 100) : 0;

  return (
    <aside className="inspector-drawer">
      <div className="inspector-header">
        <div className="inspector-title">
          <div className="inspector-badges">
            <code className="seq-tag">#{rec.seq}</code>
            <span className={`status-chip ${rec.model_visible ? "chip-green" : "chip-purple"}`}>
              {rec.model_visible ? "Model Visible" : "System Behavior"}
            </span>
          </div>
          <strong>{rec.kind}</strong>
        </div>
        <button className="icon-btn" onClick={onClose} type="button" aria-label="Close inspector">
          ✕
        </button>
      </div>

      <div className="inspector-tabs">
        <button
          type="button"
          className={`sub-tab ${tab === "overview" ? "active" : ""}`}
          onClick={() => setTab("overview")}
        >
          Overview
        </button>
        <button
          type="button"
          className={`sub-tab ${tab === "raw" ? "active" : ""}`}
          onClick={() => setTab("raw")}
        >
          Raw JSON
        </button>
        <button
          type="button"
          className="btn-ghost-xs push-right"
          onClick={() => copyJson({ entry: rec })}
        >
          {copied ? "已复制 ✓" : "复制 JSON"}
        </button>
      </div>

      <div className="inspector-body">
        {tab === "overview" ? (
          <>
            <div className="meta-card">
              <div className="meta-row">
                <span>Entry ID</span>
                <code>{rec.entry_id}</code>
              </div>
              <div className="meta-row">
                <span>Turn ID</span>
                <code>{rec.turn_id || "—"}</code>
              </div>
              {rec.parent_tool_call_id && (
                <div className="meta-row">
                  <span>Parent Call</span>
                  <code>{rec.parent_tool_call_id}</code>
                </div>
              )}
              <div className="meta-row">
                <span>真实耗时</span>
                <strong className="num-font">
                  {durationMs !== null ? `${durationMs.toFixed(1)} ms` : "—"}
                </strong>
              </div>
              <div className="meta-row">
                <span>记录时间</span>
                <span className="num-font">{new Date(rec.created_at * 1000).toLocaleTimeString()}</span>
              </div>
            </div>

            {usage && (
              <section className="inspector-section">
                <div className="section-heading">
                  <span>Token 分桶</span>
                  <span className="text-green num-font">Cache {cachePct}%</span>
                </div>
                <div className="token-grid">
                  <div className="token-box">
                    <span>Uncached</span>
                    <strong className="num-font">{(usage.input_uncached ?? 0).toLocaleString()}</strong>
                  </div>
                  <div className="token-box">
                    <span>Cache Read</span>
                    <strong className="num-font text-green">{(usage.input_cache_read ?? 0).toLocaleString()}</strong>
                  </div>
                  <div className="token-box">
                    <span>Output</span>
                    <strong className="num-font">{(usage.output_tokens ?? 0).toLocaleString()}</strong>
                  </div>
                  <div className="token-box">
                    <span>Reasoning</span>
                    <strong className="num-font text-purple">{(usage.reasoning_tokens ?? 0).toLocaleString()}</strong>
                  </div>
                </div>
              </section>
            )}

            {diffText && (
              <section className="inspector-section">
                <div className="section-heading">
                  <span>File Diff</span>
                </div>
                <pre className="code-block diff-block">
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
              <section className="inspector-section">
                <div className="section-heading">
                  <span>Offloaded Evidence ($ref:{blobRef})</span>
                  <button
                    className="btn-ghost-xs"
                    type="button"
                    disabled={blobState.loading}
                    onClick={() => void loadBlob(blobRef, 0)}
                  >
                    {blobState.loading ? "读取中..." : "预览原文"}
                  </button>
                </div>
                {blobState.error && <div className="inline-alert alert-error">{blobState.error}</div>}
                {blobState.slice && (
                  <div className="blob-viewer">
                    <div className="blob-pager">
                      <span className="num-font">
                        {blobState.slice.offset}..
                        {blobState.slice.offset + blobState.slice.content.length} /{" "}
                        {blobState.slice.total_chars} chars
                      </span>
                      <div className="pager-actions">
                        <button
                          type="button"
                          className="btn-ghost-xs"
                          disabled={blobState.slice.offset <= 0 || blobState.loading}
                          onClick={() =>
                            void loadBlob(blobRef, Math.max(0, blobState.slice!.offset - 6000))
                          }
                        >
                          上一页
                        </button>
                        <button
                          type="button"
                          className="btn-ghost-xs"
                          disabled={!blobState.slice.has_more || blobState.loading}
                          onClick={() =>
                            void loadBlob(blobRef, blobState.slice!.offset + blobState.slice!.limit)
                          }
                        >
                          下一页
                        </button>
                      </div>
                    </div>
                    <pre className="code-block">{blobState.slice.content}</pre>
                  </div>
                )}
              </section>
            )}

            <section className="inspector-section">
              <div className="section-heading">
                <span>Payload</span>
              </div>
              <pre className="code-block">{JSON.stringify(payload, null, 2)}</pre>
            </section>
          </>
        ) : (
          <section className="inspector-section">
            <pre className="code-block">{JSON.stringify(rec, null, 2)}</pre>
          </section>
        )}
      </div>
    </aside>
  );
}
