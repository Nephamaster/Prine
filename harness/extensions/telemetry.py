from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from ..kernel.registry import ExtensionHooks, ExtensionScope
from ..kernel.types import RuntimeEvent

# Strict allowlist of metadata keys permitted in telemetry.ndjson (NO content, NO args, NO secrets!)
ALLOWED_TELEMETRY_KEYS: frozenset[str] = frozenset(
    {
        "ts",
        "event_type",
        "conversation_id",
        "turn_id",
        "seq",
        "tool_name",
        "duration_ms",
        "is_error",
        "error_code",
        "sandbox_mode",
        "input_uncached",
        "input_cache_read",
        "input_cache_write",
        "output_tokens",
        "reasoning_tokens",
        "kv_cache_hit_ratio",
        "estimated_tokens",
        "payload_bytes",
        "turn_tool_steps",
        "memory_llm_calls",
        "dropped_count",
    }
)


def sanitize_telemetry_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Filter record strictly to ALLOWED_TELEMETRY_KEYS and primitive JSON values."""
    clean: dict[str, Any] = {}
    for k, v in raw.items():
        if k not in ALLOWED_TELEMETRY_KEYS:
            continue
        if isinstance(v, (str, int, float, bool)) or v is None:
            # Cap string length defensively so accidental large payloads cannot leak
            if isinstance(v, str) and len(v) > 128:
                clean[k] = v[:128]
            else:
                clean[k] = v
    return clean


class TelemetryExtension:
    """
    Non-blocking allowlisted metadata telemetry writer (.prine/telemetry.ndjson).
    Guarantees:
      - Zero message text, tool arguments, or secrets written to disk.
      - Bounded async queue; overflow increments dropped_count without blocking loop.
      - I/O errors are completely isolated and never disrupt the runtime.
    """

    name = "telemetry"

    def __init__(self, ndjson_path: Path, *, max_queue_size: int = 256) -> None:
        self.ndjson_path = Path(ndjson_path)
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=max_queue_size)
        self._worker_task: asyncio.Task[None] | None = None
        self.dropped_count = 0
        self.write_errors = 0
        self.written_count = 0

    async def setup(self, scope: ExtensionScope) -> None:
        self._worker_task = asyncio.create_task(self._writer_loop())
        scope.add_event_listener(self._on_event)
        scope.register_hooks(
            ExtensionHooks(
                before_provider_call=self._on_before_provider_call,
                finish_turn=self._on_finish_turn,
            )
        )
        scope.on_dispose(self._shutdown)

    def _enqueue(self, record: dict[str, Any]) -> None:
        safe = sanitize_telemetry_record(
            {
                "ts": round(time.time(), 3),
                "dropped_count": self.dropped_count,
                **record,
            }
        )
        try:
            self._queue.put_nowait(safe)
        except asyncio.QueueFull:
            self.dropped_count += 1

    def _on_event(self, event: RuntimeEvent) -> None:
        p = event.payload or {}
        if event.event_type == "tool_end":
            self._enqueue(
                {
                    "event_type": "tool_end",
                    "conversation_id": event.conversation_id,
                    "turn_id": event.turn_id,
                    "tool_name": p.get("tool_name"),
                    "duration_ms": p.get("duration_ms"),
                    "is_error": p.get("is_error"),
                    "error_code": p.get("error_code"),
                    "sandbox_mode": (p.get("ui_details") or {}).get("sandbox_mode")
                    if isinstance(p.get("ui_details"), dict)
                    else None,
                }
            )
        elif event.event_type == "usage_update":
            total = p.get("total") if isinstance(p.get("total"), dict) else {}
            self._enqueue(
                {
                    "event_type": "usage_update",
                    "conversation_id": event.conversation_id,
                    "input_uncached": total.get("input_uncached", 0),
                    "input_cache_read": total.get("input_cache_read", 0),
                    "input_cache_write": total.get("input_cache_write", 0),
                    "output_tokens": total.get("output_tokens", 0),
                    "reasoning_tokens": total.get("reasoning_tokens", 0),
                    "kv_cache_hit_ratio": p.get("kv_cache_hit_ratio", 0.0),
                }
            )
        elif event.event_type in ("error", "compaction", "wait_created", "wait_resolved"):
            self._enqueue(
                {
                    "event_type": event.event_type,
                    "conversation_id": event.conversation_id,
                    "turn_id": event.turn_id,
                    "seq": event.seq,
                    "error_code": p.get("error_code"),
                }
            )

    async def _on_before_provider_call(self, ctx: Any, payload: dict[str, Any]) -> None:
        self._enqueue(
            {
                "event_type": "provider_call",
                "conversation_id": ctx.conversation_id,
                "turn_id": ctx.turn_id,
                "estimated_tokens": payload.get("estimated_tokens"),
                "payload_bytes": payload.get("payload_bytes"),
            }
        )

    async def _on_finish_turn(self, ctx: Any, turn_summary: dict[str, Any]) -> None:
        usage = turn_summary.get("usage") or {}
        total_in = (
            int(usage.get("input_uncached", 0))
            + int(usage.get("input_cache_read", 0))
            + int(usage.get("input_cache_write", 0))
        )
        hit_ratio = (
            round(int(usage.get("input_cache_read", 0)) / total_in, 4) if total_in > 0 else 0.0
        )
        self._enqueue(
            {
                "event_type": "turn_done",
                "conversation_id": turn_summary.get("conversation_id"),
                "turn_id": turn_summary.get("turn_id"),
                "duration_ms": turn_summary.get("duration_ms"),
                "turn_tool_steps": turn_summary.get("turn_tool_steps"),
                "input_uncached": usage.get("input_uncached", 0),
                "input_cache_read": usage.get("input_cache_read", 0),
                "input_cache_write": usage.get("input_cache_write", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "reasoning_tokens": usage.get("reasoning_tokens", 0),
                "kv_cache_hit_ratio": hit_ratio,
            }
        )

    def _write_line_sync(self, line: str) -> None:
        self.ndjson_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ndjson_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    async def _writer_loop(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            try:
                line = json.dumps(item, ensure_ascii=False, sort_keys=True)
                await asyncio.to_thread(self._write_line_sync, line)
                self.written_count += 1
            except Exception:
                self.write_errors += 1
            finally:
                self._queue.task_done()

    async def flush(self, timeout_s: float = 2.0) -> None:
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout_s)
        except asyncio.TimeoutError:
            pass

    async def _shutdown(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            try:
                await asyncio.wait_for(self._queue.put(None), timeout=1.0)
                await asyncio.wait_for(self._worker_task, timeout=2.0)
            except Exception:
                self._worker_task.cancel()
            self._worker_task = None
