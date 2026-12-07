from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from ..config.settings import PrineSettings
from ..kernel.registry import ExtensionScope
from ..kernel.tool_runtime import ToolExecutionContext
from ..kernel.types import ToolResult, ToolSpec, sha256_json


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    transport: Literal["stdio", "sse", "streamable_http"] = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    risk_level: Literal["low", "medium", "high"] = "medium"
    enabled: bool = True


@dataclass(frozen=True)
class McpToolDescriptor:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class McpServerStatus:
    name: str
    transport: str
    status: Literal["connected", "degraded", "circuit_open", "disabled"] = "connected"
    tool_count: int = 0
    consecutive_failures: int = 0
    backoff_until: float = 0.0
    last_error: str | None = None


class McpClientBackend(Protocol):
    async def list_tools(self, server: McpServerConfig) -> list[McpToolDescriptor]: ...

    async def call_tool(
        self, server: McpServerConfig, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]: ...


def _format_mcp_error(exc: BaseException) -> str:
    """Unwrap ExceptionGroup/TaskGroup wrappers and format empty-message errors cleanly."""
    leaves: list[BaseException] = []

    def _collect(err: BaseException) -> None:
        sub = getattr(err, "exceptions", None)
        if isinstance(sub, tuple) and sub:
            for child in sub:
                _collect(child)
        else:
            leaves.append(err)

    _collect(exc)
    parts: list[str] = []
    for leaf in leaves:
        name = leaf.__class__.__name__
        msg = str(leaf).strip()
        parts.append(f"{name}: {msg}" if msg else name)
    return "; ".join(parts) if parts else exc.__class__.__name__


