from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..config.settings import FalcoSettings
from .blobs import BlobStore
from .context import CompactionManager, ContextBuilder
from .model_gateway import ModelGateway
from .registry import OnYieldDecision, ScopedView
from .store import RuntimeStore
from .tool_runtime import ExecutedToolCall, ToolRuntime
from .types import (
    ExecutionFence,
    ModelResponse,
    ModelStreamDelta,
    RuntimeEvent,
    ToolCall,
    UsageDelta,
    new_id,
)


class StreamTimeoutError(TimeoutError):
    def __init__(self, phase: str, timeout_s: float) -> None:
        super().__init__(f"Model stream timed out during {phase} after {timeout_s:.2f}s")
        self.phase = phase
        self.timeout_s = timeout_s


@dataclass
class TurnRuntimeContext:
    conversation_id: str
    turn_id: str
    fence: ExecutionFence
    store: RuntimeStore
    blobs: BlobStore
    settings: FalcoSettings
    view: ScopedView
    max_tool_steps: int
    turn_tool_steps: int = 0
    cwd: str = ""
    response_style: str = "natural"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def remaining_tool_steps(self) -> int:
        return max(0, self.max_tool_steps - self.turn_tool_steps)


class LoopDriver(Protocol):
    async def run(
        self,
        *,
        conversation_id: str,
        fence: ExecutionFence,
        view: ScopedView,
        store: RuntimeStore,
        blobs: BlobStore,
        settings: FalcoSettings,
        gateway: ModelGateway,
        context_builder: ContextBuilder,
        compaction: CompactionManager,
        tool_runtime: ToolRuntime,
        extra_context: dict[str, Any] | None = None,
    ) -> None: ...


class _StagnationTracker:
    """Detects consecutive identical failing tool calls within a turn."""

    def __init__(self, max_repeats: int) -> None:
        self.max_repeats = max(1, max_repeats)
        self._last_sig: tuple[str, str, str] | None = None
        self._count = 0
        self.tripped_signatures: set[tuple[str, str]] = set()

    def is_blocked(self, call: ToolCall) -> bool:
        return (call.name, call.args_hash()) in self.tripped_signatures

    def record(self, call: ToolCall, *, is_error: bool, error_code: str | None) -> bool:
        """Return True if stagnation threshold was just reached."""
        if not is_error:
            self._last_sig = None
            self._count = 0
            return False
        sig = (call.name, call.args_hash(), error_code or "ERROR")
        if sig == self._last_sig:
            self._count += 1
        else:
            self._last_sig = sig
            self._count = 1
        if self._count >= self.max_repeats:
            self.tripped_signatures.add((call.name, call.args_hash()))
            return True
        return False


