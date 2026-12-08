from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml

from ..config.settings import PrineSettings, ModelConfig, normalize_model_api
from .blobs import BlobSlice, BlobStore
from .context import CompactionManager, ContextBuilder
from .loop import LoopDriver, StandardLoopDriver, StreamTimeoutError
from .model_gateway import ModelGateway, create_model_gateway, infer_model_api
from .registry import Extension, ExtensionRegistry, ExtensionScope, PromptSection, ScopedView
from .store import EventBus, RuntimeStore
from .types import (
    ConversationRecord,
    Entry,
    ExecutionFence,
    RuntimeEvent,
    SubmissionRecord,
    WaitRecord,
    WaitResolution,
    new_id,
)
from .tool_runtime import ToolRuntime


class BusyConversationError(RuntimeError):
    """Raised when submitting with when_busy='reject' while a conversation is running."""


class _KernelBuiltinExtension:
    name = "kernel"

    def __init__(self, settings: PrineSettings, tool_runtime: ToolRuntime) -> None:
        self._settings = settings
        self._tool_runtime = tool_runtime

    async def setup(self, scope: ExtensionScope) -> None:
        self._tool_runtime.register_builtin_tools(scope)

        soul_text = ""
        soul_path = self._settings.agent.soul_path
        if soul_path.exists():
            try:
                soul_text = soul_path.read_text(encoding="utf-8").strip()
            except OSError:
                soul_text = ""

        if soul_text:
            scope.register_prompt_section(
                PromptSection(
                    section_id="kernel.soul",
                    title="Identity & Soul",
                    content=soul_text,
                    stability="static",
                    order=10,
                )
            )

        scope.register_prompt_section(
            PromptSection(
                section_id="kernel.core_rules",
                title="Runtime Rules",
                content=(
                    "- Only access files inside approved workspace directories.\n"
                    "- When a tool output is offloaded to `$ref:<id>`, use `read_evidence` to inspect slices "
                    "or pass `$ref:<id>` directly to downstream tools.\n"
                    "- Use `tool_search` to discover and activate deferred/MCP tools on demand."
                ),
                stability="static",
                order=20,
            )
        )


