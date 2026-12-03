"use client";

import React, { useEffect, useState } from "react";
import {
  ModelSettings,
  fetchModelSettings,
  updateModelSettings,
} from "../lib/api";

type Props = {
  apiBase: string;
  open: boolean;
  onClose: () => void;
  onSaved: (updated: ModelSettings) => void;
};

type Preset = {
  idKey: string;
  title: string;
  subtitle: string;
  api: "openai_responses" | "openai_compatible" | "anthropic";
  id: string;
  baseUrl: string;
  apiKeyEnv: string;
  temperature: string;
  reasoningEffort: string;
  reasoningSummary: string;
};

const PRESETS: Preset[] = [
  {
    idKey: "openai",
    title: "OpenAI Official",
    subtitle: "GPT-6.2 · /v1/responses",
    api: "openai_responses",
    id: "gpt-6.2-sol",
    baseUrl: "https://api.openai.com/v1",
    apiKeyEnv: "OPENAI_API_KEY",
    temperature: "",
    reasoningEffort: "medium",
    reasoningSummary: "auto",
  },
  {
    idKey: "compat",
    title: "OpenAI 兼容",
    subtitle: "vLLM / Qwen / DeepSeek / MiniMax",
    api: "openai_compatible",
    id: "qwen3-32b",
    baseUrl: "http://127.0.0.1:9999/v1",
    apiKeyEnv: "LLM_API_KEY",
    temperature: "0.0",
    reasoningEffort: "",
    reasoningSummary: "",
  },
  {
    idKey: "anthropic",
    title: "Anthropic Claude",
    subtitle: "Claude 4.x · /v1/messages",
    api: "anthropic",
    id: "claude-sonnet-4-5",
    baseUrl: "https://api.anthropic.com",
    apiKeyEnv: "ANTHROPIC_API_KEY",
    temperature: "0.0",
    reasoningEffort: "medium",
    reasoningSummary: "",
  },
];

