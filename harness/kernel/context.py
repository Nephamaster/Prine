from __future__ import annotations

import asyncio
import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Any

from ..config.settings import FalcoSettings
from ..tokenization import count_tokens
from .blobs import BlobStore
from .model_gateway import ModelGateway
from .registry import ScopedView
from .store import RuntimeStore
from .types import Entry, RuntimeEvent, canonical_json, sha256_json, sha256_text


@dataclass
class ContextBuildResult:
    messages: list[dict[str, Any]]
    static_frame: str
    static_frame_hash: str
    estimated_tokens: int
    payload_bytes: int
    admission_repairs: int = 0
    folded_tool_results: int = 0
    active_tools: list[str] = field(default_factory=list)


def _split_into_atomic_regions(entries: list[Entry]) -> list[list[Entry]]:
    """
    Partition model-visible entries into indivisible interaction regions.
    Invariant (Region-Boundary Compaction):
      An `assistant` entry containing `tool_calls` MUST remain in the exact same
      atomic region as ALL of its corresponding `tool_result` entries.
    """
    regions: list[list[Entry]] = []
    i = 0
    n = len(entries)
    while i < n:
        entry = entries[i]
        if entry.kind == "assistant" and entry.payload.get("tool_calls"):
            expected_ids = {
                str(tc.get("call_id") or tc.get("id") or "")
                for tc in entry.payload.get("tool_calls", [])
                if tc.get("call_id") or tc.get("id")
            }
            region = [entry]
            seen_ids: set[str] = set()
            j = i + 1
            while j < n:
                nxt = entries[j]
                if nxt.kind == "tool_result":
                    tcid = str(nxt.payload.get("tool_call_id") or "")
                    region.append(nxt)
                    if tcid:
                        seen_ids.add(tcid)
                    j += 1
                    if expected_ids and expected_ids.issubset(seen_ids):
                        break
                elif nxt.kind in ("system_delta",):
                    # Keep interleaved system_delta inside the active tool batch if unfinished
                    if expected_ids and not expected_ids.issubset(seen_ids):
                        region.append(nxt)
                        j += 1
                    else:
                        break
                else:
                    break
            regions.append(region)
            i = j
        else:
            regions.append([entry])
            i += 1
    return regions


def choose_compaction_boundary(
    entries: list[Entry], *, keep_recent_entries: int
) -> tuple[list[Entry], list[Entry], int | None]:
    """
    Split entries into (to_compact, to_keep, covers_until_seq) strictly on atomic region boundaries.
    Never splits an assistant(tool_calls) entry from its tool_result entries.
    """
    if not entries:
        return [], [], None
    regions = _split_into_atomic_regions(entries)
    if len(regions) <= 1:
        return [], list(entries), None

    kept_regions: list[list[Entry]] = []
    kept_count = 0
    split_idx = len(regions)
    for idx in range(len(regions) - 1, -1, -1):
        region = regions[idx]
        if kept_count >= keep_recent_entries and idx >= 0:
            break
        kept_regions.insert(0, region)
        kept_count += len(region)
        split_idx = idx

    compact_regions = regions[:split_idx]
    if not compact_regions:
        return [], list(entries), None

    to_compact = [e for r in compact_regions for e in r]
    to_keep = [e for r in kept_regions for e in r]
    covers_until_seq = to_compact[-1].seq
    return to_compact, to_keep, covers_until_seq


