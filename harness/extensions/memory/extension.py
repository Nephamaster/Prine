from __future__ import annotations

import asyncio
import json
from typing import Any

from ...config.settings import FalcoSettings
from ...kernel.model_gateway import ModelGateway
from ...kernel.registry import ExtensionHooks, ExtensionScope, PromptSection
from ...kernel.store import RuntimeStore
from ...kernel.tool_runtime import ToolExecutionContext
from ...kernel.types import ToolResult, ToolSpec
from .distiller import MemoryDistiller
from .store import MemoryStore


class MemoryExtension:
    """
    Cross-session Memory v3 Extension:
      - Separate `.falco/memory.sqlite` (WAL + FTS5 + optional local vector table)
      - Off-lock single-LLM background distillation on `finish_turn`
      - Compact <= 300 tokens user profile projected into Volatile Tail
      - `memory_search` (pre-loaded) and `memory_remember` (deferred)
      - Emits `memory_distill` (model_visible=0) system behavior nodes for Trajectory DevTools
    """

    name = "memory"

    def __init__(
        self,
        settings: FalcoSettings,
        gateway: ModelGateway,
        *,
        dedicated_memory_gateway: ModelGateway | None = None,
    ) -> None:
        self.settings = settings
        self.memory_store = MemoryStore(settings.runtime.memory_db_path)
        self.distiller = MemoryDistiller(
            settings,
            self.memory_store,
            gateway,
            dedicated_gateway=dedicated_memory_gateway,
        )
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=64)
        self._worker: asyncio.Task[None] | None = None
        self._cached_profile: str = ""

    async def setup(self, scope: ExtensionScope) -> None:
        await self.memory_store.open()
        await self.refresh_profile_cache()
        self._worker = asyncio.create_task(self._distill_worker())

        scope.register_prompt_section(
            PromptSection(
                section_id="memory.volatile_profile",
                title="User Memory Profile",
                content=lambda _ctx: self._cached_profile,
                stability="volatile",
                order=20,
            )
        )

        scope.register_tool(
            ToolSpec(
                name="memory_search",
                category="search",
                description=(
                    "Search cross-session long-term memories (daily episodes, evergreen user preferences, "
                    "and reflections) using hybrid FTS5 + decay ranking."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 20},
                    },
                    "required": ["query"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                source="builtin",
            ),
            self._handle_memory_search,
        )

        scope.register_tool(
            ToolSpec(
                name="memory_remember",
                category="action",
                description="Explicitly store or update an Evergreen user preference or durable fact slot.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "slot_key": {"type": "string"},
                        "note": {"type": "string"},
                        "importance": {"type": "integer", "default": 8, "minimum": 1, "maximum": 10},
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["slot_key", "note"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="sequential",
                deferred=True,
                source="builtin",
            ),
            self._handle_memory_remember,
        )

        scope.register_hooks(
            ExtensionHooks(
                prepare_request=self._on_prepare_request,
                finish_turn=self._on_finish_turn,
            )
        )
        scope.on_dispose(self._shutdown)

    async def refresh_profile_cache(self) -> str:
        self._cached_profile = await self.memory_store.build_volatile_profile(
            max_tokens=self.settings.memory.volatile_profile_max_tokens
        )
        return self._cached_profile

    async def _on_prepare_request(self, _ctx: Any) -> None:
        await self.refresh_profile_cache()

    async def _on_finish_turn(self, ctx: Any, turn_summary: dict[str, Any]) -> None:
        conv_id = str(turn_summary.get("conversation_id") or ctx.conversation_id)
        turn_id = str(turn_summary.get("turn_id") or ctx.turn_id)
        store: RuntimeStore = ctx.store

        entries = await store.list_entries(conv_id, model_visible_only=True)
        turn_entries = [e for e in entries if e.turn_id == turn_id]
        user_parts = [str(e.payload.get("content", "")) for e in turn_entries if e.kind == "user"]
        asst_parts = [
            str(e.payload.get("content", ""))
            for e in turn_entries
            if e.kind == "assistant" and e.payload.get("content")
        ]
        tool_summaries = [
            f"{e.payload.get('tool_name')} (err={e.payload.get('is_error')})"
            for e in turn_entries
            if e.kind == "tool_result"
        ]
        if not user_parts and not asst_parts:
            return

        job = {
            "store": store,
            "conversation_id": conv_id,
            "turn_id": turn_id,
            "user_text": "\n".join(user_parts),
            "assistant_text": "\n".join(asst_parts),
            "tool_summaries": tool_summaries,
        }
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            pass

    async def _distill_worker(self) -> None:
        while True:
            job = await self._queue.get()
            if job is None:
                self._queue.task_done()
                return
            try:
                res = await self.distiller.distill_turn(
                    conversation_id=job["conversation_id"],
                    turn_id=job["turn_id"],
                    user_text=job["user_text"],
                    assistant_text=job["assistant_text"],
                    tool_summaries=job["tool_summaries"],
                )
                await self.refresh_profile_cache()
                runtime_store: RuntimeStore = job["store"]
                await runtime_store.append_entry(
                    job["conversation_id"],
                    kind="memory_distill",
                    turn_id=job["turn_id"],
                    payload={
                        "episode_id": res["episode_id"],
                        "created": res["created"],
                        "evergreen_ops": len(res["evergreen_ops"]),
                        "evergreen_details": res["evergreen_ops"],
                        "reflections_added": len(res["reflection_ids"]),
                    },
                    meta={"source": "memory_extension"},
                    model_visible=False,
                    publish_event_type="system_behavior",
                )
            except Exception:
                # Background memory distillation failures never affect user session
                pass
            finally:
                self._queue.task_done()

    async def flush(self, timeout_s: float = 5.0) -> None:
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout_s)
        except asyncio.TimeoutError:
            pass

    async def search(self, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        return await self.memory_store.search_hybrid(
            query,
            limit=limit,
            daily_half_life_days=self.settings.memory.daily_half_life_days,
            daily_lookback_days=self.settings.memory.daily_lookback_days,
        )

    async def _handle_memory_search(
        self, ctx: ToolExecutionContext, args: dict[str, Any]
    ) -> ToolResult:
        query = str(args["query"]).strip()
        limit = int(args.get("limit", 8) or 8)
        hits = await self.search(query, limit=limit)
        if not hits:
            return ToolResult(
                model_output=f"No long-term memories matched '{query}'.",
                structured_output={"query": query, "hits": []},
            )
        lines = [f"Found {len(hits)} memory item(s) for '{query}':"]
        for h in hits:
            lines.append(f"- ({h['kind']}, score={h['score']}) {h['summary']}")
        return ToolResult(
            model_output="\n".join(lines),
            structured_output={"query": query, "hits": hits},
        )

    async def _handle_memory_remember(
        self, ctx: ToolExecutionContext, args: dict[str, Any]
    ) -> ToolResult:
        res = await self.memory_store.apply_evergreen_op(
            action="UPDATE",
            slot_key=str(args["slot_key"]),
            note=str(args["note"]),
            importance=int(args.get("importance", 8) or 8),
            confidence=1.0,
            tags=[str(t) for t in (args.get("tags") or [])],
            source_conv_id=ctx.conversation_id,
            source_turn_id=ctx.turn_id,
        )
        await self.refresh_profile_cache()
        return ToolResult(
            model_output=f"Stored evergreen memory slot '{res['slot_key']}' ({res['action']}).",
            structured_output=res,
        )

    async def _shutdown(self) -> None:
        if self._worker is not None and not self._worker.done():
            try:
                await asyncio.wait_for(self._queue.put(None), timeout=1.0)
                await asyncio.wait_for(self._worker, timeout=3.0)
            except Exception:
                self._worker.cancel()
            self._worker = None
        await self.memory_store.close()
