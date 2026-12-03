from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

EntryKind = Literal[
    "user",
    "assistant",
    "tool_result",
    "system_delta",
    "compaction",
    "reset",
    "wait",
    "wait_resolution",
    "policy_decision",
    "memory_distill",
    "sandbox_event",
    "watchdog",
    "custom",
]

SYSTEM_BEHAVIOR_KINDS: frozenset[str] = frozenset(
    {
        "policy_decision",
        "memory_distill",
        "sandbox_event",
        "watchdog",
        "wait",
        "wait_resolution",
    }
)


def now_ts() -> float:
    return time.time()


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:16]
    return f"{prefix}_{raw}" if prefix else raw


def uuid7_str() -> str:
    """Generate a time-ordered RFC 9562 UUIDv7 string for provider cache affinity."""
    unix_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_a = int.from_bytes(os.urandom(2), "big") & 0x0FFF
    rand_b = int.from_bytes(os.urandom(8), "big") & 0x3FFFFFFFFFFFFFFF
    value = (unix_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    return str(uuid.UUID(int=value))


def canonical_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(data: Any) -> str:
    return sha256_text(canonical_json(data))


@dataclass(frozen=True)
class ExecutionFence:
    conversation_id: str
    turn_id: str
    generation: int
    cancel_event: asyncio.Event


@dataclass(frozen=True)
class UsageDelta:
    input_uncached: int = 0
    input_cache_read: int = 0
    input_cache_write: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    @property
    def total_input(self) -> int:
        return self.input_uncached + self.input_cache_read + self.input_cache_write

    @property
    def total_tokens(self) -> int:
        return self.total_input + self.output_tokens

    def to_dict(self) -> dict[str, int]:
        return {
            "input_uncached": self.input_uncached,
            "input_cache_read": self.input_cache_read,
            "input_cache_write": self.input_cache_write,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "UsageDelta":
        if not data:
            return cls()
        return cls(
            input_uncached=int(data.get("input_uncached", 0)),
            input_cache_read=int(data.get("input_cache_read", 0)),
            input_cache_write=int(data.get("input_cache_write", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            reasoning_tokens=int(data.get("reasoning_tokens", 0)),
        )

    def add(self, other: "UsageDelta") -> "UsageDelta":
        return UsageDelta(
            input_uncached=self.input_uncached + other.input_uncached,
            input_cache_read=self.input_cache_read + other.input_cache_read,
            input_cache_write=self.input_cache_write + other.input_cache_write,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )


@dataclass(frozen=True)
class ToolSpec:
    name: str
    category: Literal["search", "action", "delegate"]
    description: str
    parameters_schema: dict[str, Any]
    structured_output_schema: dict[str, Any] | None = None
    risk_level: Literal["low", "medium", "high"] = "low"
    replay: Literal["safe", "none"] = "safe"
    execution_mode: Literal["parallel", "sequential"] = "parallel"
    deferred: bool = False
    callers: tuple[Literal["model", "tool"], ...] = ("model", "tool")
    source: str = "builtin"
    schema_hash: str = ""

    def compute_schema_hash(self) -> str:
        if self.schema_hash:
            return self.schema_hash
        return sha256_json(
            {
                "name": self.name,
                "description": self.description,
                "parameters_schema": self.parameters_schema,
            }
        )

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            },
        }


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""
    parent_tool_call_id: str | None = None

    def args_hash(self) -> str:
        return sha256_json(self.arguments)

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "name": self.name,
            "arguments": self.arguments,
            "parent_tool_call_id": self.parent_tool_call_id,
        }


@dataclass(frozen=True)
class WaitRequest:
    kind: Literal["approval", "clarification", "external_reconcile"]
    tool_name: str
    question: str
    payload: dict[str, Any]
    payload_hash: str
    options: tuple[str, ...] = ()
    context: str = ""
    allow_session_grant: bool = False
    grant_scope: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "tool_name": self.tool_name,
            "question": self.question,
            "payload": self.payload,
            "payload_hash": self.payload_hash,
            "options": list(self.options),
            "context": self.context,
            "allow_session_grant": self.allow_session_grant,
            "grant_scope": self.grant_scope,
        }