class PrineHarness:
    """Public microkernel facade coordinating Store, Blobs, Registry, LoopDriver, and Extensions."""

    def __init__(
        self,
        settings: PrineSettings,
        *,
        gateway: ModelGateway | None = None,
        loop_driver: LoopDriver | None = None,
        extra_context: dict[str, Any] | None = None,
    ) -> None:
        self.settings = settings
        self.event_bus = EventBus()
        self.store = RuntimeStore(settings.runtime.runtime_db_path, event_bus=self.event_bus)
        self.blobs = BlobStore(settings.runtime.blobs_dir)
        self.registry = ExtensionRegistry(event_bus=self.event_bus)
        self.gateway: ModelGateway = gateway or create_model_gateway(settings.model)
        self.loop_driver: LoopDriver = loop_driver or StandardLoopDriver()
        self.context_builder = ContextBuilder(settings, self.store, self.blobs)
        self.compaction = CompactionManager(settings, self.store, self.gateway)
        self.tool_runtime = ToolRuntime(settings, self.store, self.blobs)
        self.extra_context: dict[str, Any] = dict(extra_context or {})

        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_fences: dict[str, ExecutionFence] = {}
        self._child_map: dict[str, set[str]] = {}
        self._opened = False
        self._startup_reconcile_report: dict[str, int] = {}
        self._runtime_api_key_override: str | None = None
        self._has_custom_gateway = gateway is not None

    @property
    def startup_reconcile_report(self) -> dict[str, int]:
        return dict(self._startup_reconcile_report)

    def get_model_settings(self) -> dict[str, Any]:
        m = self.settings.model
        env_key = m.resolve_api_key()
        if self._runtime_api_key_override:
            key_configured = True
            key_source = "runtime_override"
        elif env_key:
            key_configured = True
            key_source = "env"
        else:
            key_configured = False
            key_source = "missing"

        resolved_api = infer_model_api(api=m.api, base_url=m.base_url, model_id=m.id)
        return {
            "id": m.id,
            "api": m.api,
            "resolved_api": resolved_api,
            "base_url": m.base_url,
            "api_key_env": m.api_key_env,
            "api_key_configured": key_configured,
            "api_key_source": key_source,
            "context_window_tokens": m.context_window_tokens,
            "max_output_tokens": m.max_output_tokens,
            "temperature": m.temperature,
            "reasoning_effort": m.reasoning_effort,
            "reasoning_summary": m.reasoning_summary,
            "anthropic_version": m.anthropic_version,
            "request_timeout_s": m.request_timeout_s,
            "config_path": str(self.settings.config_path) if self.settings.config_path else None,
        }

    async def update_model_settings(
        self,
        *,
        id: str | None = None,
        api: str | None = None,
        base_url: str | None = None,
        api_key_env: str | None = None,
        api_key: str | None = None,
        clear_api_key_override: bool = False,
        context_window_tokens: int | None = None,
        max_output_tokens: int | None = None,
        clear_max_output_tokens: bool = False,
        temperature: float | None = None,
        clear_temperature: bool = False,
        reasoning_effort: str | None = None,
        clear_reasoning_effort: bool = False,
        reasoning_summary: str | None = None,
        clear_reasoning_summary: bool = False,
        request_timeout_s: float | None = None,
        persist_to_config: bool = False,
    ) -> dict[str, Any]:
        cur = self.settings.model
        new_id_val = (id.strip() if id is not None else cur.id)
        if not new_id_val:
            raise ValueError("model.id must be non-empty")
        new_base_url = (base_url.strip() if base_url is not None else cur.base_url)
        if not new_base_url:
            raise ValueError("model.base_url must be non-empty")
        parsed_url = urlparse(new_base_url)
        if (
            parsed_url.scheme not in ("http", "https")
            or not parsed_url.netloc
            or any(ch.isspace() for ch in new_base_url)
        ):
            raise ValueError("model.base_url must be a valid http(s) URL")
        new_api = normalize_model_api(api) if api is not None else cur.api
        new_key_env = (api_key_env.strip() if api_key_env is not None else cur.api_key_env) or "LLM_API_KEY"
        new_ctx = int(context_window_tokens) if context_window_tokens is not None else cur.context_window_tokens
        if new_ctx < 1024:
            raise ValueError("model.context_window_tokens must be >= 1024")
        new_timeout = float(request_timeout_s) if request_timeout_s is not None else cur.request_timeout_s
        if not math.isfinite(new_timeout) or new_timeout <= 0:
            raise ValueError("model.request_timeout_s must be > 0")

        new_max_out = None if clear_max_output_tokens else (int(max_output_tokens) if max_output_tokens is not None else cur.max_output_tokens)
        if new_max_out is not None and new_max_out < 1:
            raise ValueError("model.max_output_tokens must be >= 1")
        new_temp = None if clear_temperature else (float(temperature) if temperature is not None else cur.temperature)
        if new_temp is not None and (not math.isfinite(new_temp) or new_temp < 0.0 or new_temp > 2.0):
            raise ValueError("model.temperature must be between 0.0 and 2.0")
        new_effort = None if clear_reasoning_effort else ((reasoning_effort.strip() or None) if reasoning_effort is not None else cur.reasoning_effort)
        new_summary = None if clear_reasoning_summary else ((reasoning_summary.strip() or None) if reasoning_summary is not None else cur.reasoning_summary)

        new_model = ModelConfig(
            id=new_id_val,
            api=new_api,
            base_url=new_base_url,
            api_key_env=new_key_env,
            context_window_tokens=new_ctx,
            max_output_tokens=new_max_out,
            temperature=new_temp,
            reasoning_effort=new_effort,
            reasoning_summary=new_summary,
            anthropic_version=cur.anthropic_version,
            request_timeout_s=new_timeout,
        )

        if clear_api_key_override:
            self._runtime_api_key_override = None
        elif api_key is not None and api_key.strip():
            self._runtime_api_key_override = api_key.strip()

        self.settings = replace(self.settings, model=new_model)
        self.context_builder.settings = self.settings
        self.compaction.settings = self.settings
        self.tool_runtime.settings = self.settings

        if not self._has_custom_gateway:
            effective_key = self._runtime_api_key_override if self._runtime_api_key_override is not None else new_model.resolve_api_key()
            new_gateway = create_model_gateway(new_model, api_key_override=effective_key)
            self.gateway = new_gateway
            self.compaction.gateway = new_gateway
            mem_ext = self.extra_context.get("memory_extension")
            if mem_ext is not None and hasattr(mem_ext, "distiller"):
                mem_ext.distiller._fallback_gateway = new_gateway

        persisted = False
        if persist_to_config and self.settings.config_path and self.settings.config_path.exists():
            cfg_path = self.settings.config_path

            def _save_yaml() -> None:
                raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
                if not isinstance(raw, dict):
                    raw = {}
                model_block = dict(raw.get("model") or {})
                # Never persist raw API keys into config.yaml!
                model_block["id"] = new_model.id
                model_block["api"] = new_model.api
                model_block["base_url"] = new_model.base_url
                model_block["api_key_env"] = new_model.api_key_env
                model_block["context_window_tokens"] = new_model.context_window_tokens
                model_block["max_output_tokens"] = new_model.max_output_tokens
                model_block["temperature"] = new_model.temperature
                model_block["reasoning_effort"] = new_model.reasoning_effort
                model_block["reasoning_summary"] = new_model.reasoning_summary
                model_block["request_timeout_s"] = new_model.request_timeout_s
                raw["model"] = model_block
                cfg_path.write_text(
                    yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                    encoding="utf-8",
                )

            await asyncio.to_thread(_save_yaml)
            persisted = True

        result = self.get_model_settings()
        result["persisted_to_config"] = persisted
        return result

    async def open(self) -> None:
        if self._opened:
            return
        await self.store.open()
        self._startup_reconcile_report = await self.store.reconcile_crash_tail()
        if "kernel" not in self.registry.installed_extensions:
            await self.registry.install(_KernelBuiltinExtension(self.settings, self.tool_runtime))
        self._opened = True

    async def close(self) -> None:
        # Cancel active conversation loops gracefully
        for cid in list(self._active_fences.keys()):
            try:
                await self.abort(cid)
            except Exception:
                pass
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks.values(), return_exceptions=True)
            self._active_tasks.clear()
        await self.registry.dispose_all()
        self.event_bus.close()
        await self.store.close()
        self._opened = False

    async def register_extension(self, extension: Extension) -> None:
        await self.registry.install(extension)

    async def uninstall_extension(self, extension_name: str) -> bool:
        return await self.registry.uninstall(extension_name)

    async def reload_extension(self, extension: Extension) -> None:
        await self.registry.reload(extension)

    # ------------------------------------------------------------------
    # Conversations & Trajectory
    # ------------------------------------------------------------------

    async def create_conversation(
        self,
        *,
        conversation_id: str | None = None,
        title: str = "",
        parent_id: str | None = None,
        owner_task_id: str | None = None,
        scope_policy: dict[str, Any] | None = None,
    ) -> ConversationRecord:
        initial_docs: dict[str, dict[str, Any]] = {
            "prine.agent": {
                "cwd": "/workspace",
                "active_tools": [],
                "scope_policy": scope_policy or {},
            },
            "prine.inbox": {"steer": [], "follow_up": []},
            "prine.live": {},
            "prine.usage": {
                "total": {
                    "input_uncached": 0,
                    "input_cache_read": 0,
                    "input_cache_write": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                },
                "kv_cache_hit_ratio": 0.0,
                "last_context_tokens": 0,
                "model_calls": 0,
            },
        }
        conv = await self.store.create_conversation(
            conversation_id=conversation_id,
            title=title,
            parent_id=parent_id,
            owner_task_id=owner_task_id,
            initial_docs=initial_docs,
        )
        if parent_id:
            self._child_map.setdefault(parent_id, set()).add(conv.conversation_id)
        return conv

    async def list_conversations(
        self, *, include_children: bool = False, limit: int = 100
    ) -> list[ConversationRecord]:
        return await self.store.list_conversations(include_children=include_children, limit=limit)

    async def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            return None
        pending_waits = await self.store.list_pending_waits(conversation_id)
        usage = await self.store.get_document(conversation_id, "prine.usage", default={})
        agent = await self.store.get_document(conversation_id, "prine.agent", default={})
        return {
            **conv.to_dict(),
            "pending_waits": [w.to_dict() for w in pending_waits],
            "usage": usage,
            "agent": agent,
            "sandbox_mode": self.extra_context.get("sandbox_mode", self.settings.governance.sandbox.driver),
        }

    async def delete_conversation(self, conversation_id: str) -> bool:
        descendants = await self.store.list_descendant_ids(conversation_id)
        for cid in reversed([conversation_id, *descendants]):
            try:
                await self.abort(cid)
            except Exception:
                pass
            self._child_map.pop(cid, None)

        deleted_ids = await self.store.delete_conversation_tree(conversation_id)
        env = self.extra_context.get("workspace_env")
        if env is not None and hasattr(env, "cleanup_thread"):
            for cid in deleted_ids:
                try:
                    await env.cleanup_thread(cid)
                except Exception:
                    pass
        return bool(deleted_ids)

    async def list_mounts(self, conversation_id: str) -> list[dict[str, Any]]:
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")
        env = self.extra_context.get("workspace_env")
        if env is None or not hasattr(env, "get_mounts"):
            return []
        from ..environment.base import MountSpec

        ws_doc = await self.store.get_document(conversation_id, "prine.workspace", default={})
        raw_override = ws_doc.get("mounts_override")
        if isinstance(raw_override, list) and raw_override:
            mounts = tuple(MountSpec.from_dict(m) for m in raw_override if isinstance(m, dict))
        else:
            raw_user = ws_doc.get("user_mounts")
            extra = (
                tuple(MountSpec.from_dict(m) for m in raw_user if isinstance(m, dict))
                if isinstance(raw_user, list)
                else ()
            )
            mounts = env.get_mounts(conversation_id, extra_mounts=extra)
        return [m.to_dict() for m in mounts]

    async def add_user_mount(
        self,
        conversation_id: str,
        *,
        host_path: str,
        alias: str,
        mode: Literal["ro", "rw"] = "ro",
    ) -> dict[str, Any]:
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")
        env = self.extra_context.get("workspace_env")
        if env is None or not hasattr(env, "validate_user_mount"):
            raise RuntimeError("Workspace environment does not support mounts")

        spec = env.validate_user_mount(host_path, alias=alias, mode=mode)

        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            existing = [
                m
                for m in (doc.get("user_mounts") or [])
                if isinstance(m, dict) and m.get("alias") != spec.alias
            ]
            existing.append(spec.to_dict())
            doc["user_mounts"] = existing
            return doc

        await self.store.update_document(conversation_id, "prine.workspace", _mutate, default={})
        return spec.to_dict()

    async def remove_user_mount(self, conversation_id: str, alias: str) -> bool:
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")
        removed = False

        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            nonlocal removed
            current = list(doc.get("user_mounts") or [])
            kept = [m for m in current if not (isinstance(m, dict) and m.get("alias") == alias)]
            removed = len(kept) != len(current)
            doc["user_mounts"] = kept
            return doc

        await self.store.update_document(conversation_id, "prine.workspace", _mutate, default={})
        return removed

    async def get_trajectory(
        self,
        conversation_id: str,
        *,
        before_seq: int | None = None,
        limit: int = 50,
        include_system: bool = True,
    ) -> dict[str, Any]:
        return await self.store.get_trajectory(
            conversation_id,
            before_seq=before_seq,
            limit=limit,
            include_system=include_system,
        )

    async def read_blob(self, ref_id: str, *, offset: int = 0, limit: int = 6000) -> BlobSlice:
        sha = self.blobs.resolve_sha256(ref_id)
        if sha is None:
            raise FileNotFoundError(f"Blob ref not found: {ref_id}")
        return self.blobs.read_slice(sha, offset=offset, limit=limit)

    # ------------------------------------------------------------------
    # Execution Lifecycle (Submit / Wait / Compact / Abort)
    # ------------------------------------------------------------------

    async def _build_scoped_view(self, conversation_id: str) -> ScopedView:
        agent_doc = await self.store.get_document(conversation_id, "prine.agent", default={})
        policy = agent_doc.get("scope_policy") or {}
        allowed_ext = set(policy["allowed_extensions"]) if "allowed_extensions" in policy else None
        denied_ext = set(policy["denied_extensions"]) if "denied_extensions" in policy else None
        allowed_tools = set(policy["allowed_tools"]) if "allowed_tools" in policy else None
        denied_tools = set(policy["denied_tools"]) if "denied_tools" in policy else None
        return self.registry.view(
            allowed_extensions=allowed_ext,
            denied_extensions=denied_ext,
            allowed_tools=allowed_tools,
            denied_tools=denied_tools,
        )

    def is_running(self, conversation_id: str) -> bool:
        task = self._active_tasks.get(conversation_id)
        return task is not None and not task.done()

    async def submit(
        self,
        conversation_id: str,
        content: str,
        *,
        request_id: str | None = None,
        when_busy: Literal["steer", "follow_up", "reject"] = "follow_up",
        response_style: str | None = None,
        extra_context: dict[str, Any] | None = None,
    ) -> SubmissionRecord:
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")

        req_id = request_id or new_id("req")
        req_payload = {
            "content": content,
            "when_busy": when_busy,
            "response_style": response_style or self.settings.agent.default_response_style,
        }
        submission, created = await self.store.create_or_get_submission(
            conversation_id,
            request_id=req_id,
            request_payload=req_payload,
            mode=when_busy,
        )
        if not created:
            return submission

        running = self.is_running(conversation_id)
        if running and when_busy == "reject":
            await self.store.update_submission(
                submission.submission_id,
                status="cancelled",
                error_message="conversation_busy",
            )
            raise BusyConversationError(f"Conversation '{conversation_id}' is busy")

        item = {
            "submission_id": submission.submission_id,
            "turn_id": new_id("turn"),
            "content": content,
            "response_style": req_payload["response_style"],
        }

        def _enqueue(doc: dict[str, Any]) -> dict[str, Any]:
            if running and when_busy == "steer":
                steers = list(doc.get("steer") or [])
                steers.append(item)
                doc["steer"] = steers
            else:
                fu = list(doc.get("follow_up") or [])
                fu.append(item)
                doc["follow_up"] = fu
            return doc

        await self.store.update_document(
            conversation_id, "prine.inbox", _enqueue, default={"steer": [], "follow_up": []}
        )

        if not running:
            await self._start_driver_task(conversation_id, extra_context=extra_context)

        return submission

    async def wait_idle(self, conversation_id: str, *, timeout_s: float | None = None) -> None:
        task = self._active_tasks.get(conversation_id)
        if task is None:
            return
        if timeout_s is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        else:
            await asyncio.shield(task)

    async def _start_driver_task(
        self, conversation_id: str, *, extra_context: dict[str, Any] | None = None
    ) -> None:
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")

        fence = ExecutionFence(
            conversation_id=conversation_id,
            turn_id=new_id("run"),
            generation=conv.generation,
            cancel_event=asyncio.Event(),
        )
        view = await self._build_scoped_view(conversation_id)
        merged_extra = {**self.extra_context, **(extra_context or {})}
        merged_extra["harness"] = self

        async def _runner() -> None:
            try:
                await self.loop_driver.run(
                    conversation_id=conversation_id,
                    fence=fence,
                    view=view,
                    store=self.store,
                    blobs=self.blobs,
                    settings=self.settings,
                    gateway=self.gateway,
                    context_builder=self.context_builder,
                    compaction=self.compaction,
                    tool_runtime=self.tool_runtime,
                    extra_context=merged_extra,
                )
            except asyncio.CancelledError:
                cur = await self.store.get_conversation(conversation_id)
                if cur and cur.status == "running":
                    await self.store.update_conversation_status(conversation_id, status="cancelled")
                self.event_bus.publish(
                    RuntimeEvent(
                        event_type="turn_cancelled",
                        conversation_id=conversation_id,
                        payload={"generation": fence.generation},
                    )
                )
            except StreamTimeoutError as exc:
                await self.store.update_conversation_status(conversation_id, status="failed")
                self.event_bus.publish(
                    RuntimeEvent(
                        event_type="error",
                        conversation_id=conversation_id,
                        payload={"error_code": exc.phase.upper(), "message": str(exc)},
                    )
                )
            except Exception as exc:
                await self.store.update_conversation_status(conversation_id, status="failed")
                self.event_bus.publish(
                    RuntimeEvent(
                        event_type="error",
                        conversation_id=conversation_id,
                        payload={"error_code": "LOOP_ERROR", "message": str(exc)},
                    )
                )
            finally:
                if self._active_fences.get(conversation_id) is fence:
                    self._active_fences.pop(conversation_id, None)
                current_task = asyncio.current_task()
                if self._active_tasks.get(conversation_id) is current_task:
                    self._active_tasks.pop(conversation_id, None)

        self._active_fences[conversation_id] = fence
        task = asyncio.create_task(_runner())
        self._active_tasks[conversation_id] = task

    async def resolve_wait(
        self,
        wait_id: str,
        resolution: WaitResolution,
        *,
        resume: bool = True,
    ) -> WaitRecord:
        wait = await self.store.get_wait(wait_id)
        if wait is None:
            raise KeyError(f"Wait not found: {wait_id}")
        if wait.status != "pending":
            raise ValueError(f"Wait '{wait_id}' is not pending (status={wait.status})")

        status_map = {
            "approve": "approved",
            "deny": "denied",
            "answer": "answered",
            "cancel": "cancelled",
        }
        new_status = status_map[resolution.decision]
        resolved = await self.store.resolve_wait_record(
            wait_id, status=new_status, resolution=resolution.to_dict()
        )

        cid = wait.conversation_id
        live_doc = await self.store.get_document(cid, "prine.live", default={})
        resume_state = live_doc.get("pending_wait_resume")

        if resolution.decision == "approve":
            if resolution.session_grant and wait.payload.get("allow_session_grant"):
                scope_key = str(wait.payload.get("grant_scope") or wait.payload.get("tool_name") or "")
                if scope_key:
                    def _grant(doc: dict[str, Any]) -> dict[str, Any]:
                        grants = dict(doc.get("grants") or {})
                        grants[scope_key] = {"granted_at": resolved.resolved_at, "wait_id": wait_id}
                        doc["grants"] = grants
                        return doc

                    await self.store.update_document(cid, "hitl.grants", _grant, default={"grants": {}})

            if resume_state and wait.tool_call_id:
                approved = set(resume_state.get("approved_call_ids") or [])
                approved.add(wait.tool_call_id)
                resume_state["approved_call_ids"] = sorted(approved)
                live_doc["pending_wait_resume"] = resume_state
                await self.store.put_document(cid, "prine.live", live_doc)

        elif resolution.decision in ("deny", "cancel"):
            if wait.tool_call_id:
                await self.store.append_entry(
                    cid,
                    kind="tool_result",
                    turn_id=wait.turn_id,
                    parent_entry_id=resume_state.get("assistant_entry_id") if resume_state else None,
                    payload={
                        "tool_call_id": wait.tool_call_id,
                        "tool_name": str(wait.payload.get("tool_name", "")),
                        "model_output": (
                            f"User denied tool execution ({resolution.comment or 'no comment'})."
                        ),
                        "is_error": True,
                        "error_code": "USER_DENIED",
                    },
                    meta={"wait_id": wait_id},
                    model_visible=True,
                )
            if resume_state and wait.tool_call_id:
                resume_state["remaining_calls"] = [
                    c for c in (resume_state.get("remaining_calls") or []) if c.get("call_id") != wait.tool_call_id
                ]
                live_doc["pending_wait_resume"] = resume_state
                await self.store.put_document(cid, "prine.live", live_doc)

        elif resolution.decision == "answer":
            if wait.tool_call_id:
                await self.store.append_entry(
                    cid,
                    kind="tool_result",
                    turn_id=wait.turn_id,
                    parent_entry_id=resume_state.get("assistant_entry_id") if resume_state else None,
                    payload={
                        "tool_call_id": wait.tool_call_id,
                        "tool_name": str(wait.payload.get("tool_name", "ask_clarification")),
                        "model_output": f"User clarification response: {resolution.answer or ''}",
                        "structured_output": {"answer": resolution.answer or ""},
                        "is_error": False,
                    },
                    meta={"wait_id": wait_id},
                    model_visible=True,
                )
            if resume_state and wait.tool_call_id:
                resume_state["remaining_calls"] = [
                    c for c in (resume_state.get("remaining_calls") or []) if c.get("call_id") != wait.tool_call_id
                ]
                live_doc["pending_wait_resume"] = resume_state
                await self.store.put_document(cid, "prine.live", live_doc)

        # Resume loop if requested and no other waits remain pending
        if resume:
            still_pending = await self.store.list_pending_waits(cid)
            if not still_pending and not self.is_running(cid):
                await self._start_driver_task(cid)

        return resolved

    async def compact(
        self, conversation_id: str, *, keep_recent_entries: int | None = None
    ) -> Entry | None:
        view = await self._build_scoped_view(conversation_id)
        return await self.compaction.compact_now(
            conversation_id,
            view=view,
            ctx=None,
            reason="manual",
            keep_recent_override=keep_recent_entries,
        )

    async def abort(self, conversation_id: str) -> None:
        # Cascade abort bottom-up to child conversations first
        children = list(self._child_map.get(conversation_id, set()))
        for child_id in children:
            await self.abort(child_id)

        conv = await self.store.get_conversation(conversation_id)
        if conv is not None:
            await self.store.update_conversation_status(
                conversation_id, status="cancelled", bump_generation=True
            )

        fence = self._active_fences.get(conversation_id)
        if fence is not None:
            fence.cancel_event.set()
        task = self._active_tasks.get(conversation_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

    async def watch_events(self, conversation_id: str) -> AsyncIterator[RuntimeEvent]:
        async for event in self.event_bus.subscribe(conversation_id):
            yield event
