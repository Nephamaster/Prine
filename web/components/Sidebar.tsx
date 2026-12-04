"use client";

import React, { useMemo, useState } from "react";
import { ConversationSummary, HealthResponse, ModelSettings } from "../lib/api";
import { ThemeMode } from "../lib/theme";
import { AgentOrb, OrbState } from "./AgentOrb";

export type NavTab = "threads" | "activity" | "capabilities";

type Props = {
  agentName: string;
  orbState: OrbState;
  statusLabel: string;
  activeTab: NavTab;
  onSelectTab: (tab: NavTab) => void;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  conversations: ConversationSummary[];
  activeConvId: string | null;
  onSelectConversation: (id: string) => void;
  onCreateConversation: () => void;
  onDeleteConversation: (id: string) => void;
  health: HealthResponse | null;
  modelSettings: ModelSettings | null;
  theme: ThemeMode;
  onToggleTheme: () => void;
  onOpenCommandPalette: () => void;
  systemEventCount: number;
};

/**
 * OpenAI Dots × Meta Muse Dual-Rail Navigation:
 * - Far-left 56px ultra-slim icon rail (always clean, monochrome, zero visual noise)
 * - Collapsible 248px borderless soft-gray Chats drawer (can fold away for Muse-grade whitespace)
 */
export function Sidebar({
  agentName,
  orbState,
  statusLabel,
  activeTab,
  onSelectTab,
  drawerOpen,
  onToggleDrawer,
  conversations,
  activeConvId,
  onSelectConversation,
  onCreateConversation,
  onDeleteConversation,
  health,
  modelSettings,
  theme,
  onToggleTheme,
  onOpenCommandPalette,
  systemEventCount,
}: Props) {
  const [search, setSearch] = useState("");

  const grouped = useMemo(() => {
    const q = search.trim().toLowerCase();
    const list = q
      ? conversations.filter(
          (c) =>
            (c.title || "").toLowerCase().includes(q) ||
            c.conversation_id.toLowerCase().includes(q)
        )
      : conversations;

    const needsReview: ConversationSummary[] = [];
    const active: ConversationSummary[] = [];
    const recent: ConversationSummary[] = [];

    for (const c of list) {
      if (c.status === "waiting") {
        needsReview.push(c);
      } else if (c.status === "running") {
        active.push(c);
      } else {
        recent.push(c);
      }
    }
    return { needsReview, active, recent };
  }, [conversations, search]);

  function renderConvItem(c: ConversationSummary) {
    const selected = c.conversation_id === activeConvId && activeTab !== "capabilities";
    const isWaiting = c.status === "waiting";
    const isRunning = c.status === "running";
    return (
      <div
        key={c.conversation_id}
        className={`rail-conv ${selected ? "selected" : ""} ${isWaiting ? "needs-review" : ""}`}
        onClick={() => {
          onSelectConversation(c.conversation_id);
          if (activeTab === "capabilities") onSelectTab("threads");
        }}
      >
        <span
          className={`conv-dot ${
            isWaiting ? "waiting" : isRunning ? "running" : c.status === "failed" ? "failed" : "idle"
          }`}
        />
        <span className="rail-conv-title">
          {c.title || `新对话 · ${c.conversation_id.slice(-6)}`}
        </span>
        <button
          type="button"
          className="rail-conv-del"
          title="删除会话"
          onClick={(e) => {
            e.stopPropagation();
            onDeleteConversation(c.conversation_id);
          }}
        >
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none">
            <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
        </button>
      </div>
    );
  }

  return (
    <div className={`dual-sidebar ${drawerOpen ? "drawer-open" : "drawer-closed"}`}>
      {/* Far-left 56px ultra-slim icon rail (Meta Muse & OpenAI Dots signature) */}
      <nav className="icon-rail" aria-label="主导航">
        <button
          type="button"
          className="icon-rail-avatar"
          onClick={() => onSelectTab("capabilities")}
          title={`${agentName} · ${statusLabel}`}
          aria-label="能力与身份设置"
        >
          <AgentOrb state={orbState} size={28} />
        </button>

        <div className="icon-rail-group">
          <button
            type="button"
            className={`icon-rail-btn rail-nav-item ${activeTab === "threads" ? "active" : ""}`}
            onClick={() => onSelectTab("threads")}
            title="Threads · 对话"
            aria-label="Threads"
          >
            <svg width="19" height="19" viewBox="0 0 20 20" fill="none">
              <path
                d="M4 5.5A2.5 2.5 0 0 1 6.5 3h7A2.5 2.5 0 0 1 16 5.5v5A2.5 2.5 0 0 1 13.5 13H9l-3.5 3v-3H6.5A2.5 2.5 0 0 1 4 10.5v-5Z"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinejoin="round"
              />
            </svg>
            {grouped.needsReview.length > 0 && <span className="icon-rail-dot amber" />}
            <span className="sr-only">Threads</span>
          </button>

          <button
            type="button"
            className="icon-rail-btn"
            onClick={onOpenCommandPalette}
            title="搜索与命令面板 (⌘K)"
            aria-label="搜索 ⌘K"
          >
            <svg width="19" height="19" viewBox="0 0 20 20" fill="none">
              <circle cx="9" cy="9" r="5.5" stroke="currentColor" strokeWidth="1.5" />
              <path d="M13.2 13.2L16.5 16.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
            </svg>
          </button>

          <button
            type="button"
            className={`icon-rail-btn rail-nav-item ${activeTab === "activity" ? "active" : ""}`}
            onClick={() => onSelectTab("activity")}
            title="Activity · 完整活动与遥测"
            aria-label="Activity"
          >
            <svg width="19" height="19" viewBox="0 0 20 20" fill="none">
              <path
                d="M3 10h3.2l2.1-5 3.4 10 2.1-5H17"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            {systemEventCount > 0 && <span className="icon-rail-dot subtle" />}
            <span className="sr-only">Activity</span>
          </button>

          <button
            type="button"
            className={`icon-rail-btn rail-nav-item ${activeTab === "capabilities" ? "active" : ""}`}
            onClick={() => onSelectTab("capabilities")}
            title="Capabilities · 模型、MCP 与外观"
            aria-label="Capabilities"
          >
            <svg width="19" height="19" viewBox="0 0 20 20" fill="none">
              <rect x="3.2" y="3.2" width="5.8" height="5.8" rx="1.6" stroke="currentColor" strokeWidth="1.5" />
              <rect x="11" y="3.2" width="5.8" height="5.8" rx="1.6" stroke="currentColor" strokeWidth="1.5" />
              <rect x="3.2" y="11" width="5.8" height="5.8" rx="1.6" stroke="currentColor" strokeWidth="1.5" />
              <rect x="11" y="11" width="5.8" height="5.8" rx="1.6" stroke="currentColor" strokeWidth="1.5" />
            </svg>
            <span className="sr-only">Capabilities</span>
          </button>

          <button
            type="button"
            className="icon-rail-btn rail-new-btn"
            onClick={onCreateConversation}
            title="新建对话"
            aria-label="新建对话"
          >
            <svg width="19" height="19" viewBox="0 0 20 20" fill="none">
              <rect x="3.5" y="3.5" width="13" height="13" rx="3.2" stroke="currentColor" strokeWidth="1.5" />
              <path d="M10 6.8v6.4M6.8 10h6.4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
            </svg>
          </button>
        </div>

        <div className="icon-rail-footer">
          <button
            type="button"
            className="icon-rail-btn rail-theme-btn"
            onClick={onToggleTheme}
            title={theme === "light" ? "切换深色 Deep Ink" : "切换浅色 Warm Paper"}
            aria-label="切换明暗主题"
          >
            {theme === "light" ? (
              <svg width="18" height="18" viewBox="0 0 20 20" fill="none">
                <path
                  d="M15.5 12.6A6 6 0 0 1 7.4 4.5a6.5 6.5 0 1 0 8.1 8.1Z"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinejoin="round"
                />
              </svg>
            ) : (
              <svg width="18" height="18" viewBox="0 0 20 20" fill="none">
                <circle cx="10" cy="10" r="3.5" stroke="currentColor" strokeWidth="1.5" />
                <path
                  d="M10 2.5v2M10 15.5v2M2.5 10h2M15.5 10h2M4.7 4.7l1.4 1.4M13.9 13.9l1.4 1.4M15.3 4.7l-1.4 1.4M6.1 13.9l-1.4 1.4"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                />
              </svg>
            )}
          </button>
        </div>
      </nav>

      {/* Collapsible borderless soft-gray Chats drawer */}
      <aside className="prine-rail" aria-label="会话列表">
        <div className="rail-drawer-head">
          <div className="identity-text">
            <strong>{agentName}</strong>
            <span>{statusLabel}</span>
          </div>
          <div className="rail-head-actions">
            <button
              type="button"
              className="icon-ghost-btn"
              onClick={onCreateConversation}
              title="新建对话"
              aria-label="新建对话"
            >
              <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                <path d="M8 3.2v9.6M3.2 8h9.6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
              </svg>
            </button>
            <button
              type="button"
              className="icon-ghost-btn"
              onClick={onToggleDrawer}
              title="收起会话列表"
              aria-label="收起会话列表"
            >
              <svg width="16" height="16" viewBox="0 0 20 20" fill="none">
                <rect x="2.5" y="3.5" width="15" height="13" rx="2.5" stroke="currentColor" strokeWidth="1.5" />
                <path d="M7.5 3.5v13" stroke="currentColor" strokeWidth="1.5" />
              </svg>
            </button>
          </div>
        </div>

        {/* Borderless Muse-style search input */}
        <div className="rail-search-row">
          <div className="rail-search-box">
            <svg width="13" height="13" viewBox="0 0 16 16" fill="none">
              <circle cx="7" cy="7" r="4.5" stroke="currentColor" strokeWidth="1.4" />
              <path d="M10.5 10.5L13.5 13.5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
            </svg>
            <input
              type="search"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="过滤会话…"
            />
            <button
              type="button"
              className="kbd-pill"
              onClick={onOpenCommandPalette}
              title="打开命令面板 (⌘K)"
            >
              ⌘K
            </button>
          </div>
        </div>

        {/* Task-Centric Grouped Conversation List */}
        <div className="rail-scroll">
          {grouped.needsReview.length > 0 && (
            <div className="rail-group">
              <div className="rail-group-label amber">待你确认 · {grouped.needsReview.length}</div>
              {grouped.needsReview.map(renderConvItem)}
            </div>
          )}

          {grouped.active.length > 0 && (
            <div className="rail-group">
              <div className="rail-group-label">进行中 · {grouped.active.length}</div>
              {grouped.active.map(renderConvItem)}
            </div>
          )}

          <div className="rail-group">
            <div className="rail-group-label">最近对话</div>
            {grouped.recent.length === 0 &&
            grouped.active.length === 0 &&
            grouped.needsReview.length === 0 ? (
              <div className="rail-empty">暂无匹配会话</div>
            ) : (
              grouped.recent.map(renderConvItem)
            )}
          </div>
        </div>

        {/* Minimal Model Status Footer */}
        <div className="rail-footer">
          <button
            type="button"
            className="rail-model-pill"
            onClick={() => onSelectTab("capabilities")}
            title="切换模型与协议"
          >
            <span
              className={`key-dot ${modelSettings?.api_key_configured ? "ok" : "warn"}`}
            />
            <div className="rail-model-copy">
              <strong>{modelSettings?.id || health?.model || "未配置模型"}</strong>
              <span>{modelSettings?.resolved_api || health?.model_api || "auto"}</span>
            </div>
          </button>
        </div>
      </aside>
    </div>
  );
}
