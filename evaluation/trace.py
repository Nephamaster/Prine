from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolTrace:
    name: str
    tool_call_id: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    output_preview: str = ""
    success: bool = True
    error_code: str | None = None
    duration_ms: float | None = None


@dataclass
class EvalTrace:
    case_id: str
    thread_id: str
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    tool_calls: list[ToolTrace] = field(default_factory=list)
    system_events: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def latency_ms(self) -> int:
        end = self.finished_at if self.finished_at is not None else time.time()
        return int((end - self.started_at) * 1000)

    def finish(self) -> None:
        self.finished_at = time.time()

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "thread_id": self.thread_id,
            "latency_ms": self.latency_ms,
            "tool_call_count": len(self.tool_calls),
            "tool_calls": [
                {
                    "name": item.name,
                    "tool_call_id": item.tool_call_id,
                    "args": item.args,
                    "output_preview": item.output_preview,
                    "success": item.success,
                    "error_code": item.error_code,
                    "duration_ms": item.duration_ms,
                }
                for item in self.tool_calls
            ],
            "system_events": list(self.system_events),
            "errors": list(self.errors),
        }


def extract_trace_from_trajectory(
    entries: list[dict[str, Any]]
) -> tuple[list[ToolTrace], list[dict[str, Any]]]:
    """Extract structured tool traces and system behavior records from PrineHarness.get_trajectory()."""
    calls_by_id: dict[str, ToolTrace] = {}
    ordered: list[ToolTrace] = []
    system_events: list[dict[str, Any]] = []

    for entry in entries:
        kind = entry.get("kind")
        payload = entry.get("payload") or {}
        meta = entry.get("meta") or {}

        if not entry.get("model_visible", True):
            system_events.append(
                {"seq": entry.get("seq"), "kind": kind, "payload": payload, "meta": meta}
            )
            continue

        if kind == "assistant":
            for tc in payload.get("tool_calls") or []:
                cid = str(tc.get("call_id") or tc.get("id") or "")
                item = ToolTrace(
                    name=str(tc.get("name", "")),
                    tool_call_id=cid,
                    args=tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {},
                )
                calls_by_id[cid] = item
                ordered.append(item)
        elif kind == "tool_result":
            cid = str(payload.get("tool_call_id") or "")
            item = calls_by_id.get(cid)
            if item is None:
                item = ToolTrace(name=str(payload.get("tool_name") or ""), tool_call_id=cid)
                ordered.append(item)
            item.output_preview = str(payload.get("model_output") or "")[:500]
            item.success = not bool(payload.get("is_error", False))
            item.error_code = payload.get("error_code")
            if isinstance(meta.get("duration_ms"), (int, float)):
                item.duration_ms = float(meta["duration_ms"])

    return ordered, system_events
