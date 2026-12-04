import { TrajectoryEntry } from "./api";

export type InFlightTool = {
  tool_call_id: string;
  tool_name: string;
  turn_id?: string | null;
  started_at: number;
  arguments_preview?: Record<string, unknown>;
};

export type ProcessStep = {
  kind: "thinking" | "tool";
  entry: TrajectoryEntry;
  label: string;
  detail: string;
  durationMs: number | null;
  isError: boolean;
  blobRef: string | null;
  diff: string | null;
  childConvId: string | null;
  checks?: Array<{ status: string; type?: string; detail?: string }>;
};

export type ChatSegment =
  | {
      type: "user";
      id: string;
      entry: TrajectoryEntry;
      content: string;
      isSteer: boolean;
      createdAt: number;
    }
  | {
      type: "compaction";
      id: string;
      entry: TrajectoryEntry;
      savedTokens: number;
      summary: string;
    }
  | {
      type: "assistant_block";
      id: string;
      turnId: string | null;
      finalEntry: TrajectoryEntry | null;
      content: string;
      steps: ProcessStep[];
      totalDurationMs: number;
      createdAt: number;
    };

const TOOL_HUMAN_LABELS: Record<string, string> = {
  list_files: "浏览目录",
  read_file: "读取文件",
  edit_file: "编辑文件",
  write_file: "写入文件",
  write_final_file: "生成交付件",
  rollback_file: "回滚文件快照",
  search_in_files: "全文搜索",
  exec_bash: "执行沙箱命令",
  change_cwd: "切换目录",
  read_evidence: "回读外置证据",
  tool_search: "发现扩展工具",
  skill_load: "加载技能指引",
  use_skill: "启用技能",
  memory_search: "检索长期记忆",
  memory_remember: "记忆偏好",
  delegate_subagent: "委派子代理",
  ask_clarification: "向你澄清",
};

export function humanizeToolName(name: string): string {
  if (TOOL_HUMAN_LABELS[name]) return TOOL_HUMAN_LABELS[name];
  if (name.startsWith("mcp_")) return `MCP · ${name.slice(4)}`;
  return name;
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || Number.isNaN(ms)) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export function summarizeEntryHuman(e: TrajectoryEntry): string {
  const p = e.payload || {};
  switch (e.kind) {
    case "user":
      return String(p.content || "").slice(0, 140);
    case "assistant": {
      const tcs = Array.isArray(p.tool_calls)
        ? (p.tool_calls as Array<{ name?: string }>).map((t) => t.name).filter(Boolean)
        : [];
      const text = String(p.content || "").trim().slice(0, 110);
      if (tcs.length > 0) {
        return `${text ? text + " · " : ""}调用 ${tcs.map((n) => humanizeToolName(String(n))).join("、")}`;
      }
      return text || "思考并规划下一步";
    }
    case "tool_result": {
      const tname = String(p.tool_name || "tool");
      const status = p.is_error ? `失败 (${String(p.error_code || "ERROR")})` : "完成";
      const ref = p.blob_ref ? ` · $ref:${String(p.blob_ref)}` : "";
      return `${humanizeToolName(tname)} · ${status}${ref}`;
    }
    case "policy_decision":
      return `策略治理 · ${String(p.tool_name || "")} → ${String(p.decision || "")} (${String(p.risk_level || "")})`;
    case "sandbox_event":
      return `沙箱执行 [${String(p.sandbox_mode || "sandbox")}] exit=${String(p.exit_code ?? "-")}`;
    case "compaction":
      return `上下文精炼 · 释放 ${Number(p.saved_tokens ?? 0).toLocaleString()} tokens`;
    case "watchdog":
      return `看门狗干预 · ${String(p.event || "watchdog")}`;
    case "system_delta":
      return `上下文状态变更 · ${Object.keys((p.changes as Record<string, unknown>) || {}).join(", ") || "state"}`;
    case "memory_distill":
      return `后台记忆蒸馏 · 新增/演进 ${Number(p.evergreen_ops ?? 0)} 条长期槽位`;
    case "wait":
      return `等待确认 (${String(p.kind || "approval")}) · ${String(p.question || "").slice(0, 90)}`;
    case "wait_resolution":
      return `确认已处理 · ${String(p.status || "")}`;
    default:
      return JSON.stringify(p).slice(0, 120);
  }
}

/**
 * Group chronological entries into clean L1 ChatSegments (Muse-inspired progressive disclosure):
 * intermediate thinking & tool calls collapse into a single Process Pill per assistant response,
 * while remaining expandable into L2 steps and inspectable in L3 AuditSheet.
 */
