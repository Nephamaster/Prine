from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _resolve_path(raw: str | Path, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    else:
        path = path.resolve()
    return path


ModelApiFormat = Literal["auto", "openai_responses", "openai_compatible", "anthropic"]

_API_FORMAT_ALIASES: dict[str, ModelApiFormat] = {
    "auto": "auto",
    "openai": "openai_responses",
    "responses": "openai_responses",
    "openai_responses": "openai_responses",
    "openai-responses": "openai_responses",
    "chat": "openai_compatible",
    "chat_completions": "openai_compatible",
    "openai_chat": "openai_compatible",
    "openai_compatible": "openai_compatible",
    "openai-compatible": "openai_compatible",
    "anthropic": "anthropic",
    "anthropic_messages": "anthropic",
    "anthropic-messages": "anthropic",
    "claude": "anthropic",
}


def normalize_model_api(raw_api: str | None) -> ModelApiFormat:
    key = (raw_api or "auto").strip().lower()
    if key not in _API_FORMAT_ALIASES:
        raise ValueError(
            f"Unsupported model.api='{raw_api}'. "
            "Use one of: auto | openai_responses | openai_compatible | anthropic"
        )
    return _API_FORMAT_ALIASES[key]


@dataclass(frozen=True)
class ModelConfig:
    id: str = "MiniMax-M2.7"
    api: ModelApiFormat = "auto"
    base_url: str = "https://api.minimaxi.com/v1"
    api_key_env: str = "LLM_API_KEY"
    context_window_tokens: int = 128_000
    max_output_tokens: int | None = None
    temperature: float | None = 0.0
    reasoning_effort: str | None = None
    reasoning_summary: str | None = "auto"
    anthropic_version: str = "2023-06-01"
    request_timeout_s: float = 120.0

    def resolve_api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")


@dataclass(frozen=True)
class WorkspaceConfig:
    root: Path = field(default_factory=lambda: Path(".").resolve())
    workspaces_root: Path = field(default_factory=lambda: Path("./.prine/workspaces").resolve())
    isolation_mode: Literal["thread", "shared"] = "thread"
    default_mounts: tuple[dict[str, Any], ...] = ()
    max_secret_scan_depth: int = 4
    max_secret_scan_entries: int = 2000
    # Legacy compatibility fields (used when isolation_mode == "shared" or loading older configs)
    allowed_roots: tuple[Path, ...] = ()
    default_working_directory: Path = field(default_factory=lambda: Path("./workspace").resolve())
    uploads_root: Path = field(default_factory=lambda: Path("./workspace/uploads").resolve())
    runtime_root: Path = field(default_factory=lambda: Path("./workspace/runtime").resolve())
    deliverables_root: Path = field(default_factory=lambda: Path("./workspace/deliverables").resolve())
    thread_scoped_directories: bool = True


@dataclass(frozen=True)
class WatchdogConfig:
    ttft_timeout_s: float = 120.0
    stream_idle_timeout_s: float = 45.0
    max_identical_error_repeats: int = 3


@dataclass(frozen=True)
class CompactionConfig:
    enabled: bool = True
    background_tokens: int = 24_000
    blocking_tokens: int = 36_000
    keep_recent_entries: int = 12


@dataclass(frozen=True)
class SubagentsConfig:
    max_concurrent: int = 3
    max_steps: int = 8
    timeout_s: float = 180.0


@dataclass(frozen=True)
class RuntimeConfig:
    data_dir: Path = field(default_factory=lambda: Path("./.prine").resolve())
    max_turn_tool_steps: int = 12
    max_request_bytes: int = 2 * 1024 * 1024
    tool_output_inline_chars: int = 8000
    max_nested_tool_depth: int = 3
    max_nested_tool_concurrency: int = 4
    watchdog: WatchdogConfig = field(default_factory=WatchdogConfig)
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    subagents: SubagentsConfig = field(default_factory=SubagentsConfig)

    @property
    def runtime_db_path(self) -> Path:
        return self.data_dir / "runtime.sqlite"

    @property
    def memory_db_path(self) -> Path:
        return self.data_dir / "memory.sqlite"

    @property
    def blobs_dir(self) -> Path:
        return self.data_dir / "blobs"

    @property
    def telemetry_path(self) -> Path:
        return self.data_dir / "telemetry.ndjson"

    @property
    def skill_snapshots_dir(self) -> Path:
        return self.data_dir / "skill-snapshots"

    @property
    def mcp_pins_path(self) -> Path:
        return self.data_dir / "mcp-pins.json"


@dataclass(frozen=True)
class SandboxConfig:
    driver: Literal["auto", "bwrap", "host"] = "auto"
    network: Literal["none", "allow"] = "none"
    allow_unsandboxed_fallback: bool = False


DEFAULT_READONLY_BASH_ALLOWLIST: tuple[str, ...] = (
    "ls",
    "pwd",
    "cat",
    "head",
    "tail",
    "wc",
    "find",
    "grep",
    "rg",
    "git status",
    "git diff",
    "git log",
)

DEFAULT_BLOCKED_PATH_PARTS: tuple[str, ...] = (
    ".git",
    ".hg",
    ".svn",
    ".prine",
    "__pycache__",
    "node_modules",
    ".next",
    ".venv",
    "venv",
)

DEFAULT_BLOCKED_FILE_NAMES: tuple[str, ...] = (
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    "id_rsa",
    "id_ed25519",
)

DEFAULT_BLOCKED_FILE_SUFFIXES: tuple[str, ...] = (".pem", ".key", ".p12", ".pfx")


@dataclass(frozen=True)
class GovernanceConfig:
    approval_mode: Literal["policy", "always", "auto_workspace"] = "policy"
    bash_enabled: bool = True
    bash_timeout_s: float = 60.0
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    bash_readonly_allowlist: tuple[str, ...] = DEFAULT_READONLY_BASH_ALLOWLIST
    tool_read_max_tokens: int = 100_000
    tool_write_max_tokens: int = 200_000
    tool_search_file_max_bytes: int = 1_000_000
    tool_search_max_files: int = 800
    tool_list_max_items: int = 300
    blocked_path_parts: tuple[str, ...] = DEFAULT_BLOCKED_PATH_PARTS
    blocked_file_names: tuple[str, ...] = DEFAULT_BLOCKED_FILE_NAMES
    blocked_file_suffixes: tuple[str, ...] = DEFAULT_BLOCKED_FILE_SUFFIXES


@dataclass(frozen=True)
class AgentConfig:
    soul_path: Path = field(default_factory=lambda: Path("./soul.md").resolve())
    default_response_style: Literal["natural", "concise", "detailed"] = "natural"


@dataclass(frozen=True)
class MemoryConfig:
    enabled: bool = True
    model: str = ""
    api: str = ""
    base_url: str = ""
    api_key_env: str = ""
    embedding_model: str = ""
    embedding_base_url: str = ""
    embedding_api_key_env: str = ""
    volatile_profile_max_tokens: int = 300
    daily_half_life_days: float = 30.0
    daily_lookback_days: int = 180
    reflection_min_confidence: float = 0.65
    reflection_max_active: int = 32


@dataclass(frozen=True)
class SkillsConfig:
    public_root: Path = field(default_factory=lambda: Path("./skills").resolve())
    user_roots: tuple[Path, ...] = field(default_factory=lambda: (Path("./.prine/skills").resolve(),))


@dataclass(frozen=True)
class McpConfig:
    enabled: bool = True
    config_path: Path = field(default_factory=lambda: Path("./.prine/mcp.json").resolve())
    tool_prefix: bool = True
    default_deferred: bool = True
    pin_schemas: bool = True
    server_timeout_s: float = 20.0


@dataclass(frozen=True)
class ServiceConfig:
    cors_origins: tuple[str, ...] = ("http://127.0.0.1:1357", "http://localhost:1357")
    cors_origin_regexes: tuple[str, ...] = (r"^http://10\.108\.18\.\d+:1357$",)


@dataclass(frozen=True)
class PrineSettings:
    config_version: int = 3
    profile: str = "default"
    config_path: Path | None = None
    model: ModelConfig = field(default_factory=ModelConfig)
    workspace: WorkspaceConfig = field(default_factory=WorkspaceConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    governance: GovernanceConfig = field(default_factory=GovernanceConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    service: ServiceConfig = field(default_factory=ServiceConfig)

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        *,
        base_dir: Path,
        profile: str = "default",
        config_path: Path | None = None,
    ) -> "PrineSettings":
        version = int(raw.get("config_version", 3))
        if version != 3:
            raise ValueError(f"Unsupported config_version={version}; Prine v2 requires config_version: 3")

        profiles = raw.get("profiles") or {}
        if profile and profile != "default":
            if profile not in profiles:
                raise ValueError(f"Unknown profile '{profile}'. Available: {sorted(profiles.keys())}")
        profile_override = profiles.get(profile) or {}
        if not isinstance(profile_override, dict):
            raise ValueError(f"Profile '{profile}' must be a mapping")

        merged = _deep_merge(raw, profile_override)

        model_raw = merged.get("model") or {}
        raw_temp = model_raw.get("temperature", 0.0)
        raw_max_out = model_raw.get("max_output_tokens")
        raw_effort = model_raw.get("reasoning_effort")
        raw_summary = model_raw.get("reasoning_summary", "auto")
        model = ModelConfig(
            id=str(model_raw.get("id", "MiniMax-M2.7")),
            api=normalize_model_api(model_raw.get("api", "auto")),
            base_url=str(model_raw.get("base_url", "https://api.minimaxi.com/v1")),
            api_key_env=str(model_raw.get("api_key_env", "LLM_API_KEY")),
            context_window_tokens=int(model_raw.get("context_window_tokens", 128_000)),
            max_output_tokens=int(raw_max_out) if raw_max_out is not None else None,
            temperature=float(raw_temp) if raw_temp is not None else None,
            reasoning_effort=str(raw_effort).strip() if raw_effort else None,
            reasoning_summary=str(raw_summary).strip() if raw_summary else None,
            anthropic_version=str(model_raw.get("anthropic_version", "2023-06-01")),
            request_timeout_s=float(model_raw.get("request_timeout_s", 120.0)),
        )

        ws_raw = merged.get("workspace") or {}
        rt_raw = merged.get("runtime") or {}
        ws_root = _resolve_path(ws_raw.get("root", "."), base_dir)
        data_dir_resolved = _resolve_path(rt_raw.get("data_dir", "./.prine"), ws_root)

        allowed_raw = ws_raw.get("allowed_roots")
        if allowed_raw is None:
            allowed_roots = (_resolve_path("./workspace", ws_root),)
        else:
            allowed_roots = tuple(_resolve_path(p, ws_root) for p in allowed_raw)

        workspaces_root = _resolve_path(
            ws_raw.get("workspaces_root", str(data_dir_resolved / "workspaces")), ws_root
        )
        raw_iso = ws_raw.get("isolation_mode")
        if raw_iso is not None:
            iso_str = str(raw_iso).strip().lower()
            if iso_str not in ("thread", "shared"):
                raise ValueError(f"Invalid workspace.isolation_mode: {raw_iso}")
            isolation_mode: Literal["thread", "shared"] = iso_str  # type: ignore[assignment]
        elif "workspaces_root" in ws_raw:
            isolation_mode = "thread"
        elif ws_raw.get("thread_scoped_directories") is False:
            isolation_mode = "shared"
        elif "default_working_directory" in ws_raw:
            # Backward-compatible default for legacy configs pointing at a single shared directory
            isolation_mode = "shared"
        else:
            isolation_mode = "thread"

        default_mounts_raw = ws_raw.get("default_mounts") or []
        default_mounts = tuple(dict(m) for m in default_mounts_raw if isinstance(m, dict))

        workspace = WorkspaceConfig(
            root=ws_root,
            workspaces_root=workspaces_root,
            isolation_mode=isolation_mode,
            default_mounts=default_mounts,
            max_secret_scan_depth=int(ws_raw.get("max_secret_scan_depth", 4)),
            max_secret_scan_entries=int(ws_raw.get("max_secret_scan_entries", 2000)),
            allowed_roots=allowed_roots,
            default_working_directory=_resolve_path(ws_raw.get("default_working_directory", "./workspace"), ws_root),
            uploads_root=_resolve_path(ws_raw.get("uploads_root", "./workspace/uploads"), ws_root),
            runtime_root=_resolve_path(ws_raw.get("runtime_root", "./workspace/runtime"), ws_root),
            deliverables_root=_resolve_path(ws_raw.get("deliverables_root", "./workspace/deliverables"), ws_root),
            thread_scoped_directories=bool(ws_raw.get("thread_scoped_directories", True)),
        )

        wd_raw = rt_raw.get("watchdog") or {}
        cmp_raw = rt_raw.get("compaction") or {}
        sub_raw = rt_raw.get("subagents") or {}

        watchdog = WatchdogConfig(
            ttft_timeout_s=float(wd_raw.get("ttft_timeout_s", 120.0)),
            stream_idle_timeout_s=float(wd_raw.get("stream_idle_timeout_s", 45.0)),
            max_identical_error_repeats=int(wd_raw.get("max_identical_error_repeats", 3)),
        )
        compaction = CompactionConfig(
            enabled=bool(cmp_raw.get("enabled", True)),
            background_tokens=int(cmp_raw.get("background_tokens", 24_000)),
            blocking_tokens=int(cmp_raw.get("blocking_tokens", 36_000)),
            keep_recent_entries=int(cmp_raw.get("keep_recent_entries", 12)),
        )
        subagents = SubagentsConfig(
            max_concurrent=int(sub_raw.get("max_concurrent", 3)),
            max_steps=int(sub_raw.get("max_steps", 8)),
            timeout_s=float(sub_raw.get("timeout_s", 180.0)),
        )
        runtime = RuntimeConfig(
            data_dir=_resolve_path(rt_raw.get("data_dir", "./.prine"), ws_root),
            max_turn_tool_steps=int(rt_raw.get("max_turn_tool_steps", 12)),
            max_request_bytes=int(rt_raw.get("max_request_bytes", 2 * 1024 * 1024)),
            tool_output_inline_chars=int(rt_raw.get("tool_output_inline_chars", 8000)),
            max_nested_tool_depth=int(rt_raw.get("max_nested_tool_depth", 3)),
            max_nested_tool_concurrency=int(rt_raw.get("max_nested_tool_concurrency", 4)),
            watchdog=watchdog,
            compaction=compaction,
            subagents=subagents,
        )

        gov_raw = merged.get("governance") or {}
        sb_raw = gov_raw.get("sandbox") or {}
        driver = str(sb_raw.get("driver", "auto"))
        if driver not in ("auto", "bwrap", "host"):
            raise ValueError(f"Invalid governance.sandbox.driver: {driver}")
        network = str(sb_raw.get("network", "none"))
        if network not in ("none", "allow"):
            raise ValueError(f"Invalid governance.sandbox.network: {network}")
        approval_mode = str(gov_raw.get("approval_mode", "policy"))
        if approval_mode not in ("policy", "always", "auto_workspace"):
            raise ValueError(f"Invalid governance.approval_mode: {approval_mode}")

        governance = GovernanceConfig(
            approval_mode=approval_mode,  # type: ignore[arg-type]
            bash_enabled=bool(gov_raw.get("bash_enabled", True)),
            bash_timeout_s=float(gov_raw.get("bash_timeout_s", 60.0)),
            sandbox=SandboxConfig(
                driver=driver,  # type: ignore[arg-type]
                network=network,  # type: ignore[arg-type]
                allow_unsandboxed_fallback=bool(sb_raw.get("allow_unsandboxed_fallback", False)),
            ),
            bash_readonly_allowlist=tuple(
                str(x) for x in gov_raw.get("bash_readonly_allowlist", DEFAULT_READONLY_BASH_ALLOWLIST)
            ),
            tool_read_max_tokens=int(gov_raw.get("tool_read_max_tokens", 100_000)),
            tool_write_max_tokens=int(gov_raw.get("tool_write_max_tokens", 200_000)),
            tool_search_file_max_bytes=int(gov_raw.get("tool_search_file_max_bytes", 1_000_000)),
            tool_search_max_files=int(gov_raw.get("tool_search_max_files", 800)),
            tool_list_max_items=int(gov_raw.get("tool_list_max_items", 300)),
            blocked_path_parts=tuple(
                str(x) for x in gov_raw.get("blocked_path_parts", DEFAULT_BLOCKED_PATH_PARTS)
            ),
            blocked_file_names=tuple(
                str(x) for x in gov_raw.get("blocked_file_names", DEFAULT_BLOCKED_FILE_NAMES)
            ),
            blocked_file_suffixes=tuple(
                str(x) for x in gov_raw.get("blocked_file_suffixes", DEFAULT_BLOCKED_FILE_SUFFIXES)
            ),
        )

        ag_raw = merged.get("agent") or {}
        style = str(ag_raw.get("default_response_style", "natural"))
        if style not in ("natural", "concise", "detailed"):
            raise ValueError(f"Invalid agent.default_response_style: {style}")
        agent = AgentConfig(
            soul_path=_resolve_path(ag_raw.get("soul_path", "./soul.md"), ws_root),
            default_response_style=style,  # type: ignore[arg-type]
        )

        mem_raw = merged.get("memory") or {}
        memory = MemoryConfig(
            enabled=bool(mem_raw.get("enabled", True)),
            model=str(mem_raw.get("model", "") or ""),
            api=str(mem_raw.get("api", "") or ""),
            base_url=str(mem_raw.get("base_url", "") or ""),
            api_key_env=str(mem_raw.get("api_key_env", "") or ""),
            embedding_model=str(mem_raw.get("embedding_model", "") or ""),
            embedding_base_url=str(mem_raw.get("embedding_base_url", "") or ""),
            embedding_api_key_env=str(mem_raw.get("embedding_api_key_env", "") or ""),
            volatile_profile_max_tokens=int(mem_raw.get("volatile_profile_max_tokens", 300)),
            daily_half_life_days=float(mem_raw.get("daily_half_life_days", 30.0)),
            daily_lookback_days=int(mem_raw.get("daily_lookback_days", 180)),
            reflection_min_confidence=float(mem_raw.get("reflection_min_confidence", 0.65)),
            reflection_max_active=int(mem_raw.get("reflection_max_active", 32)),
        )

        sk_raw = merged.get("skills") or {}
        user_roots_raw = sk_raw.get("user_roots", ["./.prine/skills"])
        skills = SkillsConfig(
            public_root=_resolve_path(sk_raw.get("public_root", "./skills"), ws_root),
            user_roots=tuple(_resolve_path(p, ws_root) for p in user_roots_raw),
        )

        mcp_raw = merged.get("mcp") or {}
        mcp = McpConfig(
            enabled=bool(mcp_raw.get("enabled", True)),
            config_path=_resolve_path(mcp_raw.get("config_path", "./.prine/mcp.json"), ws_root),
            tool_prefix=bool(mcp_raw.get("tool_prefix", True)),
            default_deferred=bool(mcp_raw.get("default_deferred", True)),
            pin_schemas=bool(mcp_raw.get("pin_schemas", True)),
            server_timeout_s=float(mcp_raw.get("server_timeout_s", 20.0)),
        )

        svc_raw = merged.get("service") or {}
        service = ServiceConfig(
            cors_origins=tuple(str(x) for x in svc_raw.get("cors_origins", ServiceConfig.cors_origins)),
            cors_origin_regexes=tuple(
                str(x) for x in svc_raw.get("cors_origin_regexes", ServiceConfig.cors_origin_regexes)
            ),
        )

        settings = cls(
            config_version=version,
            profile=profile,
            config_path=config_path,
            model=model,
            workspace=workspace,
            runtime=runtime,
            governance=governance,
            agent=agent,
            memory=memory,
            skills=skills,
            mcp=mcp,
            service=service,
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.runtime.max_turn_tool_steps < 1:
            raise ValueError("runtime.max_turn_tool_steps must be >= 1")
        if self.runtime.max_request_bytes < 4096:
            raise ValueError("runtime.max_request_bytes must be >= 4096")
        if self.runtime.watchdog.ttft_timeout_s <= 0 or self.runtime.watchdog.stream_idle_timeout_s <= 0:
            raise ValueError("watchdog timeouts must be > 0")
        if self.runtime.watchdog.max_identical_error_repeats < 1:
            raise ValueError("watchdog.max_identical_error_repeats must be >= 1")
        if self.runtime.compaction.enabled:
            if self.runtime.compaction.background_tokens <= 0:
                raise ValueError("compaction.background_tokens must be > 0")
            if self.runtime.compaction.blocking_tokens < self.runtime.compaction.background_tokens:
                raise ValueError("compaction.blocking_tokens must be >= background_tokens")

    @classmethod
    def load(
        cls,
        path: str | Path | None = None,
        *,
        profile: str = "default",
    ) -> "PrineSettings":
        if path is None:
            env_path = os.environ.get("PRINE_CONFIG")
            if env_path:
                cfg_path = Path(env_path).expanduser().resolve()
            else:
                cwd = Path.cwd().resolve()
                candidate = cwd / "config.yaml"
                if not candidate.exists():
                    candidate = cwd / "config.example.yaml"
                cfg_path = candidate
        else:
            cfg_path = Path(path).expanduser().resolve()

        if not cfg_path.exists():
            raise FileNotFoundError(f"Config file not found: {cfg_path}")

        with cfg_path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Config root must be a YAML mapping: {cfg_path}")

        return cls.from_dict(raw, base_dir=cfg_path.parent, profile=profile, config_path=cfg_path)
