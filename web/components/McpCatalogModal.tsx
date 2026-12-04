"use client";

import React, { useEffect, useState } from "react";
import { McpCatalogResponse, fetchMcpCatalog, reloadMcp } from "../lib/api";

type Props = {
  apiBase: string;
  open: boolean;
  onClose: () => void;
  onReloaded: (catalog: McpCatalogResponse) => void;
};

export function McpCatalogModal({ apiBase, open, onClose, onReloaded }: Props) {
  const [catalog, setCatalog] = useState<McpCatalogResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [reloading, setReloading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function load() {
    setLoading(true);
    setError(null);
    try {
      const data = await fetchMcpCatalog(apiBase);
      setCatalog(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    if (open) {
      void load();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, apiBase]);

  if (!open) return null;

  async function handleReload() {
    setReloading(true);
    setError(null);
    try {
      await reloadMcp(apiBase);
      const fresh = await fetchMcpCatalog(apiBase);
      setCatalog(fresh);
      onReloaded(fresh);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setReloading(false);
    }
  }

  const servers = catalog?.servers || [];
  const tools = catalog?.tools || [];

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card modal-wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="modal-title-group">
            <span className="modal-eyebrow">EXTENSIONS · MCP</span>
            <h3>MCP 服务目录与热重载</h3>
          </div>
          <div className="modal-header-actions">
            <button
              type="button"
              className="btn-primary-sm"
              disabled={reloading}
              onClick={() => void handleReload()}
            >
              {reloading ? "重载中..." : "原子热重载 (DisposableScope)"}
            </button>
            <button type="button" className="icon-btn" onClick={onClose} aria-label="Close">
              ✕
            </button>
          </div>
        </div>

        <div className="modal-body">
          {error && <div className="inline-alert alert-error">{error}</div>}
          {loading ? (
            <div className="empty-placeholder">正在读取 MCP 运行状态...</div>
          ) : (
            <>
              <section className="modal-section">
                <div className="section-heading">
                  <span>MCP Servers</span>
                  <span className="count-pill">{servers.length}</span>
                </div>
                {servers.length === 0 ? (
                  <p className="muted-copy">当前未在 `.prine/mcp.json` 中配置 MCP Server。</p>
                ) : (
                  <div className="server-grid">
                    {servers.map((srv) => {
                      const ok = srv.status === "connected";
                      return (
                        <div key={srv.name} className={`server-card ${ok ? "ok" : "degraded"}`}>
                          <div className="server-card-top">
                            <span className={`dot ${ok ? "dot-green" : "dot-amber"}`} />
                            <strong>{srv.name}</strong>
                            <span className="mono-tag">{srv.transport || "stdio"}</span>
                          </div>
                          <div className="server-card-meta">
                            <span>状态: {srv.status}</span>
                            <span>工具数: {srv.tool_count ?? 0}</span>
                          </div>
                          {srv.last_error && (
                            <div className="server-error" title={srv.last_error}>
                              {srv.last_error}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </section>

              <section className="modal-section">
                <div className="section-heading">
                  <span>Registered MCP Tools (Deferred by Default)</span>
                  <span className="count-pill">{tools.length}</span>
                </div>
                {tools.length === 0 ? (
                  <p className="muted-copy">暂无已连接的 MCP 工具（可通过 `tool_search` 在对话中按需激活）。</p>
                ) : (
                  <div className="tool-table">
                    {tools.map((t) => (
                      <div key={t.name} className="tool-table-row">
                        <code className="tool-name-code">{t.name}</code>
                        <span className="mono-tag">{t.server}</span>
                        <span className={`status-chip ${t.deferred ? "chip-muted" : "chip-green"}`}>
                          {t.deferred ? "deferred" : "eager"}
                        </span>
                        {t.drifted && (
                          <span className="status-chip chip-red">SCHEMA DRIFT · HIGH RISK</span>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