export function buildChatSegments(entries: TrajectoryEntry[]): ChatSegment[] {
  const segments: ChatSegment[] = [];
  let pendingSteps: ProcessStep[] = [];
  let pendingDuration = 0;

  function flushAssistantBlock(finalEntry: TrajectoryEntry | null, content: string, fallbackTs: number) {
    if (!finalEntry && pendingSteps.length === 0 && !content) return;
    segments.push({
      type: "assistant_block",
      id: finalEntry?.entry_id || pendingSteps[0]?.entry.entry_id || `blk_${segments.length}`,
      turnId: finalEntry?.turn_id ?? pendingSteps[0]?.entry.turn_id ?? null,
      finalEntry,
      content,
      steps: pendingSteps,
      totalDurationMs: pendingDuration,
      createdAt: finalEntry?.created_at ?? fallbackTs,
    });
    pendingSteps = [];
    pendingDuration = 0;
  }

  for (const e of entries) {
    if (e.kind === "compaction") {
      if (pendingSteps.length > 0) {
        flushAssistantBlock(null, "", e.created_at);
      }
      segments.push({
        type: "compaction",
        id: e.entry_id,
        entry: e,
        savedTokens: Number(e.payload?.saved_tokens ?? 0),
        summary: String(e.payload?.summary ?? ""),
      });
      continue;
    }

    if (!e.model_visible) continue;

    if (e.kind === "user") {
      if (pendingSteps.length > 0) {
        flushAssistantBlock(null, "", e.created_at);
      }
      segments.push({
        type: "user",
        id: e.entry_id,
        entry: e,
        content: String(e.payload?.content || ""),
        isSteer: e.payload?.mode === "steer",
        createdAt: e.created_at,
      });
      continue;
    }

    if (e.kind === "assistant") {
      const thinking = String(e.payload?.thinking || "").trim();
      const content = String(e.payload?.content || "").trim();
      const toolCalls = Array.isArray(e.payload?.tool_calls) ? e.payload.tool_calls : [];
      const dur = typeof e.meta?.duration_ms === "number" ? e.meta.duration_ms : 0;
      pendingDuration += dur;

      if (thinking) {
        pendingSteps.push({
          kind: "thinking",
          entry: e,
          label: "深度思考",
          detail: thinking,
          durationMs: dur || null,
          isError: false,
          blobRef: null,
          diff: null,
          childConvId: null,
        });
      }

      if (toolCalls.length > 0) {
        // Intermediate assistant step that leads into tool execution; if it also wrote interim text, keep it as a thinking note
        if (content && !thinking) {
          pendingSteps.push({
            kind: "thinking",
            entry: e,
            label: "规划步骤",
            detail: content,
            durationMs: dur || null,
            isError: false,
            blobRef: null,
            diff: null,
            childConvId: null,
          });
        }
      } else {
        // Final assistant prose for this turn
        flushAssistantBlock(e, content, e.created_at);
      }
      continue;
    }

    if (e.kind === "tool_result") {
      const p = e.payload || {};
      const dur = typeof e.meta?.duration_ms === "number" ? e.meta.duration_ms : null;
      if (dur) pendingDuration += dur;
      const uiDetails = (p.ui_details as Record<string, unknown> | undefined) || undefined;
      const structured = (p.structured_output as Record<string, unknown> | undefined) || undefined;
      const tname = String(p.tool_name || "tool");
      const blobRef =
        typeof p.blob_ref === "string"
          ? p.blob_ref
          : typeof uiDetails?.offloaded_ref_id === "string"
            ? String(uiDetails.offloaded_ref_id)
            : null;
      const diff = typeof uiDetails?.diff === "string" && uiDetails.diff.trim() ? uiDetails.diff : null;
      const childConvId =
        typeof uiDetails?.child_conversation_id === "string" ? uiDetails.child_conversation_id : null;
      const checks = Array.isArray(structured?.checks)
        ? (structured.checks as Array<{ status: string; type?: string; detail?: string }>)
        : undefined;

      pendingSteps.push({
        kind: "tool",
        entry: e,
        label: humanizeToolName(tname),
        detail: String(p.model_output || "").slice(0, 260),
        durationMs: dur,
        isError: Boolean(p.is_error),
        blobRef,
        diff,
        childConvId,
        checks,
      });
    }
  }

  if (pendingSteps.length > 0) {
    flushAssistantBlock(null, "", pendingSteps[pendingSteps.length - 1].entry.created_at);
  }

  return segments;
}

export function getGreetingByHour(): string {
  const h = new Date().getHours();
  if (h < 6) return "夜深了，需要我帮你处理什么？";
  if (h < 12) return "早上好，今天想一起推进什么？";
  if (h < 18) return "下午好，随时可以开始。";
  return "晚上好，有什么可以交给我处理？";
}