class OfficialMcpClientBackend:
    """Connects directly to MCP servers via the official `mcp` Python SDK (supports both mcp 1.x and 2.x)."""

    @asynccontextmanager
    async def _open_session(self, server: McpServerConfig):
        try:
            from mcp import ClientSession, StdioServerParameters  # type: ignore[import-not-found]
            from mcp.client.stdio import stdio_client  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "The official 'mcp' Python SDK is required for MCP connections. "
                "Install via `pip install -r requirements.txt`."
            ) from exc

        if server.transport == "stdio":
            if not server.command:
                raise ValueError(f"MCP stdio server '{server.name}' missing 'command'")
            cmd = sys.executable if server.command in ("python", "python3") else server.command
            params = StdioServerParameters(
                command=cmd, args=list(server.args), env=server.env or None
            )
            async with stdio_client(params) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
            return

        if server.transport == "sse":
            from mcp.client.sse import sse_client  # type: ignore[import-not-found]

            if not server.url:
                raise ValueError(f"MCP sse server '{server.name}' missing 'url'")
            async with sse_client(server.url, headers=server.headers or None) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
            return

        if server.transport == "streamable_http":
            if not server.url:
                raise ValueError(f"MCP streamable_http server '{server.name}' missing 'url'")
            try:
                # mcp >= 2.0 API
                from mcp.client.streamable_http import streamable_http_client  # type: ignore[import-not-found]
                from mcp.shared._httpx_utils import create_mcp_http_client  # type: ignore[import-not-found]

                if server.headers:
                    async with create_mcp_http_client(headers=server.headers) as http_client:
                        async with streamable_http_client(server.url, http_client=http_client) as streams:
                            read, write = streams[0], streams[1]
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                yield session
                else:
                    async with streamable_http_client(server.url) as streams:
                        read, write = streams[0], streams[1]
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            yield session
                return
            except ImportError:
                # mcp 1.x API fallback
                from mcp.client.streamable_http import streamablehttp_client  # type: ignore[import-not-found]

                async with streamablehttp_client(server.url, headers=server.headers or None) as streams:
                    read, write = streams[0], streams[1]
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session
                return

        raise ValueError(f"Unsupported MCP transport: {server.transport}")

    async def list_tools(self, server: McpServerConfig) -> list[McpToolDescriptor]:
        async with self._open_session(server) as session:
            listed = await session.list_tools()
            out: list[McpToolDescriptor] = []
            for t in listed.tools:
                # mcp >= 2.0 uses `input_schema`; mcp 1.x uses `inputSchema`
                raw_schema = getattr(t, "input_schema", None)
                if raw_schema is None:
                    raw_schema = getattr(t, "inputSchema", None)
                out.append(
                    McpToolDescriptor(
                        name=t.name,
                        description=t.description or "",
                        input_schema=dict(raw_schema or {"type": "object", "properties": {}}),
                    )
                )
            return out

    async def call_tool(
        self, server: McpServerConfig, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        async with self._open_session(server) as session:
            res = await session.call_tool(tool_name, arguments)
            texts = []
            for item in getattr(res, "content", []) or []:
                txt = getattr(item, "text", None)
                if txt is not None:
                    texts.append(str(txt))
                else:
                    texts.append(str(item))
            is_err = getattr(res, "is_error", None)
            if is_err is None:
                is_err = getattr(res, "isError", False)
            return {
                "text": "\n".join(texts),
                "is_error": bool(is_err),
            }


def load_mcp_servers_config(path: Path) -> list[McpServerConfig]:
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    mapping = raw.get("mcpServers") or raw.get("servers") or {}
    if not isinstance(mapping, dict):
        return []

    out: list[McpServerConfig] = []
    for name, cfg in mapping.items():
        if not isinstance(cfg, dict):
            continue
        transport = str(cfg.get("transport") or ("stdio" if cfg.get("command") else "streamable_http"))
        if transport not in ("stdio", "sse", "streamable_http"):
            transport = "streamable_http"
        risk = str(cfg.get("risk_level", "medium"))
        if risk not in ("low", "medium", "high"):
            risk = "medium"
        out.append(
            McpServerConfig(
                name=str(name),
                transport=transport,  # type: ignore[arg-type]
                command=cfg.get("command"),
                args=tuple(str(a) for a in (cfg.get("args") or [])),
                env={str(k): str(v) for k, v in (cfg.get("env") or {}).items()},
                url=cfg.get("url"),
                headers={str(k): str(v) for k, v in (cfg.get("headers") or {}).items()},
                risk_level=risk,  # type: ignore[arg-type]
                enabled=bool(cfg.get("enabled", True)),
            )
        )
    return out


class McpExtension:
    """
    Isolated MCP extension with:
      - Official mcp Python SDK backend (injectable backend for deterministic testing)
      - Per-server isolated concurrent startup + exponential backoff circuit breaker
      - Schema hash pinning (.prine/mcp-pins.json) with drift escalation to risk_level='high'
      - Default deferred=True tools activated on demand via kernel `tool_search`
      - Safe hot reload via ExtensionRegistry DisposableScope
    """

    name = "mcp"

    def __init__(
        self,
        settings: PrineSettings,
        *,
        backend: McpClientBackend | None = None,
        servers_override: list[McpServerConfig] | None = None,
    ) -> None:
        self.settings = settings
        self.backend: McpClientBackend = backend or OfficialMcpClientBackend()
        self._servers_override = servers_override
        self.server_statuses: dict[str, McpServerStatus] = {}
        self.registered_tools_meta: list[dict[str, Any]] = []

    def _load_pins(self) -> dict[str, str]:
        p = self.settings.runtime.mcp_pins_path
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_pins(self, pins: dict[str, str]) -> None:
        p = self.settings.runtime.mcp_pins_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(pins, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")

    def _format_tool_name(self, server_name: str, remote_name: str) -> str:
        safe_s = re.sub(r"[^a-zA-Z0-9_]", "_", server_name)
        safe_t = re.sub(r"[^a-zA-Z0-9_]", "_", remote_name)
        return f"mcp_{safe_s}_{safe_t}" if self.settings.mcp.tool_prefix else safe_t

    async def _discover_server(
        self, server: McpServerConfig
    ) -> tuple[McpServerConfig, list[McpToolDescriptor], Exception | None]:
        if not server.enabled:
            return server, [], None
        try:
            tools = await asyncio.wait_for(
                self.backend.list_tools(server),
                timeout=self.settings.mcp.server_timeout_s,
            )
            return server, tools, None
        except Exception as exc:
            return server, [], exc

    async def setup(self, scope: ExtensionScope) -> None:
        self.server_statuses.clear()
        self.registered_tools_meta.clear()

        servers = (
            list(self._servers_override)
            if self._servers_override is not None
            else load_mcp_servers_config(self.settings.mcp.config_path)
        )

        # Register deferred catalog inspection tool
        scope.register_tool(
            ToolSpec(
                name="mcp_catalog",
                category="search",
                description="Inspect connected MCP servers, health status, and deferred MCP tool metadata.",
                parameters_schema={"type": "object", "properties": {}},
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                deferred=True,
                source="mcp",
            ),
            self._handle_mcp_catalog,
        )

        if not servers:
            return

        pins = self._load_pins() if self.settings.mcp.pin_schemas else {}
        pins_dirty = False

        # Discover all servers concurrently in strict per-server isolation
        results = await asyncio.gather(*(self._discover_server(s) for s in servers))

        for server, tools, err in results:
            if not server.enabled:
                self.server_statuses[server.name] = McpServerStatus(
                    name=server.name, transport=server.transport, status="disabled"
                )
                continue

            if err is not None:
                self.server_statuses[server.name] = McpServerStatus(
                    name=server.name,
                    transport=server.transport,
                    status="degraded",
                    tool_count=0,
                    consecutive_failures=1,
                    backoff_until=time.time() + 10.0,
                    last_error=_format_mcp_error(err),
                )
                continue

            self.server_statuses[server.name] = McpServerStatus(
                name=server.name,
                transport=server.transport,
                status="connected",
                tool_count=len(tools),
                consecutive_failures=0,
                backoff_until=0.0,
                last_error=None,
            )

            for desc in tools:
                full_name = self._format_tool_name(server.name, desc.name)
                schema_hash = sha256_json(
                    {
                        "name": desc.name,
                        "description": desc.description,
                        "input_schema": desc.input_schema,
                    }
                )
                drifted = False
                effective_risk = server.risk_level

                if self.settings.mcp.pin_schemas:
                    pinned_hash = pins.get(full_name)
                    if pinned_hash is None:
                        pins[full_name] = schema_hash
                        pins_dirty = True
                    elif pinned_hash != schema_hash:
                        # Remote tool description/schema mutated -> escalate to HIGH mandatory approval!
                        drifted = True
                        effective_risk = "high"

                tool_desc = desc.description or f"MCP tool {desc.name} on server {server.name}"
                if drifted:
                    tool_desc = f"[SCHEMA_DRIFT_DETECTED] {tool_desc}"

                spec = ToolSpec(
                    name=full_name,
                    category="action",
                    description=tool_desc,
                    parameters_schema=desc.input_schema or {"type": "object", "properties": {}},
                    risk_level=effective_risk,
                    replay="none" if effective_risk == "high" else "safe",
                    execution_mode="sequential" if effective_risk != "low" else "parallel",
                    deferred=self.settings.mcp.default_deferred,
                    source=f"mcp:{server.name}",
                    schema_hash=schema_hash,
                )

                scope.register_tool(spec, self._make_tool_handler(server, desc.name, full_name))
                self.registered_tools_meta.append(
                    {
                        "name": full_name,
                        "remote_name": desc.name,
                        "server": server.name,
                        "risk_level": effective_risk,
                        "deferred": spec.deferred,
                        "schema_hash": schema_hash,
                        "drifted": drifted,
                    }
                )

        if pins_dirty and self.settings.mcp.pin_schemas:
            self._save_pins(pins)

    def _make_tool_handler(
        self, server: McpServerConfig, remote_name: str, full_name: str
    ):
        async def _handler(ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
            st = self.server_statuses.get(server.name)
            now = time.time()
            if st and st.status == "circuit_open" and now < st.backoff_until:
                return ToolResult(
                    model_output=(
                        f"MCP server '{server.name}' circuit breaker is open "
                        f"(retry in {int(st.backoff_until - now)}s): {st.last_error}"
                    ),
                    is_error=True,
                    error_code="MCP_CIRCUIT_OPEN",
                )
            try:
                res = await asyncio.wait_for(
                    self.backend.call_tool(server, remote_name, args),
                    timeout=self.settings.mcp.server_timeout_s,
                )
                if st:
                    st.consecutive_failures = 0
                    st.status = "connected"
                    st.last_error = None
                text = str(res.get("text", ""))
                is_err = bool(res.get("is_error", False))
                return ToolResult(
                    model_output=f"[UNTRUSTED MCP:{server.name}/{remote_name}]\n{text}",
                    structured_output={"server": server.name, "tool": remote_name, "is_error": is_err},
                    ui_details={"server": server.name, "remote_name": remote_name},
                    is_error=is_err,
                    error_code="MCP_TOOL_ERROR" if is_err else None,
                )
            except Exception as exc:
                formatted = _format_mcp_error(exc)
                if st:
                    st.consecutive_failures += 1
                    backoff_s = min(300.0, 2.0 ** st.consecutive_failures)
                    st.backoff_until = time.time() + backoff_s
                    st.status = "circuit_open" if st.consecutive_failures >= 3 else "degraded"
                    st.last_error = formatted
                return ToolResult(
                    model_output=f"MCP call '{full_name}' failed: {formatted}",
                    is_error=True,
                    error_code="MCP_CALL_ERROR",
                )

        return _handler

    async def _handle_mcp_catalog(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cat = self.get_catalog()
        return ToolResult(
            model_output=json.dumps(cat, ensure_ascii=False, indent=2),
            structured_output=cat,
        )

    def get_catalog(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "servers": [
                {
                    "name": st.name,
                    "transport": st.transport,
                    "status": st.status,
                    "tool_count": st.tool_count,
                    "consecutive_failures": st.consecutive_failures,
                    "last_error": st.last_error,
                }
                for st in self.server_statuses.values()
            ],
            "tools": list(self.registered_tools_meta),
        }
