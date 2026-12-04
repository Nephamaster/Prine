export type UsageTotal = {
  input_uncached: number;
  input_cache_read: number;
  input_cache_write: number;
  output_tokens: number;
  reasoning_tokens: number;
};

export type ConversationUsage = {
  total?: UsageTotal;
  kv_cache_hit_ratio?: number;
  last_context_tokens?: number;
  model_calls?: number;
};

export type WaitRecord = {
  wait_id: string;
  conversation_id: string;
  turn_id: string;
  tool_call_id?: string | null;
  kind: "approval" | "clarification" | "external_reconcile" | string;
  status: string;
  payload: Record<string, unknown>;
  resolution?: Record<string, unknown> | null;
  created_at: number;
  resolved_at?: number | null;
};

export type ConversationSummary = {
  conversation_id: string;
  parent_id?: string | null;
  owner_task_id?: string | null;
  title: string;
  status: string;
  generation: number;
  provider_session_id: string;
  created_at: number;
  updated_at: number;
  pending_waits?: WaitRecord[];
  usage?: ConversationUsage;
  agent?: {
    cwd?: string;
    active_tools?: string[];
  };
  sandbox_mode?: string;
};

export type TrajectoryEntry = {
  seq: number;
  entry_id: string;
  conversation_id: string;
  turn_id: string | null;
  parent_entry_id: string | null;
  parent_tool_call_id: string | null;
  kind: string;
  payload: Record<string, unknown>;
  meta: Record<string, unknown>;
  model_visible: boolean;
  created_at: number;
};

export type TrajectoryPage = {
  conversation_id: string;
  entries: TrajectoryEntry[];
  has_more: boolean;
  next_before_seq: number | null;
};

export type HealthResponse = {
  status: string;
  service: string;
  sqlite_ok: boolean;
  profile: string;
  model: string;
  model_api?: string;
  sandbox_mode: string;
  extensions: string[];
  compaction_thresholds: {
    background_tokens: number;
    blocking_tokens: number;
  };
};

export type ModelSettings = {
  id: string;
  api: "auto" | "openai_responses" | "openai_compatible" | "anthropic";
  resolved_api: "openai_responses" | "openai_compatible" | "anthropic" | string;
  base_url: string;
  api_key_env: string;
  api_key_configured: boolean;
  api_key_source: "runtime_override" | "env" | "missing" | string;
  context_window_tokens: number;
  max_output_tokens: number | null;
  temperature: number | null;
  reasoning_effort: string | null;
  reasoning_summary: string | null;
  anthropic_version: string;
  request_timeout_s: number;
  config_path: string | null;
  persisted_to_config?: boolean;
};

export type UpdateModelSettingsPayload = {
  id?: string;
  api?: string;
  base_url?: string;
  api_key_env?: string;
  api_key?: string;
  clear_api_key_override?: boolean;
  context_window_tokens?: number;
  max_output_tokens?: number | null;
  clear_max_output_tokens?: boolean;
  temperature?: number | null;
  clear_temperature?: boolean;
  reasoning_effort?: string | null;
  clear_reasoning_effort?: boolean;
  reasoning_summary?: string | null;
  clear_reasoning_summary?: boolean;
  request_timeout_s?: number;
  persist_to_config?: boolean;
};

export type BlobSliceResponse = {
  ref_id: string;
  sha256: string;
  content: string;
  offset: number;
  limit: number;
  total_chars: number;
  has_more: boolean;
};

export type McpCatalogResponse = {
  enabled: boolean;
  servers: Array<{
    name: string;
    status: string;
    transport?: string;
    tool_count?: number;
    consecutive_failures?: number;
    last_error?: string | null;
  }>;
  tools: Array<{
    name: string;
    remote_name?: string;
    server: string;
    risk_level?: string;
    deferred: boolean;
    drifted?: boolean;
  }>;
};

export const DEFAULT_API_BASE = "/prine-api";

