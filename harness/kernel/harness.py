from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

from ..config.settings import FalcoSettings
from .blobs import BlobSlice, BlobStore
from .context import CompactionManager, ContextBuilder
from .loop import LoopDriver, StandardLoopDriver, StreamTimeoutError
from .model_gateway import AsyncOpenAIGateway, ModelGateway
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

    def __init__(self, settings: FalcoSettings, tool_runtime: ToolRuntime) -> None:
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


class FalcoHarness:
    """Public microkernel facade coordinating Store, Blobs, Registry, LoopDriver, and Extensions."""

    def __init__(
        self,
        settings: FalcoSettings,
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
        self.gateway: ModelGateway = gateway or AsyncOpenAIGateway(
            base_url=settings.model.base_url,
            api_key=settings.model.resolve_api_key(),
            temperature=settings.model.temperature,
            request_timeout_s=settings.model.request_timeout_s,
        )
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

    @property
    def startup_reconcile_report(self) -> dict[str, int]:
        return dict(self._startup_reconcile_report)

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
            "falco.agent": {
                "cwd": str(self.settings.workspace.default_working_directory),
                "active_tools": [],
                "scope_policy": scope_policy or {},
            },
            "falco.inbox": {"steer": [], "follow_up": []},
            "falco.live": {},
            "falco.usage": {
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
        usage = await self.store.get_document(conversation_id, "falco.usage", default={})
        agent = await self.store.get_document(conversation_id, "falco.agent", default={})
        return {
            **conv.to_dict(),
            "pending_waits": [w.to_dict() for w in pending_waits],
            "usage": usage,
            "agent": agent,
            "sandbox_mode": self.extra_context.get("sandbox_mode", self.settings.governance.sandbox.driver),
        }

    async def delete_conversation(self, conversation_id: str) -> bool:
        await self.abort(conversation_id)
        return await self.store.delete_conversation(conversation_id)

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
        agent_doc = await self.store.get_document(conversation_id, "falco.agent", default={})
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
            conversation_id, "falco.inbox", _enqueue, default={"steer": [], "follow_up": []}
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
        live_doc = await self.store.get_document(cid, "falco.live", default={})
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
                await self.store.put_document(cid, "falco.live", live_doc)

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
                await self.store.put_document(cid, "falco.live", live_doc)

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
                await self.store.put_document(cid, "falco.live", live_doc)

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