export function ModelSettingsModal({ apiBase, open, onClose, onSaved }: Props) {
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [current, setCurrent] = useState<ModelSettings | null>(null);

  const [apiFormat, setApiFormat] = useState<string>("auto");
  const [modelId, setModelId] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKeyEnv, setApiKeyEnv] = useState("OPENAI_API_KEY");
  const [runtimeApiKey, setRuntimeApiKey] = useState("");
  const [clearOverride, setClearOverride] = useState(false);
  const [temperature, setTemperature] = useState("");
  const [reasoningEffort, setReasoningEffort] = useState("");
  const [reasoningSummary, setReasoningSummary] = useState("auto");
  const [contextWindow, setContextWindow] = useState("128000");
  const [maxOutputTokens, setMaxOutputTokens] = useState("");
  const [timeoutSec, setTimeoutSec] = useState("120");
  const [persistToConfig, setPersistToConfig] = useState(false);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setNotice(null);
    setRuntimeApiKey("");
    setClearOverride(false);
    setLoading(true);
    void fetchModelSettings(apiBase)
      .then((cfg) => {
        setCurrent(cfg);
        setApiFormat(cfg.api);
        setModelId(cfg.id);
        setBaseUrl(cfg.base_url);
        setApiKeyEnv(cfg.api_key_env);
        setTemperature(cfg.temperature === null ? "" : String(cfg.temperature));
        setReasoningEffort(cfg.reasoning_effort || "");
        setReasoningSummary(cfg.reasoning_summary || "");
        setContextWindow(String(cfg.context_window_tokens));
        setMaxOutputTokens(cfg.max_output_tokens === null ? "" : String(cfg.max_output_tokens));
        setTimeoutSec(String(cfg.request_timeout_s));
      })
      .catch((err) => setError(err instanceof Error ? err.message : String(err)))
      .finally(() => setLoading(false));
  }, [apiBase, open]);

  if (!open) return null;

  function applyPreset(p: Preset) {
    setApiFormat(p.api);
    setModelId(p.id);
    setBaseUrl(p.baseUrl);
    setApiKeyEnv(p.apiKeyEnv);
    setTemperature(p.temperature);
    setReasoningEffort(p.reasoningEffort);
    setReasoningSummary(p.reasoningSummary);
    setNotice(`已载入预设「${p.title}」，点击下方应用即可热切换生效。`);
  }

  async function handleSave(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setNotice(null);
    setSaving(true);
    try {
      const tempTrim = temperature.trim();
      const maxOutTrim = maxOutputTokens.trim();
      const effortTrim = reasoningEffort.trim();
      const summaryTrim = reasoningSummary.trim();

      const updated = await updateModelSettings(apiBase, {
        api: apiFormat,
        id: modelId.trim(),
        base_url: baseUrl.trim(),
        api_key_env: apiKeyEnv.trim(),
        api_key: runtimeApiKey.trim() || undefined,
        clear_api_key_override: clearOverride,
        temperature: tempTrim === "" ? null : Number(tempTrim),
        clear_temperature: tempTrim === "",
        max_output_tokens: maxOutTrim === "" ? null : Number(maxOutTrim),
        clear_max_output_tokens: maxOutTrim === "",
        reasoning_effort: effortTrim || null,
        clear_reasoning_effort: effortTrim === "",
        reasoning_summary: summaryTrim || null,
        clear_reasoning_summary: summaryTrim === "",
        context_window_tokens: Number(contextWindow) || 128000,
        request_timeout_s: Number(timeoutSec) || 120,
        persist_to_config: persistToConfig,
      });
      setCurrent(updated);
      setRuntimeApiKey("");
      setClearOverride(false);
      onSaved(updated);
      setNotice(
        `已即时切换至 ${updated.id}（${updated.resolved_api}）` +
          (updated.persisted_to_config ? " · 已写入 config.yaml（不含明文 Key）" : "")
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card modal-wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="modal-title-group">
            <span className="modal-eyebrow">MODEL GATEWAY · MULTI-PROTOCOL</span>
            <div className="modal-title-row">
              <h3>模型与协议配置</h3>
              {current && (
                <span className="status-chip chip-accent">
                  生效协议: {current.resolved_api}
                </span>
              )}
            </div>
          </div>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="Close">
            ✕
          </button>
        </div>

        <div className="modal-body">
          <div className="preset-grid">
            {PRESETS.map((p) => {
              const active = apiFormat === p.api;
              return (
                <button
                  key={p.idKey}
                  type="button"
                  className={`preset-card ${active ? "active" : ""}`}
                  onClick={() => applyPreset(p)}
                >
                  <strong>{p.title}</strong>
                  <span>{p.subtitle}</span>
                </button>
              );
            })}
          </div>

          {loading ? (
            <div className="empty-placeholder">正在加载模型配置...</div>
          ) : (
            <form className="settings-form" onSubmit={(e) => void handleSave(e)}>
              <div className="form-grid">
                <label className="form-field">
                  <span>API 协议格式</span>
                  <select value={apiFormat} onChange={(e) => setApiFormat(e.target.value)}>
                    <option value="auto">auto（自动推断）</option>
                    <option value="openai_responses">openai_responses (/v1/responses · GPT-6.2+)</option>
                    <option value="openai_compatible">openai_compatible (/v1/chat/completions)</option>
                    <option value="anthropic">anthropic (/v1/messages · Claude)</option>
                  </select>
                </label>

                <label className="form-field">
                  <span>模型 ID</span>
                  <input
                    type="text"
                    required
                    value={modelId}
                    onChange={(e) => setModelId(e.target.value)}
                    placeholder="gpt-6.2-sol / gpt-6.2-astra / qwen3-32b"
                  />
                </label>

                <label className="form-field full-span">
                  <span>API Base URL</span>
                  <input
                    type="text"
                    required
                    value={baseUrl}
                    onChange={(e) => setBaseUrl(e.target.value)}
                    placeholder="https://api.openai.com/v1"
                  />
                </label>

                <label className="form-field">
                  <span className="field-label-row">
                    <span>API Key 环境变量名</span>
                    <em className={current?.api_key_configured ? "text-green" : "text-amber"}>
                      {current?.api_key_configured ? `● ${current.api_key_source}` : "○ 未配置"}
                    </em>
                  </span>
                  <input
                    type="text"
                    value={apiKeyEnv}
                    onChange={(e) => setApiKeyEnv(e.target.value)}
                    placeholder="OPENAI_API_KEY"
                  />
                </label>

                <label className="form-field">
                  <span>内存临时 API Key（不写磁盘）</span>
                  <input
                    type="password"
                    value={runtimeApiKey}
                    onChange={(e) => {
                      setRuntimeApiKey(e.target.value);
                      if (e.target.value) setClearOverride(false);
                    }}
                    placeholder="留空则读取环境变量"
                    autoComplete="off"
                  />
                </label>

                <label className="form-field">
                  <span>Temperature（推理模型留空）</span>
                  <input
                    type="text"
                    value={temperature}
                    onChange={(e) => setTemperature(e.target.value)}
                    placeholder="留空即 null，或 0.0 ~ 2.0"
                  />
                </label>

                <label className="form-field">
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

                <label className="form-field">
                  <span>Reasoning Summary</span>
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

                <label className="form-field">
                  <span>Context Window Tokens</span>
                  <input
                    type="number"
                    min={1024}
                    value={contextWindow}
                    onChange={(e) => setContextWindow(e.target.value)}
                  />
                </label>

                <label className="form-field">
                  <span>Max Output Tokens（可选）</span>
                  <input
                    type="number"
                    min={64}
                    value={maxOutputTokens}
                    onChange={(e) => setMaxOutputTokens(e.target.value)}
                    placeholder="留空使用模型默认"
                  />
                </label>

                <label className="form-field">
                  <span>Request Timeout (s)</span>
                  <input
                    type="number"
                    min={5}
                    value={timeoutSec}
                    onChange={(e) => setTimeoutSec(e.target.value)}
                  />
                </label>
              </div>

              <div className="form-checks">
                {current?.api_key_source === "runtime_override" && (
                  <label className="check-row">
                    <input
                      type="checkbox"
                      checked={clearOverride}
                      onChange={(e) => setClearOverride(e.target.checked)}
                    />
                    <span>清除内存临时 API Key（回落读取环境变量）</span>
                  </label>
                )}
                {current?.config_path && (
                  <label className="check-row">
                    <input
                      type="checkbox"
                      checked={persistToConfig}
                      onChange={(e) => setPersistToConfig(e.target.checked)}
                    />
                    <span>
                      同步将非密钥配置写入 <code>config.yaml</code>
                    </span>
                  </label>
                )}
              </div>

              {error && <div className="inline-alert alert-error">{error}</div>}
              {notice && <div className="inline-alert alert-ok">{notice}</div>}

              <div className="modal-footer">
                <button type="button" className="btn-ghost" onClick={onClose}>
                  取消
                </button>
                <button type="submit" className="btn-primary-sm" disabled={saving}>
                  {saving ? "应用中..." : "应用配置（即时热生效）"}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