@dataclass(frozen=True)
class WaitResolution:
    decision: Literal["approve", "deny", "answer", "cancel"]
    session_grant: bool = False
    answer: str | None = None
    comment: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "session_grant": self.session_grant,
            "answer": self.answer,
            "comment": self.comment,
        }


@dataclass
class ToolControl:
    suspend_wait: WaitRequest | None = None
    terminate_turn: bool = False
    activate_tools: tuple[str, ...] = ()
    handoff_note: str | None = None


@dataclass
class ToolResult:
    model_output: str
    structured_output: dict[str, Any] | None = None
    ui_details: dict[str, Any] | None = None
    is_error: bool = False
    error_code: str | None = None
    blob_ref: str | None = None
    control: ToolControl | None = None
    usage: UsageDelta | None = None


@dataclass(frozen=True)
class ModelStreamDelta:
    kind: Literal["text", "thinking", "tool_call_delta", "usage"]
    text: str = ""
    tool_call_index: int | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    arguments_delta: str = ""
    usage: UsageDelta | None = None


@dataclass
class ModelResponse:
    content: str
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: UsageDelta = field(default_factory=UsageDelta)
    raw_meta: dict[str, Any] = field(default_factory=dict)
    truncated_tool_calls: bool = False
    provider_items: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Entry:
    seq: int
    entry_id: str
    conversation_id: str
    turn_id: str | None
    parent_entry_id: str | None
    parent_tool_call_id: str | None
    kind: EntryKind
    payload: dict[str, Any]
    meta: dict[str, Any]
    model_visible: bool
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "entry_id": self.entry_id,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "parent_entry_id": self.parent_entry_id,
            "parent_tool_call_id": self.parent_tool_call_id,
            "kind": self.kind,
            "payload": self.payload,
            "meta": self.meta,
            "model_visible": self.model_visible,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ConversationRecord:
    conversation_id: str
    parent_id: str | None
    owner_task_id: str | None
    title: str
    status: str
    generation: int
    provider_session_id: str
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "parent_id": self.parent_id,
            "owner_task_id": self.owner_task_id,
            "title": self.title,
            "status": self.status,
            "generation": self.generation,
            "provider_session_id": self.provider_session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class SubmissionRecord:
    submission_id: str
    conversation_id: str
    request_id: str
    request_hash: str
    mode: Literal["steer", "follow_up", "reject"]
    status: str
    result_entry_id: str | None
    error_message: str | None
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "submission_id": self.submission_id,
            "conversation_id": self.conversation_id,
            "request_id": self.request_id,
            "request_hash": self.request_hash,
            "mode": self.mode,
            "status": self.status,
            "result_entry_id": self.result_entry_id,
            "error_message": self.error_message,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class WaitRecord:
    wait_id: str
    conversation_id: str
    turn_id: str
    tool_call_id: str | None
    kind: str
    status: str
    payload: dict[str, Any]
    resolution: dict[str, Any] | None
    created_at: float
    resolved_at: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "wait_id": self.wait_id,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "tool_call_id": self.tool_call_id,
            "kind": self.kind,
            "status": self.status,
            "payload": self.payload,
            "resolution": self.resolution,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
        }


@dataclass(frozen=True)
class ExternalOperationRecord:
    operation_id: str
    conversation_id: str
    turn_id: str
    tool_call_id: str
    tool_name: str
    request_hash: str
    wait_id: str | None
    status: str
    receipt: dict[str, Any] | None
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "request_hash": self.request_hash,
            "wait_id": self.wait_id,
            "status": self.status,
            "receipt": self.receipt,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class RuntimeEvent:
    event_type: str
    conversation_id: str
    payload: dict[str, Any]
    turn_id: str | None = None
    seq: int | None = None
    created_at: float = field(default_factory=now_ts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "seq": self.seq,
            "payload": self.payload,
            "created_at": self.created_at,
        }
