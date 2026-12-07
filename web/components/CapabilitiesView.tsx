"use client";

import React, { useEffect, useState } from "react";
import {
  HealthResponse,
  McpCatalogResponse,
  ModelSettings,
  fetchMcpCatalog,
  reloadMcp,
  updateModelSettings,
} from "../lib/api";
import { ACCENT_PRESETS, AccentId, ThemeMode, UiPreferences } from "../lib/theme";
import { AgentOrb } from "./AgentOrb";

type Props = {
  prefs: UiPreferences;
  onUpdatePrefs: (next: Partial<UiPreferences>) => void;
  health: HealthResponse | null;
  modelSettings: ModelSettings | null;
  mcpCatalog: McpCatalogResponse | null;
  onModelSaved: (updated: ModelSettings) => void;
  onMcpUpdated: (catalog: McpCatalogResponse) => void;
};

type ProtocolPreset = {
  key: string;
  name: string;
  caption: string;
  api: "openai_responses" | "openai_compatible" | "anthropic";
  id: string;
  baseUrl: string;
  apiKeyEnv: string;
  temperature: string;
  reasoningEffort: string;
  reasoningSummary: string;
};

const MODEL_PRESETS: ProtocolPreset[] = [
  {
    key: "openai",
    name: "OpenAI Official",
    caption: "GPT-6.2 · /v1/responses",
    api: "openai_responses",
    id: "gpt-6.2-sol",
    baseUrl: "https://api.openai.com/v1",
    apiKeyEnv: "OPENAI_API_KEY",
    temperature: "",
    reasoningEffort: "medium",
    reasoningSummary: "auto",
  },
  {
    key: "compat",
    name: "OpenAI 兼容",
    caption: "vLLM / Qwen / DeepSeek / MiniMax",
    api: "openai_compatible",
    id: "qwen3-32b",
    baseUrl: "http://127.0.0.1:9999/v1",
    apiKeyEnv: "LLM_API_KEY",
    temperature: "0.0",
    reasoningEffort: "",
    reasoningSummary: "",
  },
  {
    key: "anthropic",
    name: "Anthropic Claude",
    caption: "Claude 4.x · /v1/messages",
    api: "anthropic",
    id: "claude-sonnet-4-5",
    baseUrl: "https://api.anthropic.com",
    apiKeyEnv: "ANTHROPIC_API_KEY",
    temperature: "0.0",
    reasoningEffort: "medium",
    reasoningSummary: "",
  },
];