function endpoint(apiBase: string, path: string): string {
  return `${apiBase.replace(/\/$/, "")}${path}`;
}

async function parseJson<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`HTTP ${res.status}: ${body || res.statusText}`);
  }
  return (await res.json()) as T;
}

export async function fetchHealth(apiBase = DEFAULT_API_BASE): Promise<HealthResponse> {
  return parseJson(await fetch(endpoint(apiBase, "/api/v1/health"), { cache: "no-store" }));
}

export async function fetchModelSettings(apiBase = DEFAULT_API_BASE): Promise<ModelSettings> {
  return parseJson(
    await fetch(endpoint(apiBase, "/api/v1/settings/model"), { cache: "no-store" })
  );
}

export async function updateModelSettings(
  payload: UpdateModelSettingsPayload,
  apiBase = DEFAULT_API_BASE
): Promise<ModelSettings> {
  return parseJson(
    await fetch(endpoint(apiBase, "/api/v1/settings/model"), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
  );
}

export async function listConversations(
  apiBase = DEFAULT_API_BASE
): Promise<{ conversations: ConversationSummary[] }> {
  return parseJson(await fetch(endpoint(apiBase, "/api/v1/conversations"), { cache: "no-store" }));
}

export async function createConversation(
  title = "",
  apiBase = DEFAULT_API_BASE
): Promise<ConversationSummary> {
  return parseJson(
    await fetch(endpoint(apiBase, "/api/v1/conversations"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    })
  );
}

export async function getConversation(
  convId: string,
  apiBase = DEFAULT_API_BASE
): Promise<ConversationSummary> {
  return parseJson(
    await fetch(endpoint(apiBase, `/api/v1/conversations/${encodeURIComponent(convId)}`), {
      cache: "no-store",
    })
  );
}

export async function deleteConversation(
  convId: string,
  apiBase = DEFAULT_API_BASE
): Promise<void> {
  await parseJson(
    await fetch(endpoint(apiBase, `/api/v1/conversations/${encodeURIComponent(convId)}`), {
      method: "DELETE",
    })
  );
}

export async function fetchTrajectory(
  convId: string,
  opts: { beforeSeq?: number | null; limit?: number; includeSystem?: boolean } = {},
  apiBase = DEFAULT_API_BASE
): Promise<TrajectoryPage> {
  const params = new URLSearchParams();
  if (opts.beforeSeq != null) params.set("before_seq", String(opts.beforeSeq));
  params.set("limit", String(opts.limit ?? 50));
  params.set("include_system", String(opts.includeSystem ?? true));
  return parseJson(
    await fetch(
      endpoint(
        apiBase,
        `/api/v1/conversations/${encodeURIComponent(convId)}/trajectory?${params.toString()}`
      ),
      { cache: "no-store" }
    )
  );
}

export async function submitMessage(
  convId: string,
  payload: {
    content: string;
    requestId?: string;
    whenBusy?: "steer" | "follow_up" | "reject";
    responseStyle?: "natural" | "concise" | "detailed";
  },
  apiBase = DEFAULT_API_BASE
): Promise<Record<string, unknown>> {
  const reqId =
    payload.requestId ||
    (typeof crypto !== "undefined" && "randomUUID" in crypto
      ? `req_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`
      : `req_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`);

  return parseJson(
    await fetch(
      endpoint(apiBase, `/api/v1/conversations/${encodeURIComponent(convId)}/submissions`),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content: payload.content,
          request_id: reqId,
          when_busy: payload.whenBusy ?? "follow_up",
          response_style: payload.responseStyle,
        }),
      }
    )
  );
}

