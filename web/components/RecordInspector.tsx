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

  if (!entry && !inFlightTool) {
    return (
      <aside className="inspector-drawer empty">
        <div className="inspector-header">
          <span>Record Inspector</span>
        </div>
        <p className="muted">点击左侧任意模型轨迹或系统行为节点，检视精确耗时、Token 分桶、三通道返回与 Diff。</p>
      </aside>
    );
  }

  if (inFlightTool && !entry) {
    return (
      <aside className="inspector-drawer">
        <div className="inspector-header">
          <div>
            <strong>{inFlightTool.tool_name}</strong>
            <span className="badge badge-inflight">执行中 · In-Flight</span>
          </div>
          <button className="icon-btn" onClick={onClose} type="button">
            ×
          </button>
        </div>
        <div className="inspector-body">
          <div className="kv-grid">
            <span>Tool Call ID</span>
            <code>{inFlightTool.tool_call_id}</code>
            <span>Status</span>
            <span>Running (真实耗时待完成后写入)</span>
          </div>
          <h4>Arguments Preview</h4>
          <pre className="code-block">
            {JSON.stringify(inFlightTool.arguments_preview || {}, null, 2)}
          </pre>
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

  return (
    <aside className="inspector-drawer">
      <div className="inspector-header">
        <div>
          <strong>#{rec.seq} {rec.kind}</strong>
          <span className={`badge ${rec.model_visible ? "badge-model" : "badge-system"}`}>
            {rec.model_visible ? "Model Visible" : "System Behavior"}
          </span>
        </div>
        <button className="icon-btn" onClick={onClose} type="button">
          ×
        </button>
      </div>

      <div className="inspector-body">
        <div className="kv-grid">
          <span>Entry ID</span>
          <code>{rec.entry_id}</code>
          <span>Turn ID</span>
          <code>{rec.turn_id || "-"}</code>
          {rec.parent_tool_call_id && (
            <>
              <span>Parent Tool Call</span>
              <code>{rec.parent_tool_call_id}</code>
            </>
          )}
          <span>Duration</span>
          <span>{durationMs !== null ? `${durationMs.toFixed(1)} ms` : "—"}</span>
          <span>Timestamp</span>
          <span>{new Date(rec.created_at * 1000).toLocaleTimeString()}</span>
        </div>

        {usage && (
          <section className="inspector-section">
            <h4>Token Breakdown</h4>
            <div className="kv-grid">
              <span>Input Uncached</span>
              <code>{usage.input_uncached ?? 0}</code>
              <span>KV Cache Read</span>
              <code>{usage.input_cache_read ?? 0}</code>
              <span>Output Tokens</span>
              <code>{usage.output_tokens ?? 0}</code>
              <span>Reasoning</span>
              <code>{usage.reasoning_tokens ?? 0}</code>
            </div>
          </section>
        )}

        {diffText && (
          <section className="inspector-section">
            <h4>File Diff</h4>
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
                    {line}
                  </div>
                );
              })}
            </pre>
          </section>
        )}

        {blobRef && (
          <section className="inspector-section">
            <div className="section-row">
              <h4>Offloaded Evidence ($ref:{blobRef})</h4>
              <button
                className="btn-small"
                type="button"
                disabled={blobState.loading}
                onClick={() => void loadBlob(blobRef, 0)}
              >
                {blobState.loading ? "加载中..." : "预览原文"}
              </button>
            </div>
            {blobState.error && <p className="error-text">{blobState.error}</p>}
            {blobState.slice && (
              <div>
                <div className="blob-pager">
                  <span>
                    chars {blobState.slice.offset}..
                    {blobState.slice.offset + blobState.slice.content.length} /{" "}
                    {blobState.slice.total_chars}
                  </span>
                  <div className="pager-actions">
                    <button
                      type="button"
                      className="btn-small"
                      disabled={blobState.slice.offset <= 0 || blobState.loading}
                      onClick={() =>
                        void loadBlob(blobRef, Math.max(0, blobState.slice!.offset - 6000))
                      }
                    >
                      上一页
                    </button>
                    <button
                      type="button"
                      className="btn-small"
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
          <h4>Payload (Three-Channel / Raw JSON)</h4>
          <pre className="code-block">{JSON.stringify(payload, null, 2)}</pre>
        </section>

        {Object.keys(meta).length > 0 && (
          <section className="inspector-section">
            <h4>Metadata</h4>
            <pre className="code-block">{JSON.stringify(meta, null, 2)}</pre>
          </section>
        )}
      </div>
    </aside>
  );
}