class StandardLoopDriver:
    """Default durable ReAct loop driver with Inbox, Durable Wait, and Dual Watchdogs."""

    async def run(
        self,
        *,
        conversation_id: str,
        fence: ExecutionFence,
        view: ScopedView,
        store: RuntimeStore,
        blobs: BlobStore,
        settings: FalcoSettings,
        gateway: ModelGateway,
        context_builder: ContextBuilder,
        compaction: CompactionManager,
        tool_runtime: ToolRuntime,
        extra_context: dict[str, Any] | None = None,
    ) -> None:
        extra = dict(extra_context or {})

        while not fence.cancel_event.is_set():
            # 1. Check if we are resuming from a resolved Durable Wait
            live_doc = await store.get_document(conversation_id, "falco.live", default={})
            resume_state = live_doc.get("pending_wait_resume")

            if resume_state:
                pending_waits = await store.list_pending_waits(conversation_id)
                if pending_waits:
                    # Still waiting on another approval
                    await store.update_conversation_status(conversation_id, status="waiting")
                    return

                turn_id = str(resume_state["turn_id"])
                submission_id = resume_state.get("submission_id")
                turn_tool_steps = int(resume_state.get("turn_tool_steps", 0))
                max_tool_steps = int(
                    resume_state.get(
                        "max_tool_steps", extra.get("max_turn_tool_steps", settings.runtime.max_turn_tool_steps)
                    )
                )
                remaining_raw = resume_state.get("remaining_calls") or []
                approved_ids = set(resume_state.get("approved_call_ids") or [])
                assistant_entry_id = resume_state.get("assistant_entry_id")

                # Clear resume marker before executing to avoid replay loops
                live_doc.pop("pending_wait_resume", None)
                await store.put_document(conversation_id, "falco.live", live_doc)

                await store.update_conversation_status(conversation_id, status="running")
                if submission_id:
                    await store.update_submission(submission_id, status="running")

                resumed_calls = [
                    ToolCall(
                        call_id=c["call_id"],
                        name=c["name"],
                        arguments=c["arguments"],
                        parent_tool_call_id=c.get("parent_tool_call_id"),
                    )
                    for c in remaining_raw
                ]
                suspended = await self._run_turn(
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    submission_id=submission_id,
                    fence=fence,
                    view=view,
                    store=store,
                    blobs=blobs,
                    settings=settings,
                    gateway=gateway,
                    context_builder=context_builder,
                    compaction=compaction,
                    tool_runtime=tool_runtime,
                    max_tool_steps=max_tool_steps,
                    initial_turn_tool_steps=turn_tool_steps,
                    resume_calls=resumed_calls,
                    resume_approved_ids=approved_ids,
                    resume_assistant_entry_id=assistant_entry_id,
                    extra_context=extra,
                )
                if suspended:
                    return
                continue

            # 2. Pop next queued follow_up / submission from falco.inbox
            next_item = await self._pop_next_inbox_turn(store, conversation_id)
            if next_item is None:
                # All queued work done
                conv = await store.get_conversation(conversation_id)
                if conv and conv.status == "running":
                    await store.update_conversation_status(conversation_id, status="idle")
                return

            turn_id = next_item.get("turn_id") or new_id("turn")
            submission_id = next_item.get("submission_id")
            user_content = str(next_item.get("content", ""))
            response_style = str(next_item.get("response_style") or settings.agent.default_response_style)
            max_tool_steps = int(
                extra.get("max_turn_tool_steps", settings.runtime.max_turn_tool_steps)
            )

            await store.update_conversation_status(conversation_id, status="running")
            if submission_id:
                await store.update_submission(submission_id, status="running")

            # Commit user entry
            await store.append_entry(
                conversation_id,
                kind="user",
                turn_id=turn_id,
                payload={"content": user_content, "submission_id": submission_id},
                meta={"response_style": response_style},
                model_visible=True,
                publish_event_type="user_entry",
            )

            # Set conversation title on first turn if empty
            conv = await store.get_conversation(conversation_id)
            if conv and not conv.title and user_content.strip():
                title = user_content.strip().splitlines()[0][:60]
                await store.update_conversation_status(conversation_id, title=title)

            suspended = await self._run_turn(
                conversation_id=conversation_id,
                turn_id=turn_id,
                submission_id=submission_id,
                fence=fence,
                view=view,
                store=store,
                blobs=blobs,
                settings=settings,
                gateway=gateway,
                context_builder=context_builder,
                compaction=compaction,
                tool_runtime=tool_runtime,
                max_tool_steps=max_tool_steps,
                initial_turn_tool_steps=0,
                response_style=response_style,
                extra_context=extra,
            )
            if suspended:
                return

    async def _pop_next_inbox_turn(
        self, store: RuntimeStore, conversation_id: str
    ) -> dict[str, Any] | None:
        popped: list[dict[str, Any] | None] = [None]

        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            queue = list(doc.get("follow_up") or [])
            if queue:
                popped[0] = queue.pop(0)
                doc["follow_up"] = queue
            else:
                # Also drain any stray steer items when idle
                steers = list(doc.get("steer") or [])
                if steers:
                    popped[0] = steers.pop(0)
                    doc["steer"] = steers
            return doc

        await store.update_document(
            conversation_id, "falco.inbox", _mutate, default={"steer": [], "follow_up": []}
        )
        return popped[0]

    async def _drain_steer_messages(
        self, store: RuntimeStore, conversation_id: str, turn_id: str
    ) -> list[dict[str, Any]]:
        drained: list[dict[str, Any]] = []

        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            steers = list(doc.get("steer") or [])
            drained.extend(steers)
            doc["steer"] = []
            return doc

        await store.update_document(
            conversation_id, "falco.inbox", _mutate, default={"steer": [], "follow_up": []}
        )
        for item in drained:
            sub_id = item.get("submission_id")
            if sub_id:
                await store.update_submission(sub_id, status="running")
            await store.append_entry(
                conversation_id,
                kind="user",
                turn_id=turn_id,
                payload={"content": str(item.get("content", "")), "mode": "steer", "submission_id": sub_id},
                meta={"mode": "steer"},
                model_visible=True,
                publish_event_type="user_entry",
            )
        return drained

    async def _stream_with_watchdog(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        fence: ExecutionFence,
        store: RuntimeStore,
        settings: FalcoSettings,
        gateway: ModelGateway,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        session_id: str,
    ) -> ModelResponse:
        wd_cfg = settings.runtime.watchdog
        stream_cancel = asyncio.Event()
        first_delta_received = False
        last_activity = time.monotonic()
        timed_out_phase: list[tuple[str, float]] = []

        async def _on_delta(delta: ModelStreamDelta) -> None:
            nonlocal first_delta_received, last_activity
            if not first_delta_received and delta.kind in ("text", "thinking", "tool_call_delta"):
                first_delta_received = True
            last_activity = time.monotonic()

            if delta.kind == "text" and delta.text:
                store.event_bus.publish(
                    RuntimeEvent(
                        event_type="text_delta",
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        payload={"delta": delta.text},
                    )
                )
            elif delta.kind == "thinking" and delta.text:
                store.event_bus.publish(
                    RuntimeEvent(
                        event_type="thinking_delta",
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        payload={"delta": delta.text},
                    )
                )

        async def _watchdog_loop() -> None:
            start_ts = time.monotonic()
            poll_s = min(0.05, wd_cfg.ttft_timeout_s / 4.0, wd_cfg.stream_idle_timeout_s / 4.0)
            poll_s = max(0.01, poll_s)
            while not stream_cancel.is_set():
                if fence.cancel_event.is_set():
                    stream_cancel.set()
                    return
                now = time.monotonic()
                if not first_delta_received:
                    if (now - start_ts) >= wd_cfg.ttft_timeout_s:
                        timed_out_phase.append(("ttft_timeout", wd_cfg.ttft_timeout_s))
                        stream_cancel.set()
                        return
                else:
                    if (now - last_activity) >= wd_cfg.stream_idle_timeout_s:
                        timed_out_phase.append(("stream_idle_timeout", wd_cfg.stream_idle_timeout_s))
                        stream_cancel.set()
                        return
                await asyncio.sleep(poll_s)

        wd_task = asyncio.create_task(_watchdog_loop())
        stream_task = asyncio.create_task(
            gateway.stream(
                model=model,
                messages=messages,
                tools=tools,
                session_id=session_id,
                cancel_event=stream_cancel,
                on_delta=_on_delta,
            )
        )

        # If watchdog sets stream_cancel and stream doesn't notice immediately, cancel stream_task
        async def _cancel_bridge() -> None:
            await stream_cancel.wait()
            if not stream_task.done():
                stream_task.cancel()

        bridge_task = asyncio.create_task(_cancel_bridge())
        try:
            return await stream_task
        except asyncio.CancelledError:
            if timed_out_phase:
                phase, limit_s = timed_out_phase[0]
                await store.append_entry(
                    conversation_id,
                    kind="watchdog",
                    turn_id=turn_id,
                    payload={
                        "event": phase,
                        "timeout_s": limit_s,
                        "first_delta_received": first_delta_received,
                    },
                    meta={"source": "stream_watchdog"},
                    model_visible=False,
                    publish_event_type="system_behavior",
                )
                raise StreamTimeoutError(phase, limit_s) from None
            raise
        finally:
            stream_cancel.set()
            wd_task.cancel()
            bridge_task.cancel()
            await asyncio.gather(wd_task, bridge_task, return_exceptions=True)

    async def _update_usage_doc(
        self, store: RuntimeStore, conversation_id: str, delta: UsageDelta, estimated_context_tokens: int
    ) -> dict[str, Any]:
        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            prev = UsageDelta.from_dict(doc.get("total"))
            merged = prev.add(delta)
            total_in = merged.total_input
            hit_ratio = (merged.input_cache_read / total_in) if total_in > 0 else 0.0
            doc["total"] = merged.to_dict()
            doc["kv_cache_hit_ratio"] = round(hit_ratio, 4)
            doc["last_context_tokens"] = estimated_context_tokens
            doc["model_calls"] = int(doc.get("model_calls", 0)) + 1
            return doc

        updated = await store.update_document(conversation_id, "falco.usage", _mutate, default={})
        store.event_bus.publish(
            RuntimeEvent(
                event_type="usage_update",
                conversation_id=conversation_id,
                payload=updated,
            )
        )
        return updated

    async def _run_turn(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        submission_id: str | None,
        fence: ExecutionFence,
        view: ScopedView,
        store: RuntimeStore,
        blobs: BlobStore,
        settings: FalcoSettings,
        gateway: ModelGateway,
        context_builder: ContextBuilder,
        compaction: CompactionManager,
        tool_runtime: ToolRuntime,
        max_tool_steps: int,
        initial_turn_tool_steps: int = 0,
        response_style: str = "natural",
        resume_calls: list[ToolCall] | None = None,
        resume_approved_ids: set[str] | None = None,
        resume_assistant_entry_id: str | None = None,
        extra_context: dict[str, Any] | None = None,
    ) -> bool:
        """
        Execute one Turn. Returns True if suspended on a Durable Wait, False if finished.
        """
        stagnation = _StagnationTracker(settings.runtime.watchdog.max_identical_error_repeats)
        turn_tool_steps = initial_turn_tool_steps
        turn_usage = UsageDelta()
        turn_start_ts = time.monotonic()
        steer_submissions: list[str] = []

        agent_doc = await store.get_document(conversation_id, "falco.agent", default={})
        cwd = str(agent_doc.get("cwd") or settings.workspace.default_working_directory)

        ctx = TurnRuntimeContext(
            conversation_id=conversation_id,
            turn_id=turn_id,
            fence=fence,
            store=store,
            blobs=blobs,
            settings=settings,
            view=view,
            max_tool_steps=max_tool_steps,
            turn_tool_steps=turn_tool_steps,
            cwd=cwd,
            response_style=response_style,
            extra=dict(extra_context or {}),
        )

        # If resuming from a resolved Durable Wait, finish pending tool calls first!
        if resume_calls:
            suspended = await self._execute_and_commit_tool_calls(
                ctx=ctx,
                calls=resume_calls,
                assistant_entry_id=resume_assistant_entry_id,
                submission_id=submission_id,
                stagnation=stagnation,
                tool_runtime=tool_runtime,
                approved_call_ids=resume_approved_ids or set(),
            )
            if suspended:
                return True
            turn_tool_steps = ctx.turn_tool_steps

        final_entry_id: str | None = None
        yield_retries = 0

        while not fence.cancel_event.is_set():
            # Drain any real-time steer messages before next model call
            steers = await self._drain_steer_messages(store, conversation_id, turn_id)
            for s in steers:
                if s.get("submission_id"):
                    steer_submissions.append(str(s["submission_id"]))

            # Refresh cwd & active deferred tools from falco.agent
            agent_doc = await store.get_document(conversation_id, "falco.agent", default={})
            ctx.cwd = str(agent_doc.get("cwd") or settings.workspace.default_working_directory)
            active_deferred = set(agent_doc.get("active_tools") or [])

            # Hook: prepare_request
            for _ext_name, hooks in view.hooks:
                if hooks.prepare_request is not None:
                    await hooks.prepare_request(ctx)

            # Determine active tools for this provider call
            budget_exhausted = ctx.turn_tool_steps >= ctx.max_tool_steps
            active_regs = (
                []
                if budget_exhausted
                else view.list_tools(include_deferred=False, active_deferred=active_deferred)
            )
            tools_payload = [rt.spec.to_openai_tool() for rt in active_regs]
            active_tool_names = [rt.spec.name for rt in active_regs]

            # Build Cache-First 4-segment context
            built = await context_builder.build(
                conversation_id,
                view=view,
                ctx=ctx,
                active_tool_names=active_tool_names,
                tools_payload=tools_payload,
                cwd=ctx.cwd,
                turn_id=turn_id,
            )

            # Dual-threshold compaction check
            compacted = await compaction.maybe_schedule_or_wait(
                conversation_id,
                view=view,
                ctx=ctx,
                current_tokens=built.estimated_tokens,
            )
            if compacted is not None:
                # Rebuild context using the newly committed compaction anchor
                built = await context_builder.build(
                    conversation_id,
                    view=view,
                    ctx=ctx,
                    active_tool_names=active_tool_names,
                    tools_payload=tools_payload,
                    cwd=ctx.cwd,
                    turn_id=turn_id,
                )

            messages = built.messages
            # Hook: transform_context
            for _ext_name, hooks in view.hooks:
                if hooks.transform_context is not None:
                    messages = await hooks.transform_context(ctx, messages)

            provider_payload = {
                "model": settings.model.id,
                "messages": messages,
                "tools": tools_payload,
                "estimated_tokens": built.estimated_tokens,
                "payload_bytes": built.payload_bytes,
                "static_frame_hash": built.static_frame_hash,
            }
            # Hook: before_provider_call
            for _ext_name, hooks in view.hooks:
                if hooks.before_provider_call is not None:
                    await hooks.before_provider_call(ctx, provider_payload)

            conv = await store.get_conversation(conversation_id)
            if conv is None or conv.generation != fence.generation:
                raise asyncio.CancelledError("Stale execution fence generation")

            call_t0 = time.monotonic()
            response = await self._stream_with_watchdog(
                conversation_id=conversation_id,
                turn_id=turn_id,
                fence=fence,
                store=store,
                settings=settings,
                gateway=gateway,
                model=settings.model.id,
                messages=messages,
                tools=tools_payload,
                session_id=conv.provider_session_id,
            )
            call_duration_ms = (time.monotonic() - call_t0) * 1000.0

            turn_usage = turn_usage.add(response.usage)
            await self._update_usage_doc(store, conversation_id, response.usage, built.estimated_tokens)

            # Guard against length-truncated tool calls (pi-agent-core lesson)
            if response.truncated_tool_calls:
                await store.append_entry(
                    conversation_id,
                    kind="assistant",
                    turn_id=turn_id,
                    payload={
                        "content": response.content,
                        "thinking": response.thinking,
                        "tool_calls": [],
                        "finish_reason": response.finish_reason,
                        "truncated_tool_calls": True,
                    },
                    meta={"duration_ms": round(call_duration_ms, 2), "usage": response.usage.to_dict()},
                    model_visible=True,
                    publish_event_type="assistant_entry",
                )
                await store.append_entry(
                    conversation_id,
                    kind="user",
                    turn_id=turn_id,
                    payload={
                        "content": (
                            "[SYSTEM_ERROR: Your previous tool call JSON was truncated due to output "
                            "length limits and was NOT executed. Retry with smaller/concise arguments.]"
                        )
                    },
                    meta={"source": "truncated_tool_call_guard"},
                    model_visible=True,
                )
                continue

            # Persist assistant entry BEFORE tool execution
            assistant_payload: dict[str, Any] = {
                "content": response.content,
                "thinking": response.thinking,
                "tool_calls": [tc.to_dict() for tc in response.tool_calls],
                "finish_reason": response.finish_reason,
            }
            if response.provider_items:
                assistant_payload["provider_items"] = response.provider_items

            assistant_entry = await store.append_entry(
                conversation_id,
                kind="assistant",
                turn_id=turn_id,
                payload=assistant_payload,
                meta={
                    "duration_ms": round(call_duration_ms, 2),
                    "usage": response.usage.to_dict(),
                    "static_frame_hash": built.static_frame_hash,
                    "admission_repairs": built.admission_repairs,
                },
                model_visible=True,
                publish_event_type="assistant_entry",
            )
            final_entry_id = assistant_entry.entry_id

            # If model requested tool calls, execute them
            if response.tool_calls:
                if ctx.turn_tool_steps >= ctx.max_tool_steps:
                    # Safety guard if model ignored empty tool list via fallback text call
                    for tc in response.tool_calls:
                        await store.append_entry(
                            conversation_id,
                            kind="tool_result",
                            turn_id=turn_id,
                            parent_entry_id=assistant_entry.entry_id,
                            parent_tool_call_id=tc.parent_tool_call_id,
                            payload={
                                "tool_call_id": tc.call_id,
                                "tool_name": tc.name,
                                "model_output": (
                                    f"Turn tool budget exhausted ({ctx.max_tool_steps} steps). "
                                    "Please provide your final response now."
                                ),
                                "is_error": True,
                                "error_code": "TURN_TOOL_BUDGET_EXCEEDED",
                            },
                            meta={"duration_ms": 0.0},
                            model_visible=True,
                        )
                    continue

                suspended = await self._execute_and_commit_tool_calls(
                    ctx=ctx,
                    calls=response.tool_calls,
                    assistant_entry_id=assistant_entry.entry_id,
                    submission_id=submission_id,
                    stagnation=stagnation,
                    tool_runtime=tool_runtime,
                    approved_call_ids=set(),
                )
                if suspended:
                    return True
                continue

            # No tool calls: check if new steer arrived while model was streaming
            late_steers = await self._drain_steer_messages(store, conversation_id, turn_id)
            if late_steers:
                for s in late_steers:
                    if s.get("submission_id"):
                        steer_submissions.append(str(s["submission_id"]))
                continue

            # Hook: on_yield (allows extensions to ask the model to continue)
            should_continue = False
            if yield_retries < 2:
                for _ext_name, hooks in view.hooks:
                    if hooks.on_yield is None:
                        continue
                    dec: OnYieldDecision | None = await hooks.on_yield(ctx, response)
                    if dec is not None and dec.action == "continue":
                        yield_retries += 1
                        should_continue = True
                        if dec.inject_message:
                            await store.append_entry(
                                conversation_id,
                                kind="user",
                                turn_id=turn_id,
                                payload={"content": dec.inject_message},
                                meta={"source": "on_yield_hook", "reason": dec.reason},
                                model_visible=True,
                            )
                        break
            if should_continue:
                continue

            # Turn complete!
            break

        # Mark submissions done
        if submission_id:
            await store.update_submission(submission_id, status="done", result_entry_id=final_entry_id)
        for s_sub_id in steer_submissions:
            await store.update_submission(s_sub_id, status="done", result_entry_id=final_entry_id)

        turn_summary = {
            "conversation_id": conversation_id,
            "turn_id": turn_id,
            "final_entry_id": final_entry_id,
            "turn_tool_steps": ctx.turn_tool_steps,
            "duration_ms": round((time.monotonic() - turn_start_ts) * 1000.0, 2),
            "usage": turn_usage.to_dict(),
        }

        # Hook: finish_turn (async memory distillation & telemetry)
        for _ext_name, hooks in view.hooks:
            if hooks.finish_turn is not None:
                try:
                    await hooks.finish_turn(ctx, turn_summary)
                except Exception:
                    # Observer/post-turn hook failure must never crash completed turn.
                    pass

        store.event_bus.publish(
            RuntimeEvent(
                event_type="turn_done",
                conversation_id=conversation_id,
                turn_id=turn_id,
                payload=turn_summary,
            )
        )
        return False

    async def _execute_and_commit_tool_calls(
        self,
        *,
        ctx: TurnRuntimeContext,
        calls: list[ToolCall],
        assistant_entry_id: str | None,
        submission_id: str | None,
        stagnation: _StagnationTracker,
        tool_runtime: ToolRuntime,
        approved_call_ids: set[str],
    ) -> bool:
        """
        Execute tool calls, commit tool_result entries, enforce stagnation & budget,
        and suspend cleanly if a Durable Wait is triggered.
        Returns True if suspended.
        """
        # Filter stagnation-tripped duplicate calls before execution
        executable_calls: list[ToolCall] = []
        pre_blocked: dict[str, ExecutedToolCall] = {}

        for call in calls:
            if stagnation.is_blocked(call):
                await ctx.store.append_entry(
                    ctx.conversation_id,
                    kind="watchdog",
                    turn_id=ctx.turn_id,
                    parent_entry_id=assistant_entry_id,
                    parent_tool_call_id=call.call_id,
                    payload={
                        "event": "stagnation_blocked",
                        "tool_name": call.name,
                        "args_hash": call.args_hash(),
                    },
                    meta={"source": "stagnation_watchdog"},
                    model_visible=False,
                    publish_event_type="system_behavior",
                )
                from .types import ToolResult

                pre_blocked[call.call_id] = ExecutedToolCall(
                    call=call,
                    spec=None,
                    result=ToolResult(
                        model_output=(
                            f"[WATCHDOG STAGNATION BREAKER] Blocked repeated failing call to '{call.name}' "
                            "with identical arguments. Change your approach or report the blocker to the user."
                        ),
                        is_error=True,
                        error_code="STAGNATION_BLOCKED",
                    ),
                    duration_ms=0.0,
                )
            else:
                executable_calls.append(call)

        executed_list = (
            await tool_runtime.execute_batch(
                conversation_id=ctx.conversation_id,
                turn_id=ctx.turn_id,
                fence=ctx.fence,
                view=ctx.view,
                calls=executable_calls,
                approved_call_ids=approved_call_ids,
                extra_context=ctx.extra,
            )
            if executable_calls
            else []
        )
        executed_map = {item.call.call_id: item for item in executed_list}
        executed_map.update(pre_blocked)

        # Process in original call order
        for idx, call in enumerate(calls):
            item = executed_map.get(call.call_id)
            if item is None:
                # Was not reached because an earlier call triggered a Durable Wait
                break

            if item.wait_request is not None:
                # Suspend on Durable Wait!
                wait_payload = item.wait_request.to_dict()
                wait_payload["tool_arguments"] = call.arguments
                wait_rec = await ctx.store.create_wait(
                    ctx.conversation_id,
                    turn_id=ctx.turn_id,
                    tool_call_id=call.call_id,
                    kind=item.wait_request.kind,
                    payload=wait_payload,
                )
                remaining_calls = [c.to_dict() for c in calls[idx:]]
                live_doc = await ctx.store.get_document(ctx.conversation_id, "falco.live", default={})
                live_doc["pending_wait_resume"] = {
                    "wait_id": wait_rec.wait_id,
                    "turn_id": ctx.turn_id,
                    "submission_id": submission_id,
                    "assistant_entry_id": assistant_entry_id,
                    "remaining_calls": remaining_calls,
                    "approved_call_ids": sorted(approved_call_ids),
                    "turn_tool_steps": ctx.turn_tool_steps,
                    "max_tool_steps": ctx.max_tool_steps,
                }
                await ctx.store.put_document(ctx.conversation_id, "falco.live", live_doc)
                return True

            # Normal completed tool call
            ctx.turn_tool_steps += 1
            tripped = stagnation.record(
                call, is_error=item.result.is_error, error_code=item.result.error_code
            )
            model_output = item.result.model_output
            if tripped:
                await ctx.store.append_entry(
                    ctx.conversation_id,
                    kind="watchdog",
                    turn_id=ctx.turn_id,
                    parent_entry_id=assistant_entry_id,
                    parent_tool_call_id=call.call_id,
                    payload={
                        "event": "stagnation_tripped",
                        "tool_name": call.name,
                        "args_hash": call.args_hash(),
                        "error_code": item.result.error_code or "ERROR",
                        "repeats": stagnation.max_repeats,
                    },
                    meta={"source": "stagnation_watchdog"},
                    model_visible=False,
                    publish_event_type="system_behavior",
                )
                model_output += (
                    "\n[WATCHDOG WARNING: Identical failing tool call repeated "
                    f"{stagnation.max_repeats} times. Further identical attempts will be blocked.]"
                )

            await ctx.store.append_entry(
                ctx.conversation_id,
                kind="tool_result",
                turn_id=ctx.turn_id,
                parent_entry_id=assistant_entry_id,
                parent_tool_call_id=call.parent_tool_call_id,
                payload={
                    "tool_call_id": call.call_id,
                    "tool_name": call.name,
                    "model_output": model_output,
                    "structured_output": item.result.structured_output,
                    "ui_details": item.result.ui_details,
                    "is_error": item.result.is_error,
                    "error_code": item.result.error_code,
                    "blob_ref": item.result.blob_ref,
                },
                meta={
                    "duration_ms": round(item.duration_ms, 2),
                    "usage": item.result.usage.to_dict() if item.result.usage else None,
                },
                model_visible=True,
                publish_event_type="tool_result_entry",
            )

            # Check for handoff_note (reset anchor)
            if item.result.control and item.result.control.handoff_note:
                await ctx.store.append_entry(
                    ctx.conversation_id,
                    kind="reset",
                    turn_id=ctx.turn_id,
                    payload={"handoff_note": item.result.control.handoff_note},
                    meta={"source": f"tool:{call.name}"},
                    model_visible=True,
                )

        return False