export async function resolveWait(
  convId: string,
  waitId: string,
  payload: {
    decision: "approve" | "deny" | "answer" | "cancel";
    sessionGrant?: boolean;
    answer?: string;
    comment?: string;
  },
  apiBase = DEFAULT_API_BASE
): Promise<WaitRecord> {
  return parseJson(
    await fetch(
      endpoint(
        apiBase,
        `/api/v1/conversations/${encodeURIComponent(convId)}/waits/${encodeURIComponent(waitId)}`
      ),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          decision: payload.decision,
          session_grant: payload.sessionGrant ?? false,
          answer: payload.answer,
          comment: payload.comment,
        }),
      }
    )
  );
}

export async function triggerCompact(
  convId: string,
  apiBase = DEFAULT_API_BASE
): Promise<Record<string, unknown>> {
  return parseJson(
    await fetch(endpoint(apiBase, `/api/v1/conversations/${encodeURIComponent(convId)}/compact`), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    })
  );
}

export async function triggerAbort(
  convId: string,
  apiBase = DEFAULT_API_BASE
): Promise<Record<string, unknown>> {
  return parseJson(
    await fetch(endpoint(apiBase, `/api/v1/conversations/${encodeURIComponent(convId)}/abort`), {
      method: "POST",
    })
  );
}

export async function fetchBlobSlice(
  refId: string,
  offset = 0,
  limit = 6000,
  apiBase = DEFAULT_API_BASE
): Promise<BlobSliceResponse> {
  const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
  return parseJson(
    await fetch(
      endpoint(apiBase, `/api/v1/blobs/${encodeURIComponent(refId)}?${params.toString()}`),
      { cache: "no-store" }
    )
  );
}

export async function fetchMcpCatalog(apiBase = DEFAULT_API_BASE): Promise<McpCatalogResponse> {
  return parseJson(await fetch(endpoint(apiBase, "/api/v1/mcp/catalog"), { cache: "no-store" }));
}

export async function reloadMcp(apiBase = DEFAULT_API_BASE): Promise<Record<string, unknown>> {
  return parseJson(
    await fetch(endpoint(apiBase, "/api/v1/mcp/reload"), {
      method: "POST",
    })
  );
}

export type StreamEventHandler = (eventType: string, data: Record<string, unknown>) => void;

export function subscribeConversationEvents(
  convId: string,
  onEvent: StreamEventHandler,
  onError?: (err: Error) => void,
  apiBase = DEFAULT_API_BASE
): () => void {
  const controller = new AbortController();
  let attempt = 0;

  const connect = async () => {
    while (!controller.signal.aborted) {
      try {
        const res = await fetch(
          endpoint(apiBase, `/api/v1/conversations/${encodeURIComponent(convId)}/events`),
          {
            method: "GET",
            headers: { Accept: "text/event-stream" },
            cache: "no-store",
            signal: controller.signal,
          }
        );
        if (!res.ok || !res.body) {
          throw new Error(`SSE 连接失败 (HTTP ${res.status})`);
        }
        attempt = 0;

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";

        while (!controller.signal.aborted) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split("\n\n");
          buffer = frames.pop() ?? "";

          for (const frame of frames) {
            const lines = frame.split("\n");
            let evName = "";
            const dataLines: string[] = [];
            for (const line of lines) {
              if (line.startsWith("event:")) {
                evName = line.slice(6).trim();
              } else if (line.startsWith("data:")) {
                dataLines.push(line.slice(5).trim());
              }
            }
            if (!evName || dataLines.length === 0) continue;
            try {
              const parsed = JSON.parse(dataLines.join("\n")) as Record<string, unknown>;
              onEvent(evName, parsed);
            } catch {
              // ignore heartbeat or malformed partial chunk
            }
          }
        }
      } catch (err) {
        if (controller.signal.aborted) return;
        attempt += 1;
        if (attempt === 1 && onError) {
          onError(err instanceof Error ? err : new Error(String(err)));
        }
      }

      if (controller.signal.aborted) return;
      const delay = Math.min(8000, 600 * Math.pow(1.8, Math.min(attempt, 5)));
      await new Promise((r) => setTimeout(r, delay));
    }
  };

  void connect();
  return () => controller.abort();
}