class ContextBuilder:
    """
    Cache-First 4-segment context constructor:
      1. Static Frame (deterministic, zero second-level timestamps)
      2. In-History positional `system_delta` (appended only when fingerprint changes)
      3. Bounded Transcript via RequestViewProjector + 2-step ProviderAdmission repair
      4. Minimal Volatile Tail (date-only YYYY-MM-DD, concise profile, remaining budget)
    """

    def __init__(
        self,
        settings: FalcoSettings,
        store: RuntimeStore,
        blobs: BlobStore,
    ) -> None:
        self.settings = settings
        self.store = store
        self.blobs = blobs

    def build_static_frame(self, view: ScopedView, ctx: Any) -> tuple[str, str]:
        parts: list[str] = []
        for section in view.static_sections():
            rendered = section.render(ctx).strip()
            if not rendered:
                continue
            if section.title:
                parts.append(f"## {section.title}\n{rendered}")
            else:
                parts.append(rendered)
        static_frame = "\n\n".join(parts).strip()
        return static_frame, sha256_text(static_frame)

    def build_volatile_tail(self, view: ScopedView, ctx: Any) -> str:
        # Date only (YYYY-MM-DD) — strictly NO second-level timestamps!
        today_str = dt.date.today().isoformat()
        parts: list[str] = [f"Current Date: {today_str}"]

        remaining_steps = getattr(ctx, "remaining_tool_steps", None)
        max_steps = getattr(ctx, "max_tool_steps", None)
        if remaining_steps is not None and max_steps is not None:
            parts.append(f"Tool Steps Remaining This Turn: {remaining_steps}/{max_steps}")

        for section in view.volatile_sections():
            rendered = section.render(ctx).strip()
            if rendered:
                if section.title:
                    parts.append(f"### {section.title}\n{rendered}")
                else:
                    parts.append(rendered)

        return "\n".join(parts).strip()

    async def maybe_append_system_delta(
        self,
        conversation_id: str,
        *,
        turn_id: str | None,
        static_frame_hash: str,
        active_tool_names: list[str],
        cwd: str,
    ) -> Entry | None:
        sorted_tools = sorted(active_tool_names)
        state = {
            "static_frame_hash": static_frame_hash,
            "active_tools": sorted_tools,
            "cwd": cwd,
        }
        fingerprint = sha256_json(state)
        agent_doc = await self.store.get_document(conversation_id, "falco.agent", default={})
        prev_fp = agent_doc.get("last_delta_fingerprint")

        if prev_fp is None:
            # Record initial baseline without polluting turn 1 transcript.
            agent_doc["last_delta_fingerprint"] = fingerprint
            agent_doc["last_delta_state"] = state
            await self.store.put_document(conversation_id, "falco.agent", agent_doc)
            return None

        if prev_fp == fingerprint:
            return None

        prev_state = agent_doc.get("last_delta_state") or {}
        changes: dict[str, Any] = {}
        if prev_state.get("cwd") != cwd:
            changes["cwd"] = {"from": prev_state.get("cwd"), "to": cwd}
        prev_tools = set(prev_state.get("active_tools") or [])
        curr_tools = set(sorted_tools)
        added = sorted(curr_tools - prev_tools)
        removed = sorted(prev_tools - curr_tools)
        if added or removed:
            changes["active_tools"] = {"added": added, "removed": removed}
        if prev_state.get("static_frame_hash") != static_frame_hash:
            changes["static_frame_hash"] = static_frame_hash

        agent_doc["last_delta_fingerprint"] = fingerprint
        agent_doc["last_delta_state"] = state
        await self.store.put_document(conversation_id, "falco.agent", agent_doc)

        return await self.store.append_entry(
            conversation_id,
            kind="system_delta",
            turn_id=turn_id,
            payload={"fingerprint": fingerprint, "changes": changes},
            meta={"source": "context_builder"},
            model_visible=True,
            publish_event_type="system_behavior",
        )

    async def load_effective_entries(self, conversation_id: str) -> tuple[Entry | None, list[Entry]]:
        """Load model-visible entries starting from latest compaction or reset anchor."""
        latest_anchor = await self.store.get_latest_entry(
            conversation_id, kinds=("compaction", "reset")
        )
        if latest_anchor is None:
            entries = await self.store.list_entries(
                conversation_id, after_seq=0, model_visible_only=True
            )
            return None, entries

        if latest_anchor.kind == "compaction":
            covers_until = int(latest_anchor.payload.get("covers_until_seq", latest_anchor.seq))
            after_entries = await self.store.list_entries(
                conversation_id, after_seq=covers_until, model_visible_only=True
            )
            # Filter out compaction markers themselves from tail list
            tail = [e for e in after_entries if e.kind != "compaction"]
            return latest_anchor, tail

        # reset anchor
        tail = await self.store.list_entries(
            conversation_id, after_seq=latest_anchor.seq, model_visible_only=True
        )
        return latest_anchor, tail

    def _entry_to_message(
        self,
        entry: Entry,
        *,
        fold_tool_output: bool = False,
        max_chars: int | None = None,
    ) -> dict[str, Any] | None:
        p = entry.payload
        if entry.kind == "user":
            content = str(p.get("content", ""))
            if max_chars and len(content) > max_chars:
                content = content[:max_chars] + "\n...[truncated for request budget]"
            return {"role": "user", "content": content}

        if entry.kind == "assistant":
            msg: dict[str, Any] = {
                "role": "assistant",
                "content": str(p.get("content", "") or ""),
            }
            provider_items = p.get("provider_items") or []
            if provider_items:
                msg["_falco_provider_items"] = provider_items
            tool_calls = p.get("tool_calls") or []
            if tool_calls:
                formatted_calls = []
                for tc in tool_calls:
                    args = tc.get("arguments", {})
                    args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                    formatted_calls.append(
                        {
                            "id": str(tc.get("call_id") or tc.get("id") or ""),
                            "type": "function",
                            "function": {
                                "name": str(tc.get("name") or ""),
                                "arguments": args_str,
                            },
                        }
                    )
                msg["tool_calls"] = formatted_calls
            return msg

        if entry.kind == "tool_result":
            tcid = str(p.get("tool_call_id") or "")
            tname = str(p.get("tool_name") or "")
            output = str(p.get("model_output", ""))
            blob_ref = p.get("blob_ref")

            if fold_tool_output:
                if blob_ref:
                    output = (
                        f"[Compacted tool_result from '{tname}'; full evidence stored at $ref:{blob_ref}. "
                        f"Use read_evidence(ref_id='{blob_ref}') to inspect.]"
                    )
                else:
                    # Offload on demand so evidence is never lost
                    ref = self.blobs.put_text(output, source=f"folded_tool:{tname}")
                    output = (
                        f"[Compacted tool_result from '{tname}'; original {len(output)} chars stored at "
                        f"$ref:{ref.ref_id}. Use read_evidence(ref_id='{ref.ref_id}') to inspect.]"
                    )
            elif max_chars and len(output) > max_chars:
                ref = self.blobs.put_text(output, source=f"budget_trimmed:{tname}")
                output = (
                    output[: max(200, max_chars - 160)]
                    + f"\n...[trimmed for request byte budget; full output at $ref:{ref.ref_id}]"
                )

            return {
                "role": "tool",
                "tool_call_id": tcid,
                "name": tname,
                "content": output,
            }

        if entry.kind == "system_delta":
            changes = p.get("changes", {})
            return {
                "role": "user",
                "content": f"[SYSTEM_DELTA]\n{json.dumps(changes, ensure_ascii=False, sort_keys=True)}",
            }

        return None

    async def build(
        self,
        conversation_id: str,
        *,
        view: ScopedView,
        ctx: Any,
        active_tool_names: list[str],
        tools_payload: list[dict[str, Any]],
        cwd: str,
        turn_id: str | None = None,
    ) -> ContextBuildResult:
        static_frame, static_hash = self.build_static_frame(view, ctx)
        await self.maybe_append_system_delta(
            conversation_id,
            turn_id=turn_id,
            static_frame_hash=static_hash,
            active_tool_names=active_tool_names,
            cwd=cwd,
        )

        anchor, entries = await self.load_effective_entries(conversation_id)
        volatile_tail = self.build_volatile_tail(view, ctx)

        max_bytes = self.settings.runtime.max_request_bytes
        soft_byte_limit = int(max_bytes * 0.75)

        # Protect the latest tool_result and any read_evidence tool_result from folding first.
        last_tool_result_seq: int | None = None
        for e in reversed(entries):
            if e.kind == "tool_result":
                last_tool_result_seq = e.seq
                break

        folded_seqs: set[int] = set()
        trim_chars: int | None = None
        admission_repairs = 0

        def _render_messages() -> list[dict[str, Any]]:
            msgs: list[dict[str, Any]] = [{"role": "system", "content": static_frame}]
            if anchor is not None:
                if anchor.kind == "compaction":
                    summary = str(anchor.payload.get("summary", ""))
                    anchors = anchor.payload.get("anchors") or []
                    anchor_txt = f"\nPreserved Anchors:\n" + "\n".join(f"- {a}" for a in anchors) if anchors else ""
                    msgs.append(
                        {
                            "role": "user",
                            "content": f"[COMPACTION_SUMMARY covers_until_seq={anchor.payload.get('covers_until_seq')}]\n{summary}{anchor_txt}",
                        }
                    )
                elif anchor.kind == "reset":
                    note = str(anchor.payload.get("handoff_note", ""))
                    if note:
                        msgs.append({"role": "user", "content": f"[SESSION_HANDOFF]\n{note}"})

            for entry in entries:
                rendered = self._entry_to_message(
                    entry,
                    fold_tool_output=(entry.seq in folded_seqs),
                    max_chars=trim_chars,
                )
                if rendered is not None:
                    msgs.append(rendered)

            if volatile_tail:
                msgs.append(
                    {
                        "role": "user",
                        "content": f"<runtime_context>\n{volatile_tail}\n</runtime_context>",
                        "_falco_volatile_tail": True,
                    }
                )
            return msgs

        def _measure_bytes(msgs: list[dict[str, Any]]) -> int:
            return len(canonical_json({"messages": msgs, "tools": tools_payload}).encode("utf-8"))

        messages = _render_messages()
        payload_bytes = _measure_bytes(messages)

        # Step 0: Soft projection — fold older bulky tool results oldest-first.
        if payload_bytes > soft_byte_limit:
            for e in entries:
                if e.kind != "tool_result":
                    continue
                if e.seq == last_tool_result_seq:
                    continue
                if e.payload.get("tool_name") == "read_evidence":
                    continue
                out_str = str(e.payload.get("model_output", ""))
                if len(out_str) > 400:
                    folded_seqs.add(e.seq)
                    messages = _render_messages()
                    payload_bytes = _measure_bytes(messages)
                    if payload_bytes <= soft_byte_limit:
                        break

        # ProviderAdmission: up to 2 progressive byte_target //= 2 repairs if still > max_bytes.
        byte_target = max_bytes
        while payload_bytes > max_bytes and admission_repairs < 2:
            admission_repairs += 1
            byte_target = max(1024, byte_target // 2)
            # First fold ALL tool_results (even last one if needed)
            for e in entries:
                if e.kind == "tool_result" and len(str(e.payload.get("model_output", ""))) > 200:
                    folded_seqs.add(e.seq)
            # Also apply progressive character budget to remaining large entries
            per_msg_budget = max(256, byte_target // max(1, len(entries) + 2))
            trim_chars = per_msg_budget
            messages = _render_messages()
            payload_bytes = _measure_bytes(messages)

        # Estimate tokens across messages
        est_tokens = sum(count_tokens(str(m.get("content", ""))) for m in messages)
        return ContextBuildResult(
            messages=messages,
            static_frame=static_frame,
            static_frame_hash=static_hash,
            estimated_tokens=est_tokens,
            payload_bytes=payload_bytes,
            admission_repairs=admission_repairs,
            folded_tool_results=len(folded_seqs),
            active_tools=list(active_tool_names),
        )


class CompactionManager:
    """
    Dual-threshold background + blocking Region-Boundary Compaction.
    Guarantees:
      - Never splits assistant(tool_calls) from its tool_results.
      - Runs LLM summarization outside any write lock.
      - Drops stale compaction results if a newer compaction or generation bump occurred.
    """

    def __init__(
        self,
        settings: FalcoSettings,
        store: RuntimeStore,
        gateway: ModelGateway,
    ) -> None:
        self.settings = settings
        self.store = store
        self.gateway = gateway
        self._tasks: dict[str, asyncio.Task[Entry | None]] = {}

    def estimate_entries_tokens(self, entries: list[Entry]) -> int:
        total = 0
        for e in entries:
            total += count_tokens(canonical_json(e.payload))
        return total

    def has_running_task(self, conversation_id: str) -> bool:
        task = self._tasks.get(conversation_id)
        return task is not None and not task.done()

    async def maybe_schedule_or_wait(
        self,
        conversation_id: str,
        *,
        view: ScopedView,
        ctx: Any,
        current_tokens: int,
    ) -> Entry | None:
        cfg = self.settings.runtime.compaction
        if not cfg.enabled:
            return None

        if current_tokens >= cfg.blocking_tokens:
            existing = self._tasks.get(conversation_id)
            if existing is not None and not existing.done():
                return await existing
            return await self.compact_now(conversation_id, view=view, ctx=ctx, reason="blocking_threshold")

        if current_tokens >= cfg.background_tokens and not self.has_running_task(conversation_id):
            task = asyncio.create_task(
                self.compact_now(conversation_id, view=view, ctx=ctx, reason="background_threshold")
            )
            self._tasks[conversation_id] = task
        return None

    async def wait_pending(self, conversation_id: str) -> Entry | None:
        task = self._tasks.get(conversation_id)
        if task is None:
            return None
        return await task

    async def compact_now(
        self,
        conversation_id: str,
        *,
        view: ScopedView,
        ctx: Any,
        reason: str = "manual",
        keep_recent_override: int | None = None,
    ) -> Entry | None:
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            return None
        start_gen = conv.generation

        latest_comp = await self.store.get_latest_entry(conversation_id, kinds=("compaction",))
        after_seq = int(latest_comp.payload.get("covers_until_seq", 0)) if latest_comp else 0
        all_visible = await self.store.list_entries(
            conversation_id, after_seq=after_seq, model_visible_only=True
        )
        candidates = [e for e in all_visible if e.kind not in ("compaction", "reset")]

        keep_recent = (
            keep_recent_override
            if keep_recent_override is not None
            else self.settings.runtime.compaction.keep_recent_entries
        )
        to_compact, _to_keep, covers_until_seq = choose_compaction_boundary(
            candidates, keep_recent_entries=keep_recent
        )
        if not to_compact or covers_until_seq is None:
            return None

        # Gather anchors from extensions via before_compact hook
        anchors: list[str] = []
        for _ext_name, hooks in view.hooks:
            if hooks.before_compact is not None:
                try:
                    ext_anchors = await hooks.before_compact(ctx, to_compact)
                    if ext_anchors:
                        anchors.extend(str(a) for a in ext_anchors if a)
                except Exception:
                    pass

        before_tokens = self.estimate_entries_tokens(to_compact)

        # Build concise transcript snippet for off-lock LLM summarization
        lines: list[str] = []
        for e in to_compact:
            if e.kind == "user":
                lines.append(f"USER: {str(e.payload.get('content', ''))[:1200]}")
            elif e.kind == "assistant":
                tcs = [tc.get("name") for tc in (e.payload.get("tool_calls") or [])]
                tc_note = f" [tools: {', '.join(str(x) for x in tcs)}]" if tcs else ""
                lines.append(f"ASSISTANT{tc_note}: {str(e.payload.get('content', ''))[:1200]}")
            elif e.kind == "tool_result":
                tname = e.payload.get("tool_name", "")
                out = str(e.payload.get("model_output", ""))[:600]
                ref = e.payload.get("blob_ref")
                ref_note = f" ($ref:{ref})" if ref else ""
                lines.append(f"TOOL({tname}){ref_note}: {out}")
            elif e.kind == "system_delta":
                lines.append(f"SYSTEM_DELTA: {json.dumps(e.payload.get('changes', {}), ensure_ascii=False)}")

        prev_summary = str(latest_comp.payload.get("summary", "")) if latest_comp else ""
        prompt = (
            "Summarize the conversation history below into a compact, factual handoff preserving "
            "goals, decisions, file paths, $ref IDs, constraints, and unresolved tasks. "
            'Return strict JSON: {"summary": "..."}.\n\n'
        )
        if prev_summary:
            prompt += f"Previous summary:\n{prev_summary}\n\n"
        prompt += "New history segment:\n" + "\n".join(lines)

        try:
            resp = await self.gateway.complete_json(
                model=self.settings.model.id,
                messages=[
                    {"role": "system", "content": "You produce concise, accurate conversation compactions in JSON."},
                    {"role": "user", "content": prompt},
                ],
            )
            summary_text = str(resp.get("summary") or "").strip()
        except Exception as exc:
            summary_text = f"[Fallback compaction summary ({exc.__class__.__name__})]\n" + "\n".join(lines[-6:])

        if not summary_text:
            summary_text = "\n".join(lines[-4:])

        # Stale check before commit!
        current_conv = await self.store.get_conversation(conversation_id)
        latest_after = await self.store.get_latest_entry(conversation_id, kinds=("compaction",))
        latest_covered = int(latest_after.payload.get("covers_until_seq", 0)) if latest_after else 0
        if current_conv is None or current_conv.generation != start_gen or latest_covered >= covers_until_seq:
            await self.store.append_entry(
                conversation_id,
                kind="watchdog",
                payload={
                    "event": "compaction_discarded_stale",
                    "target_covers_until_seq": covers_until_seq,
                    "latest_covered_seq": latest_covered,
                    "start_generation": start_gen,
                    "current_generation": current_conv.generation if current_conv else None,
                },
                meta={"source": "compaction_manager", "reason": reason},
                model_visible=False,
                publish_event_type="system_behavior",
            )
            return None

        after_tokens = count_tokens(summary_text)
        saved_tokens = max(0, before_tokens - after_tokens)
        entry = await self.store.append_entry(
            conversation_id,
            kind="compaction",
            payload={
                "covers_until_seq": covers_until_seq,
                "summary": summary_text,
                "anchors": anchors,
                "compacted_entry_count": len(to_compact),
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                "saved_tokens": saved_tokens,
                "reason": reason,
            },
            meta={"source": "compaction_manager", "saved_tokens": saved_tokens},
            model_visible=True,
            publish_event_type="compaction",
        )
        return entry
