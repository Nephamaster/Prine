from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from ..config.settings import PrineSettings
from .blobs import BlobStore
from .registry import BeforeToolDecision, ExtensionScope, RegisteredTool, ScopedView
from .store import RuntimeStore
from .types import (
    ExecutionFence,
    RuntimeEvent,
    ToolCall,
    ToolControl,
    ToolResult,
    ToolSpec,
    WaitRequest,
)


@dataclass
class ToolExecutionContext:
    conversation_id: str
    turn_id: str
    fence: ExecutionFence
    store: RuntimeStore
    blobs: BlobStore
    settings: PrineSettings
    view: ScopedView
    call: ToolCall
    spec: ToolSpec
    nesting_depth: int = 0
    parent_tool_call_id: str | None = None
    approved_call_ids: set[str] = field(default_factory=set)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutedToolCall:
    call: ToolCall
    spec: ToolSpec | None
    result: ToolResult
    duration_ms: float
    wait_request: WaitRequest | None = None


class ToolRuntime:
    """
    Three-channel tool execution engine:
      - Parallel read / sequential write batch scheduling
      - Automatic `$ref:<short_id>` parameter dereferencing (conversation-scoped)
      - Automatic blob offloading when model_output > tool_output_inline_chars
      - Built-in `read_evidence` and `tool_search` tools
      - Nested `parent_tool_call_id` propagation with depth & concurrency guardrails
    """

    def __init__(
        self,
        settings: PrineSettings,
        store: RuntimeStore,
        blobs: BlobStore,
    ) -> None:
        self.settings = settings
        self.store = store
        self.blobs = blobs
        self._nested_sem = asyncio.Semaphore(settings.runtime.max_nested_tool_concurrency)

    def register_builtin_tools(self, scope: ExtensionScope) -> None:
        scope.register_tool(
            ToolSpec(
                name="read_evidence",
                category="search",
                description=(
                    "Read a paginated slice of an offloaded blob evidence object by its ref_id "
                    "(e.g. 'ref_3f9a1c2b3d4e' or '$ref:ref_3f9a1c2b3d4e') without re-running the original tool."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "ref_id": {"type": "string", "description": "Blob reference ID (ref_... or $ref:ref_...)"},
                        "offset": {"type": "integer", "default": 0, "minimum": 0},
                        "limit": {"type": "integer", "default": 6000, "minimum": 1, "maximum": 50000},
                    },
                    "required": ["ref_id"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                deferred=False,
                source="builtin",
            ),
            self._handle_read_evidence,
        )

        scope.register_tool(
            ToolSpec(
                name="tool_search",
                category="search",
                description=(
                    "Search deferred/extended tools (such as MCP or optional tools) by keyword and "
                    "activate matching tools for the remainder of this conversation."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Keyword or tool name substring to match"},
                        "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30},
                    },
                    "required": ["query"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                deferred=False,
                source="builtin",
            ),
            self._handle_tool_search,
        )

    async def register_blob_for_conversation(
        self, conversation_id: str, ref_id: str, sha256: str, *, source: str
    ) -> None:
        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            refs = dict(doc.get("refs") or {})
            refs[ref_id] = {"sha256": sha256, "source": source}
            doc["refs"] = refs
            return doc

        await self.store.update_document(conversation_id, "prine.blobs", _mutate, default={"refs": {}})

    async def resolve_conversation_blob_sha(self, conversation_id: str, ref_id: str) -> str | None:
        cleaned = ref_id.strip()
        if cleaned.startswith("$ref:"):
            cleaned = cleaned[len("$ref:") :]
        doc = await self.store.get_document(conversation_id, "prine.blobs", default={"refs": {}})
        refs = doc.get("refs") or {}
        entry = refs.get(cleaned)
        if isinstance(entry, dict) and entry.get("sha256"):
            return str(entry["sha256"])
        return None

    async def _handle_read_evidence(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        ref_id = str(args.get("ref_id", "")).strip()
        offset = int(args.get("offset", 0) or 0)
        limit = int(args.get("limit", 6000) or 6000)

        sha = await self.resolve_conversation_blob_sha(ctx.conversation_id, ref_id)
        if sha is None:
            return ToolResult(
                model_output=f"Evidence reference '{ref_id}' not found in this conversation.",
                is_error=True,
                error_code="BLOB_NOT_FOUND",
            )
        try:
            sl = self.blobs.read_slice(sha, offset=offset, limit=limit)
        except FileNotFoundError:
            return ToolResult(
                model_output=f"Backing blob for '{ref_id}' is missing.",
                is_error=True,
                error_code="BLOB_MISSING",
            )

        header = (
            f"[Evidence {sl.ref_id} | chars {sl.offset}..{sl.offset + len(sl.content)} "
            f"of {sl.total_chars} | has_more={sl.has_more}]\n"
        )
        return ToolResult(
            model_output=header + sl.content,
            structured_output={
                "ref_id": sl.ref_id,
                "offset": sl.offset,
                "limit": sl.limit,
                "returned_chars": len(sl.content),
                "total_chars": sl.total_chars,
                "has_more": sl.has_more,
            },
            ui_details={"ref_id": sl.ref_id, "offset": sl.offset, "total_chars": sl.total_chars},
        )

    async def _handle_tool_search(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query", "")).strip().lower()
        limit = max(1, min(int(args.get("limit", 8) or 8), 30))
        tokens = [t for t in query.split() if t]

        matches: list[tuple[int, RegisteredTool]] = []
        for rt in ctx.view.list_tools(include_deferred=True):
            if not rt.spec.deferred:
                continue
            hay = f"{rt.spec.name} {rt.spec.description} {rt.spec.source}".lower()
            score = 0
            if not tokens:
                score = 1
            else:
                for tok in tokens:
                    if tok in rt.spec.name.lower():
                        score += 3
                    elif tok in hay:
                        score += 1
            if score > 0:
                matches.append((score, rt))

        matches.sort(key=lambda item: (-item[0], item[1].spec.name))
        selected = [rt for _, rt in matches[:limit]]
        activated = tuple(rt.spec.name for rt in selected)

        if not selected:
            return ToolResult(
                model_output=f"No deferred tools matched query '{query}'.",
                structured_output={"query": query, "activated": []},
            )

        # Persist activated tools in prine.agent so activation survives Compaction & restarts
        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            existing = set(doc.get("active_tools") or [])
            existing.update(activated)
            doc["active_tools"] = sorted(existing)
            return doc

        await self.store.update_document(ctx.conversation_id, "prine.agent", _mutate, default={})

        lines = [f"Activated {len(selected)} deferred tool(s):"]
        for rt in selected:
            lines.append(f"- {rt.spec.name} ({rt.spec.source}, risk={rt.spec.risk_level}): {rt.spec.description}")

        return ToolResult(
            model_output="\n".join(lines),
            structured_output={
                "query": query,
                "activated": list(activated),
            },
            control=ToolControl(activate_tools=activated),
        )

    async def _dereference_args(
        self, conversation_id: str, args: dict[str, Any], *, max_bytes: int
    ) -> tuple[dict[str, Any], list[str], str | None]:
        """Replace exact '$ref:<short_id>' values or 'content_ref' with conversation-owned blob text."""
        resolved_refs: list[str] = []

        async def _walk(value: Any) -> Any:
            if isinstance(value, str) and value.startswith("$ref:"):
                ref_id = value[len("$ref:") :].strip()
                sha = await self.resolve_conversation_blob_sha(conversation_id, ref_id)
                if sha is None:
                    raise PermissionError(
                        f"Blob reference '$ref:{ref_id}' does not belong to this conversation or does not exist"
                    )
                raw = self.blobs.get_bytes(sha)
                if len(raw) > max_bytes:
                    raise ValueError(
                        f"Blob '$ref:{ref_id}' ({len(raw)} bytes) exceeds max dereference limit ({max_bytes} bytes)"
                    )
                resolved_refs.append(ref_id)
                return raw.decode("utf-8", errors="replace")
            if isinstance(value, dict):
                out: dict[str, Any] = {}
                for k, v in value.items():
                    if k == "content_ref":
                        if isinstance(v, str) and v.strip():
                            ref_token = v.strip()
                            if not ref_token.startswith("$ref:"):
                                ref_token = f"$ref:{ref_token}"
                            out["content"] = await _walk(ref_token)
                        # Ignore empty/null optional content_ref (common with strict JSON schemas)
                    else:
                        out[k] = await _walk(v)
                return out
            if isinstance(value, list):
                return [await _walk(item) for item in value]
            return value

        try:
            new_args = await _walk(args)
            return new_args, resolved_refs, None
        except PermissionError as exc:
            return args, resolved_refs, f"REF_ACCESS_DENIED:{exc}"
        except ValueError as exc:
            return args, resolved_refs, f"REF_TOO_LARGE:{exc}"

    async def _maybe_offload_output(
        self, conversation_id: str, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        # Do not offload read_evidence slices (avoid recursive pointer traps)
        if call.name == "read_evidence":
            return result
        limit = self.settings.runtime.tool_output_inline_chars
        if result.blob_ref is None and len(result.model_output) > limit:
            blob_ref = self.blobs.put_text(result.model_output, source=f"tool:{call.name}")
            await self.register_blob_for_conversation(
                conversation_id, blob_ref.ref_id, blob_ref.sha256, source=f"tool:{call.name}"
            )
            head_len = max(500, min(limit // 2, 2000))
            tail_len = max(200, min(limit // 6, 600))
            preview = (
                f"{result.model_output[:head_len]}\n\n"
                f"... [Output truncated: total {len(result.model_output)} chars offloaded to $ref:{blob_ref.ref_id}. "
                f"Call read_evidence(ref_id='{blob_ref.ref_id}', offset=0, limit=6000) to inspect, "
                f"or pass '$ref:{blob_ref.ref_id}' directly to downstream tools.] ...\n\n"
                f"{result.model_output[-tail_len:]}"
            )
            result.model_output = preview
            result.blob_ref = blob_ref.ref_id
            if result.ui_details is None:
                result.ui_details = {}
            result.ui_details["offloaded_ref_id"] = blob_ref.ref_id
            result.ui_details["offloaded_size_bytes"] = blob_ref.size_bytes
        return result

    async def execute_one(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        fence: ExecutionFence,
        view: ScopedView,
        call: ToolCall,
        nesting_depth: int = 0,
        approved_call_ids: set[str] | None = None,
        extra_context: dict[str, Any] | None = None,
    ) -> ExecutedToolCall:
        t0 = time.monotonic()

        if nesting_depth > self.settings.runtime.max_nested_tool_depth:
            return ExecutedToolCall(
                call=call,
                spec=None,
                result=ToolResult(
                    model_output=(
                        f"Nested tool call depth exceeded max limit "
                        f"({self.settings.runtime.max_nested_tool_depth})."
                    ),
                    is_error=True,
                    error_code="MAX_NESTING_DEPTH",
                ),
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )

        reg = view.get_tool(call.name)
        if reg is None:
            return ExecutedToolCall(
                call=call,
                spec=None,
                result=ToolResult(
                    model_output=f"Unknown or unavailable tool '{call.name}'.",
                    is_error=True,
                    error_code="UNKNOWN_TOOL",
                ),
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )

        spec = reg.spec
        if nesting_depth > 0 and "tool" not in spec.callers:
            return ExecutedToolCall(
                call=call,
                spec=spec,
                result=ToolResult(
                    model_output=f"Tool '{call.name}' cannot be invoked as a nested subcall.",
                    is_error=True,
                    error_code="CALLER_NOT_ALLOWED",
                ),
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )

        # Automatic $ref:<short_id> dereferencing before before_tool hooks & handler
        max_deref_bytes = max(self.settings.runtime.max_request_bytes, self.settings.governance.tool_write_max_tokens * 4)
        deref_args, resolved_refs, deref_err = await self._dereference_args(
            conversation_id, call.arguments, max_bytes=max_deref_bytes
        )
        if deref_err is not None:
            code, _, detail = deref_err.partition(":")
            return ExecutedToolCall(
                call=call,
                spec=spec,
                result=ToolResult(model_output=detail, is_error=True, error_code=code),
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )

        effective_call = ToolCall(
            call_id=call.call_id,
            name=call.name,
            arguments=deref_args,
            raw_arguments=call.raw_arguments,
            parent_tool_call_id=call.parent_tool_call_id,
        )

        ctx = ToolExecutionContext(
            conversation_id=conversation_id,
            turn_id=turn_id,
            fence=fence,
            store=self.store,
            blobs=self.blobs,
            settings=self.settings,
            view=view,
            call=effective_call,
            spec=spec,
            nesting_depth=nesting_depth,
            parent_tool_call_id=call.parent_tool_call_id,
            approved_call_ids=set(approved_call_ids or set()),
            extra=dict(extra_context or {}),
        )
        if resolved_refs:
            ctx.extra["dereferenced_refs"] = resolved_refs

        # Run before_tool hooks
        for _ext_name, hooks in view.hooks:
            if hooks.before_tool is None:
                continue
            decision: BeforeToolDecision | None = await hooks.before_tool(ctx, effective_call, spec)
            if decision is None or decision.action == "allow":
                continue
            if decision.action == "modify" and decision.modified_arguments is not None:
                effective_call = ToolCall(
                    call_id=effective_call.call_id,
                    name=effective_call.name,
                    arguments=decision.modified_arguments,
                    raw_arguments=effective_call.raw_arguments,
                    parent_tool_call_id=effective_call.parent_tool_call_id,
                )
                ctx.call = effective_call
            elif decision.action == "block":
                return ExecutedToolCall(
                    call=effective_call,
                    spec=spec,
                    result=ToolResult(
                        model_output=decision.reason or f"Tool '{spec.name}' blocked by policy.",
                        is_error=True,
                        error_code=decision.error_code or "POLICY_BLOCKED",
                    ),
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                )
            elif decision.action == "wait" and decision.wait_request is not None:
                return ExecutedToolCall(
                    call=effective_call,
                    spec=spec,
                    result=ToolResult(
                        model_output=decision.wait_request.question,
                        control=ToolControl(suspend_wait=decision.wait_request),
                    ),
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    wait_request=decision.wait_request,
                )

        # Publish tool_start event
        self.store.event_bus.publish(
            RuntimeEvent(
                event_type="tool_start",
                conversation_id=conversation_id,
                turn_id=turn_id,
                payload={
                    "tool_call_id": effective_call.call_id,
                    "parent_tool_call_id": effective_call.parent_tool_call_id,
                    "tool_name": effective_call.name,
                    "arguments_preview": {
                        k: (v[:120] + "..." if isinstance(v, str) and len(v) > 120 else v)
                        for k, v in effective_call.arguments.items()
                    },
                },
            )
        )

        # Execute tool handler (bounded semaphore for nested calls)
        try:
            if nesting_depth > 0:
                async with self._nested_sem:
                    result = await reg.handler(ctx, effective_call.arguments)
            else:
                result = await reg.handler(ctx, effective_call.arguments)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = ToolResult(
                model_output=f"Tool '{effective_call.name}' raised {exc.__class__.__name__}: {exc}",
                is_error=True,
                error_code="TOOL_EXCEPTION",
            )

        # Check if tool itself requested Durable Wait
        wait_req = result.control.suspend_wait if result.control else None

        # Offload large output before after_tool hooks
        if wait_req is None:
            result = await self._maybe_offload_output(conversation_id, effective_call, result)

        # Run after_tool hooks
        for _ext_name, hooks in view.hooks:
            if hooks.after_tool is None:
                continue
            updated = await hooks.after_tool(ctx, effective_call, spec, result)
            if updated is not None:
                result = updated

        duration_ms = (time.monotonic() - t0) * 1000.0
        self.store.event_bus.publish(
            RuntimeEvent(
                event_type="tool_end",
                conversation_id=conversation_id,
                turn_id=turn_id,
                payload={
                    "tool_call_id": effective_call.call_id,
                    "parent_tool_call_id": effective_call.parent_tool_call_id,
                    "tool_name": effective_call.name,
                    "is_error": result.is_error,
                    "error_code": result.error_code,
                    "blob_ref": result.blob_ref,
                    "duration_ms": round(duration_ms, 2),
                    "ui_details": result.ui_details,
                },
            )
        )
        return ExecutedToolCall(
            call=effective_call,
            spec=spec,
            result=result,
            duration_ms=duration_ms,
            wait_request=wait_req,
        )

    async def execute_batch(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        fence: ExecutionFence,
        view: ScopedView,
        calls: list[ToolCall],
        approved_call_ids: set[str] | None = None,
        extra_context: dict[str, Any] | None = None,
    ) -> list[ExecutedToolCall]:
        """
        Execute a batch of tool calls preserving order:
        consecutive `parallel` calls run concurrently via asyncio.gather;
        any `sequential` call (or unknown tool) runs sequentially in order.
        Stops immediately if a call triggers a Durable Wait.
        """
        results: list[ExecutedToolCall] = []
        i = 0
        n = len(calls)
        while i < n:
            if fence.cancel_event.is_set():
                raise asyncio.CancelledError("Execution cancelled between tool calls")

            reg = view.get_tool(calls[i].name)
            is_parallel = reg is not None and reg.spec.execution_mode == "parallel"

            if is_parallel:
                group: list[ToolCall] = []
                while i < n:
                    r_next = view.get_tool(calls[i].name)
                    if r_next is not None and r_next.spec.execution_mode == "parallel":
                        group.append(calls[i])
                        i += 1
                    else:
                        break
                group_results = await asyncio.gather(
                    *(
                        self.execute_one(
                            conversation_id=conversation_id,
                            turn_id=turn_id,
                            fence=fence,
                            view=view,
                            call=c,
                            approved_call_ids=approved_call_ids,
                            extra_context=extra_context,
                        )
                        for c in group
                    )
                )
                results.extend(group_results)
                if any(r.wait_request is not None for r in group_results):
                    break
            else:
                res = await self.execute_one(
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    fence=fence,
                    view=view,
                    call=calls[i],
                    approved_call_ids=approved_call_ids,
                    extra_context=extra_context,
                )
                results.append(res)
                i += 1
                if res.wait_request is not None:
                    break
        return results
