"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import { ConversationSummary } from "../lib/api";

export type PaletteAction = {
  id: string;
  group: string;
  label: string;
  hint?: string;
  run: () => void;
};

type Props = {
  open: boolean;
  onClose: () => void;
  conversations: ConversationSummary[];
  actions: PaletteAction[];
  onSelectConversation: (id: string) => void;
};

export function CommandPalette({
  open,
  onClose,
  conversations,
  actions,
  onSelectConversation,
}: Props) {
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (open) {
      setQuery("");
      setCursor(0);
      setTimeout(() => inputRef.current?.focus(), 20);
    }
  }, [open]);

  const items = useMemo(() => {
    const convActions: PaletteAction[] = conversations.slice(0, 12).map((c) => ({
      id: `conv_${c.conversation_id}`,
      group: "切换对话",
      label: c.title || `会话 ${c.conversation_id.slice(-6)}`,
      hint: c.status,
      run: () => onSelectConversation(c.conversation_id),
    }));
    const all = [...actions, ...convActions];
    const q = query.trim().toLowerCase();
    if (!q) return all;
    return all.filter(
      (item) =>
        item.label.toLowerCase().includes(q) ||
        item.group.toLowerCase().includes(q) ||
        (item.hint || "").toLowerCase().includes(q)
    );
  }, [actions, conversations, onSelectConversation, query]);

  useEffect(() => {
    setCursor(0);
  }, [query]);

  if (!open) return null;

  function handleKeyDown(e: React.KeyboardEvent) {
    if (e.key === "Escape") {
      e.preventDefault();
      onClose();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      setCursor((c) => (items.length ? (c + 1) % items.length : 0));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setCursor((c) => (items.length ? (c - 1 + items.length) % items.length : 0));
    } else if (e.key === "Enter" && items[cursor]) {
      e.preventDefault();
      items[cursor].run();
      onClose();
    }
  }

  return (
    <div className="palette-backdrop" onClick={onClose}>
      <div className="palette-card" onClick={(e) => e.stopPropagation()} onKeyDown={handleKeyDown}>
        <div className="palette-input-row">
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
            <circle cx="7" cy="7" r="4.5" stroke="currentColor" strokeWidth="1.5" />
            <path d="M10.5 10.5L13.5 13.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="输入命令、切换视图或搜索对话…"
          />
          <span className="kbd-pill">ESC</span>
        </div>

        <div className="palette-list">
          {items.length === 0 ? (
            <div className="palette-empty">未找到匹配命令或对话</div>
          ) : (
            items.map((item, idx) => (
              <button
                key={item.id}
                type="button"
                className={`palette-item ${idx === cursor ? "active" : ""}`}
                onMouseEnter={() => setCursor(idx)}
                onClick={() => {
                  item.run();
                  onClose();
                }}
              >
                <span className="palette-group">{item.group}</span>
                <span className="palette-label">{item.label}</span>
                {item.hint && <span className="palette-hint">{item.hint}</span>}
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