export function CapabilitiesView({
  prefs,
  onUpdatePrefs,
  health,
  modelSettings,
  mcpCatalog,
  onModelSaved,
  onMcpUpdated,
}: Props) {
  const [nameInput, setNameInput] = useState(prefs.agentName);
  const [apiFormat, setApiFormat] = useState<string>("auto");
  const [modelId, setModelId] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKeyEnv, setApiKeyEnv] = useState("OPENAI_API_KEY");
  const [runtimeKey, setRuntimeKey] = useState("");
  const [clearKeyOverride, setClearKeyOverride] = useState(false);
  const [temperature, setTemperature] = useState("");
  const [reasoningEffort, setReasoningEffort] = useState("");
  const [reasoningSummary, setReasoningSummary] = useState("auto");
  const [contextWindow, setContextWindow] = useState("128000");
  const [maxOutputTokens, setMaxOutputTokens] = useState("");
  const [timeoutSec, setTimeoutSec] = useState("120");
  const [persistYaml, setPersistYaml] = useState(false);

  const [savingModel, setSavingModel] = useState(false);
  const [modelNotice, setModelNotice] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [reloadingMcp, setReloadingMcp] = useState(false);
  const [mcpError, setMcpError] = useState<string | null>(null);

  useEffect(() => {
    setNameInput(prefs.agentName);
  }, [prefs.agentName]);

  useEffect(() => {
    if (!modelSettings) return;
    setApiFormat(modelSettings.api);
    setModelId(modelSettings.id);
    setBaseUrl(modelSettings.base_url);
    setApiKeyEnv(modelSettings.api_key_env);
    setTemperature(modelSettings.temperature === null ? "" : String(modelSettings.temperature));
    setReasoningEffort(modelSettings.reasoning_effort || "");
    setReasoningSummary(modelSettings.reasoning_summary || "");
    setContextWindow(String(modelSettings.context_window_tokens));
    setMaxOutputTokens(
      modelSettings.max_output_tokens === null ? "" : String(modelSettings.max_output_tokens)
    );
    setTimeoutSec(String(modelSettings.request_timeout_s));
  }, [modelSettings]);

  function applyPreset(p: ProtocolPreset) {
    setApiFormat(p.api);
    setModelId(p.id);
    setBaseUrl(p.baseUrl);
    setApiKeyEnv(p.apiKeyEnv);
    setTemperature(p.temperature);
    setReasoningEffort(p.reasoningEffort);
    setReasoningSummary(p.reasoningSummary);
    setModelNotice({ kind: "ok", text: `已填入「${p.name}」推荐参数，点击保存即可热切换。` });
  }

  async function handleSaveModel(e: React.FormEvent) {
    e.preventDefault();
    setModelNotice(null);

    const idTrim = modelId.trim();
    const baseTrim = baseUrl.trim();
    const tempTrim = temperature.trim();
    const maxTrim = maxOutputTokens.trim();
    const effortTrim = reasoningEffort.trim();
    const summaryTrim = reasoningSummary.trim();

    if (!idTrim) {
      setModelNotice({ kind: "err", text: "模型 ID (model.id) 不能为空。" });
      return;
    }
    if (!baseTrim) {
      setModelNotice({ kind: "err", text: "API Base URL 不能为空。" });
      return;
    }
    try {
      const parsed = new URL(baseTrim);
      if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || !parsed.host || /\s/.test(baseTrim)) {
        setModelNotice({ kind: "err", text: "API Base URL 必须是合法的 http:// 或 https:// 地址。" });
        return;
      }
    } catch {
      setModelNotice({ kind: "err", text: "API Base URL 必须是合法的 http:// 或 https:// 地址。" });
      return;
    }

    let parsedTemp: number | null = null;
    if (tempTrim !== "") {
      parsedTemp = Number(tempTrim);
      if (!Number.isFinite(parsedTemp) || parsedTemp < 0 || parsedTemp > 2) {
        setModelNotice({ kind: "err", text: "Temperature 必须为 0.0 ~ 2.0 之间的数值，或留空。" });
        return;
      }
    }

    const parsedCtx = Number(contextWindow.trim());
    if (!Number.isFinite(parsedCtx) || !Number.isInteger(parsedCtx) || parsedCtx < 1024) {
      setModelNotice({ kind: "err", text: "Context Window Tokens 必须是 >= 1024 的整数。" });
      return;
    }

    let parsedMaxOut: number | null = null;
    if (maxTrim !== "") {
      parsedMaxOut = Number(maxTrim);
      if (!Number.isFinite(parsedMaxOut) || !Number.isInteger(parsedMaxOut) || parsedMaxOut < 1) {
        setModelNotice({ kind: "err", text: "Max Output Tokens 必须是 >= 1 的正整数，或留空。" });
        return;
      }
    }

    const parsedTimeout = Number(timeoutSec.trim());
    if (!Number.isFinite(parsedTimeout) || parsedTimeout < 5) {
      setModelNotice({ kind: "err", text: "Request Timeout (s) 必须 >= 5 秒。" });
      return;
    }

    setSavingModel(true);
    try {
      const updated = await updateModelSettings({
        api: apiFormat,
        id: idTrim,
        base_url: baseTrim,
        api_key_env: apiKeyEnv.trim(),
        api_key: runtimeKey.trim() || undefined,
        clear_api_key_override: clearKeyOverride,
        temperature: parsedTemp,
        clear_temperature: tempTrim === "",
        max_output_tokens: parsedMaxOut,
        clear_max_output_tokens: maxTrim === "",
        reasoning_effort: effortTrim || null,
        clear_reasoning_effort: effortTrim === "",
        reasoning_summary: summaryTrim || null,
        clear_reasoning_summary: summaryTrim === "",
        context_window_tokens: parsedCtx,
        request_timeout_s: parsedTimeout,
        persist_to_config: persistYaml,
      });
      setRuntimeKey("");
      setClearKeyOverride(false);
      onModelSaved(updated);
      setModelNotice({
        kind: "ok",
        text:
          `已即时热切换至 ${updated.id}（${updated.resolved_api}）` +
          (updated.persisted_to_config ? "，并同步写入 config.yaml（不含明文 Key）" : ""),
      });
    } catch (err) {
      setModelNotice({
        kind: "err",
        text: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setSavingModel(false);
    }
  }

  async function handleReloadMcp() {
    setReloadingMcp(true);
    setMcpError(null);
    try {
      await reloadMcp();
      const fresh = await fetchMcpCatalog();
      onMcpUpdated(fresh);
    } catch (err) {
      setMcpError(err instanceof Error ? err.message : String(err));
    } finally {
      setReloadingMcp(false);
    }
  }

  const servers = mcpCatalog?.servers || [];
  const tools = mcpCatalog?.tools || [];

  return (
    <section className="capabilities-view">
      <div className="capabilities-column">
        <header className="cap-page-head">
          <span className="cap-eyebrow">PRINE CAPABILITIES</span>
          <h1>能力、模型与外观设置</h1>
          <p>
            在一个清爽的控制舱内管理你的智能体人格配色、多协议模型热切换、MCP 外部连接器与安全治理状态。
          </p>
        </header>

        {/* 1. Persona & Accent Spill (OpenAI Dots Signature) */}
        <div className="cap-card">
          <div className="cap-card-head">
            <div>
              <h2>身份与动态主色</h2>
              <p>选择你的主题画布与 Accent Spill 主色，实时浸润到生命体徽标与关键交互中。</p>
            </div>
            <AgentOrb state="idle" size={38} />
          </div>

          <div className="persona-row">
            <label className="field-block">
              <span>Agent 显示名称</span>
              <input
                type="text"
                maxLength={24}
                value={nameInput}
                onChange={(e) => {
                  setNameInput(e.target.value);
                  if (e.target.value.trim()) {
                    onUpdatePrefs({ agentName: e.target.value.trim() });
                  }
                }}
                placeholder="Prine"
              />
            </label>

            <div className="field-block">
              <span>画布模式</span>
              <div className="segmented-control">
                {(["light", "dark"] as ThemeMode[]).map((mode) => (
                  <button
                    key={mode}
                    type="button"
                    className={prefs.theme === mode ? "active" : ""}
                    onClick={() => onUpdatePrefs({ theme: mode })}
                  >
                    {mode === "light" ? "Warm Paper 浅色" : "Deep Ink 深色"}
                  </button>
                ))}
              </div>
            </div>
          </div>

          <div className="accent-picker">
            {ACCENT_PRESETS.map((preset) => {
              const active = prefs.accent === preset.id;
              const swatchColor = prefs.theme === "light" ? preset.light : preset.dark;
              return (
                <button
                  key={preset.id}
                  type="button"
                  className={`accent-swatch-card ${active ? "active" : ""}`}
                  onClick={() => onUpdatePrefs({ accent: preset.id as AccentId })}
                >
                  <span
                    className="swatch-dot"
                    style={{
                      background: `linear-gradient(135deg, ${preset.orbFrom}, ${preset.orbTo})`,
                      boxShadow: active ? `0 0 0 3px ${swatchColor}33` : undefined,
                    }}
                  />
                  <div className="swatch-copy">
                    <strong>{preset.name}</strong>
                    <span>{preset.tagline}</span>
                  </div>
                </button>
              );
            })}
          </div>
        </div>

        {/* 2. Multi-Protocol Model Gateway */}
        <div className="cap-card">
          <div className="cap-card-head">
            <div>
              <h2>模型与多协议网关</h2>
              <p>无缝接入 OpenAI 官方 Responses（GPT-6.2+）、OpenAI 兼容接口与 Anthropic Messages，即时热生效。</p>
            </div>
            {modelSettings && (
              <span className="pill-accent">生效: {modelSettings.resolved_api}</span>
            )}
          </div>

          <div className="protocol-presets">
            {MODEL_PRESETS.map((p) => (
              <button
                key={p.key}
                type="button"
                className={`protocol-card ${apiFormat === p.api ? "active" : ""}`}
                onClick={() => applyPreset(p)}
              >
                <strong>{p.name}</strong>
                <span>{p.caption}</span>
              </button>
            ))}
          </div>

          <form
            className="cap-form"
            noValidate
            onChange={() => {
              if (modelNotice?.kind === "err") setModelNotice(null);
            }}
            onSubmit={(e) => void handleSaveModel(e)}
          >
            <div className="cap-form-grid">
              <label className="field-block">
                <span>协议格式 (api)</span>
                <select value={apiFormat} onChange={(e) => setApiFormat(e.target.value)}>
                  <option value="auto">auto（自动推断）</option>
                  <option value="openai_responses">openai_responses (/v1/responses)</option>
                  <option value="openai_compatible">openai_compatible (/v1/chat/completions)</option>
                  <option value="anthropic">anthropic (/v1/messages)</option>
                </select>
              </label>

              <label className="field-block">
                <span>模型 ID (model.id)</span>
                <input
                  type="text"
                  required
                  value={modelId}
                  onChange={(e) => setModelId(e.target.value)}
                  placeholder="gpt-6.2-sol / gpt-6.2-astra / qwen3-32b"
                />
              </label>

              <label className="field-block span-2">
                <span>API Base URL</span>
                <input
                  type="text"
                  required
                  value={baseUrl}
                  onChange={(e) => setBaseUrl(e.target.value)}
                  placeholder="https://api.openai.com/v1"
                />
              </label>

              <label className="field-block">
                <span className="field-head-inline">
                  <span>API Key 环境变量名</span>
                  <em className={modelSettings?.api_key_configured ? "text-green" : "text-amber"}>
                    {modelSettings?.api_key_configured
                      ? `● ${modelSettings.api_key_source}`
                      : "○ 未检测到"}
                  </em>
                </span>
                <input
                  type="text"
                  value={apiKeyEnv}
                  onChange={(e) => setApiKeyEnv(e.target.value)}
                  placeholder="OPENAI_API_KEY"
                />
              </label>

              <label className="field-block">
                <span>临时 API Key（仅存后端内存，永不落盘）</span>
                <input
                  type="password"
                  value={runtimeKey}
                  onChange={(e) => {
                    setRuntimeKey(e.target.value);
                    if (e.target.value) setClearKeyOverride(false);
                  }}
                  placeholder="留空则继续使用环境变量"
                  autoComplete="off"
                />
              </label>

              <label className="field-block">
                <span>Temperature（推理模型建议留空）</span>
                <input
                  type="text"
                  value={temperature}
                  onChange={(e) => setTemperature(e.target.value)}
                  placeholder="留空即 null，或 0.0 ~ 2.0"
                />
              </label>

              <label className="field-block">
                <span>Reasoning Effort</span>
                <select
                  value={reasoningEffort}
                  onChange={(e) => setReasoningEffort(e.target.value)}
                >
                  <option value="">默认 / 不指定</option>
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                  <option value="xhigh">xhigh</option>
                </select>
              </label>

              <label className="field-block">
                <span>Reasoning Summary（Responses API）</span>
                <select
                  value={reasoningSummary}
                  onChange={(e) => setReasoningSummary(e.target.value)}
                >
                  <option value="">关闭</option>
                  <option value="auto">auto</option>
                  <option value="concise">concise</option>
                  <option value="detailed">detailed</option>
                </select>
              </label>

              <label className="field-block">
                <span>Context Window Tokens</span>
                <input
                  type="number"
                  min={1024}
                  value={contextWindow}
                  onChange={(e) => setContextWindow(e.target.value)}
                />
              </label>

              <label className="field-block">
                <span>Max Output Tokens（可选）</span>
                <input
                  type="number"
                  min={64}
                  value={maxOutputTokens}
                  onChange={(e) => setMaxOutputTokens(e.target.value)}
                  placeholder="留空使用模型默认"
                />
              </label>

              <label className="field-block">
                <span>Request Timeout (s)</span>
                <input
                  type="number"
                  min={5}
                  value={timeoutSec}
                  onChange={(e) => setTimeoutSec(e.target.value)}
                />
              </label>
            </div>

            <div className="cap-form-checks">
              {modelSettings?.api_key_source === "runtime_override" && (
                <label className="check-item">
                  <input
                    type="checkbox"
                    checked={clearKeyOverride}
                    onChange={(e) => setClearKeyOverride(e.target.checked)}
                  />
                  <span>清除当前内存临时 Key（回落环境变量）</span>
                </label>
              )}
              {modelSettings?.config_path && (
                <label className="check-item">
                  <input
                    type="checkbox"
                    checked={persistYaml}
                    onChange={(e) => setPersistYaml(e.target.checked)}
                  />
                  <span>
                    将非密钥配置同步保存到 <code>config.yaml</code>
                  </span>
                </label>
              )}
            </div>

            {modelNotice && (
              <div className={`cap-notice ${modelNotice.kind === "ok" ? "ok" : "err"}`}>
                {modelNotice.text}
              </div>
            )}

            <div className="cap-form-footer">
              <button type="submit" className="btn-accent" disabled={savingModel}>
                {savingModel ? "应用中…" : "保存并热切换模型"}
              </button>
            </div>
          </form>
        </div>

        {/* 3. Connected MCP Extensions */}
        <div className="cap-card">
          <div className="cap-card-head">
            <div>
              <h2>MCP 连接器与懒加载工具</h2>
              <p>
                单服隔离、指数退避与 <code>schema_hash</code> 防篡改锁定；修改 <code>.prine/mcp.json</code> 后可在此无损热重载。
              </p>
            </div>
            <button
              type="button"
              className="btn-soft"
              disabled={reloadingMcp}
              onClick={() => void handleReloadMcp()}
            >
              {reloadingMcp ? "热重载中…" : "原子热重载"}
            </button>
          </div>

          {mcpError && <div className="cap-notice err">{mcpError}</div>}

          {servers.length === 0 ? (
            <p className="muted-text">当前 `.prine/mcp.json` 未配置 MCP Server。</p>
          ) : (
            <div className="mcp-server-grid">
              {servers.map((srv) => {
                const ok = srv.status === "connected";
                return (
                  <div key={srv.name} className={`mcp-server-card ${ok ? "ok" : "degraded"}`}>
                    <div className="mcp-server-top">
                      <span className={`conv-dot ${ok ? "running" : "waiting"}`} />
                      <strong>{srv.name}</strong>
                      <code className="mini-tag">{srv.transport || "stdio"}</code>
                    </div>
                    <div className="mcp-server-meta">
                      <span>状态: {srv.status}</span>
                      <span className="num-font">工具: {srv.tool_count ?? 0}</span>
                    </div>
                    {srv.last_error && (
                      <div className="mcp-server-err" title={srv.last_error}>
                        {srv.last_error}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {tools.length > 0 && (
            <div className="mcp-tools-list">
              {tools.map((t) => (
                <div key={t.name} className="mcp-tool-row">
                  <code>{t.name}</code>
                  <span className="mini-tag">{t.server}</span>
                  <span className="mini-tag">{t.deferred ? "deferred" : "eager"}</span>
                  {t.drifted && <span className="drift-tag">SCHEMA DRIFT · 必审</span>}
                </div>
              ))}
            </div>
          )}
        </div>

        {/* 4. Runtime & Guardrails Read-Only Summary */}
        <div className="cap-card">
          <div className="cap-card-head">
            <div>
              <h2>运行时与安全边界</h2>
              <p>微内核持久化状态、OS 级沙箱驱动与已挂载扩展一览。</p>
            </div>
          </div>

          <div className="runtime-grid">
            <div className="runtime-cell">
              <span>SQLite WAL 状态</span>
              <strong className={health?.sqlite_ok ? "text-green" : "text-amber"}>
                {health?.sqlite_ok ? "正常连通" : "待连接"}
              </strong>
            </div>
            <div className="runtime-cell">
              <span>运行 Profile</span>
              <strong>{health?.profile || "default"}</strong>
            </div>
            <div className="runtime-cell">
              <span>命令沙箱驱动</span>
              <strong>{health?.sandbox_mode || "auto"}</strong>
            </div>
            <div className="runtime-cell">
              <span>压缩阈值 (后台 / 强制)</span>
              <strong className="num-font">
                {(health?.compaction_thresholds?.background_tokens ?? 24000).toLocaleString()} /{" "}
                {(health?.compaction_thresholds?.blocking_tokens ?? 36000).toLocaleString()}
              </strong>
            </div>
          </div>

          {health?.extensions && health.extensions.length > 0 && (
            <div className="ext-chip-list">
              {health.extensions.map((ext) => (
                <span key={ext} className="mini-tag">
                  {ext}
                </span>
              ))}
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
