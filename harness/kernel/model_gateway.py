from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .types import ModelResponse, ModelStreamDelta, ToolCall, UsageDelta, new_id

_THINK_TAG_RE = re.compile(r"<(?:think|thinking)>(.*?)</(?:think|thinking)>", re.DOTALL | re.IGNORECASE)
_MINIMAX_CALL_RE = re.compile(
    r"<minimax:tool_call>\s*(.*?)\s*</minimax:tool_call>", re.DOTALL | re.IGNORECASE
)
_MINIMAX_INVOKE_RE = re.compile(
    r'<invoke\s+name="([^"]+)"\s*>(.*?)</invoke>', re.DOTALL | re.IGNORECASE
)
_MINIMAX_PARAM_RE = re.compile(
    r'<parameter\s+name="([^"]+)"\s*>(.*?)</parameter>', re.DOTALL | re.IGNORECASE
)


def extract_thinking_and_text(raw: str) -> tuple[str, str]:
    """Split <think>/<thinking> blocks out of visible assistant content."""
    if not raw:
        return "", ""
    thoughts: list[str] = []

    def _capture(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner:
            thoughts.append(inner)
        return ""

    cleaned = _THINK_TAG_RE.sub(_capture, raw).strip()
    return "\n\n".join(thoughts), cleaned


def coerce_fallback_tool_calls(
    text: str, valid_tool_names: set[str]
) -> tuple[str, list[ToolCall]]:
    """Parse MiniMax XML or bare JSON tool calls when a model emits text-based calls."""
    if not text or not valid_tool_names:
        return text, []

    calls: list[ToolCall] = []

    # 1. MiniMax XML format
    def _replace_minimax(match: re.Match[str]) -> str:
        body = match.group(1)
        matched_any = False
        for inv in _MINIMAX_INVOKE_RE.finditer(body):
            tname = inv.group(1).strip()
            if tname not in valid_tool_names:
                continue
            matched_any = True
            args: dict[str, Any] = {}
            for param in _MINIMAX_PARAM_RE.finditer(inv.group(2)):
                pname = param.group(1).strip()
                pval_raw = param.group(2).strip()
                try:
                    args[pname] = json.loads(pval_raw)
                except Exception:
                    args[pname] = pval_raw
            calls.append(
                ToolCall(
                    call_id=new_id("call"),
                    name=tname,
                    arguments=args,
                    raw_arguments=json.dumps(args, ensure_ascii=False),
                )
            )
        return "" if matched_any else match.group(0)

    cleaned = _MINIMAX_CALL_RE.sub(_replace_minimax, text).strip()
    if calls:
        return cleaned, calls

    # 2. Bare JSON object {"name": "...", "arguments": {...}}
    stripped = cleaned.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if (
                isinstance(obj, dict)
                and isinstance(obj.get("name"), str)
                and obj["name"] in valid_tool_names
                and isinstance(obj.get("arguments"), dict)
            ):
                calls.append(
                    ToolCall(
                        call_id=new_id("call"),
                        name=obj["name"],
                        arguments=obj["arguments"],
                        raw_arguments=json.dumps(obj["arguments"], ensure_ascii=False),
                    )
                )
                return "", calls
        except Exception:
            pass

    return cleaned, []


def normalize_openai_usage(usage_obj: Any) -> UsageDelta:
    if usage_obj is None:
        return UsageDelta()

    def _get(obj: Any, key: str, default: Any = 0) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    prompt_tokens = int(_get(usage_obj, "prompt_tokens", 0) or 0)
    completion_tokens = int(_get(usage_obj, "completion_tokens", 0) or 0)

    prompt_details = _get(usage_obj, "prompt_tokens_details", None)
    cached_tokens = int(_get(prompt_details, "cached_tokens", 0) or 0) if prompt_details else 0
    cache_write = int(_get(prompt_details, "cache_creation_tokens", 0) or 0) if prompt_details else 0

    completion_details = _get(usage_obj, "completion_tokens_details", None)
    reasoning_tokens = (
        int(_get(completion_details, "reasoning_tokens", 0) or 0) if completion_details else 0
    )

    input_uncached = max(0, prompt_tokens - cached_tokens - cache_write)
    return UsageDelta(
        input_uncached=input_uncached,
        input_cache_read=cached_tokens,
        input_cache_write=cache_write,
        output_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
    )


class ModelGateway(Protocol):
    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        session_id: str,
        cancel_event: asyncio.Event,
        on_delta: Callable[[ModelStreamDelta], Awaitable[None]],
    ) -> ModelResponse: ...

    async def complete_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


class AsyncOpenAIGateway:
    """Native OpenAI-compatible async streaming gateway (lazy-imports openai SDK)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        temperature: float = 0.0,
        request_timeout_s: float = 120.0,
        client: Any | None = None,
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key or "EMPTY"
        self.temperature = temperature
        self.request_timeout_s = request_timeout_s
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from openai import AsyncOpenAI  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "The 'openai' package is required for AsyncOpenAIGateway. "
                    "Install dependencies via `pip install -r requirements.txt`."
                ) from exc
            self._client = AsyncOpenAI(
                base_url=self.base_url,
                api_key=self.api_key,
                timeout=self.request_timeout_s,
            )
        return self._client

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        session_id: str,
        cancel_event: asyncio.Event,
        on_delta: Callable[[ModelStreamDelta], Awaitable[None]],
    ) -> ModelResponse:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
            "extra_headers": {"X-Falco-Session-Id": session_id},
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        valid_tool_names = {
            t["function"]["name"]
            for t in tools
            if isinstance(t, dict) and isinstance(t.get("function"), dict) and t["function"].get("name")
        }

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_buffers: dict[int, dict[str, str]] = {}
        finish_reason = "stop"
        usage = UsageDelta()

        stream = await client.chat.completions.create(**kwargs)
        try:
            async for chunk in stream:
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Stream cancelled by execution fence")

                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    usage = normalize_openai_usage(chunk_usage)
                    await on_delta(ModelStreamDelta(kind="usage", usage=usage))

                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = str(choice.finish_reason)

                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue

                reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if reasoning:
                    thinking_parts.append(str(reasoning))
                    await on_delta(ModelStreamDelta(kind="thinking", text=str(reasoning)))

                content = getattr(delta, "content", None)
                if content:
                    text_parts.append(str(content))
                    await on_delta(ModelStreamDelta(kind="text", text=str(content)))

                tc_deltas = getattr(delta, "tool_calls", None) or []
                for tc in tc_deltas:
                    idx = int(getattr(tc, "index", 0) or 0)
                    buf = tool_buffers.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    tc_id = getattr(tc, "id", None)
                    if tc_id:
                        buf["id"] = str(tc_id)
                    fn = getattr(tc, "function", None)
                    fn_name = getattr(fn, "name", None) if fn else None
                    fn_args = getattr(fn, "arguments", None) if fn else None
                    if fn_name:
                        buf["name"] += str(fn_name)
                    if fn_args:
                        buf["arguments"] += str(fn_args)
                    await on_delta(
                        ModelStreamDelta(
                            kind="tool_call_delta",
                            tool_call_index=idx,
                            tool_call_id=buf["id"] or None,
                            tool_name=buf["name"] or None,
                            arguments_delta=str(fn_args or ""),
                        )
                    )
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res

        raw_text = "".join(text_parts)
        tag_thinking, cleaned_text = extract_thinking_and_text(raw_text)
        all_thinking = "\n\n".join(p for p in ["".join(thinking_parts).strip(), tag_thinking] if p)

        parsed_calls: list[ToolCall] = []
        truncated = False
        for idx in sorted(tool_buffers.keys()):
            buf = tool_buffers[idx]
            raw_args = buf["arguments"].strip()
            call_id = buf["id"] or new_id("call")
            name = buf["name"].strip()
            if not name:
                truncated = True
                continue
            try:
                parsed_args = json.loads(raw_args) if raw_args else {}
                if not isinstance(parsed_args, dict):
                    raise ValueError("Tool arguments must be a JSON object")
            except Exception:
                if finish_reason == "length":
                    truncated = True
                    continue
                truncated = True
                continue
            parsed_calls.append(
                ToolCall(call_id=call_id, name=name, arguments=parsed_args, raw_arguments=raw_args)
            )

        if finish_reason == "length" and tool_buffers and (truncated or not parsed_calls):
            truncated = True
            parsed_calls = []

        if not parsed_calls and not truncated and cleaned_text:
            cleaned_text, coerced = coerce_fallback_tool_calls(cleaned_text, valid_tool_names)
            parsed_calls.extend(coerced)

        return ModelResponse(
            content=cleaned_text,
            thinking=all_thinking,
            tool_calls=parsed_calls,
            finish_reason=finish_reason,
            usage=usage,
            truncated_tool_calls=truncated,
        )

    async def complete_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.0,
        }
        if json_schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "falco_structured", "schema": json_schema},
            }
        else:
            kwargs["response_format"] = {"type": "json_object"}

        try:
            resp = await client.chat.completions.create(**kwargs)
        except Exception:
            # Fallback if provider does not support response_format
            kwargs.pop("response_format", None)
            resp = await client.chat.completions.create(**kwargs)

        raw_content = resp.choices[0].message.content or "{}"
        _, cleaned = extract_thinking_and_text(raw_content)
        text = cleaned.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2:
                text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:]).strip()
        return json.loads(text)


# ----------------------------------------------------------------------
# Deterministic FauxModelGateway for L0 / L1 / L2 Testing
# ----------------------------------------------------------------------


@dataclass
class FauxScriptedStep:
    content: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: UsageDelta = field(
        default_factory=lambda: UsageDelta(input_uncached=120, input_cache_read=80, output_tokens=32)
    )
    chunks: list[str] | None = None
    ttft_delay_s: float = 0.0
    chunk_delay_s: float = 0.0
    truncated_tool_calls: bool = False
    error: Exception | None = None


@dataclass
class RecordedModelRequest:
    model: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    session_id: str


class FauxModelGateway:
    """Deterministic zero-cost ModelGateway for automated L0/L1/L2 testing."""

    def __init__(
        self,
        steps: list[FauxScriptedStep] | None = None,
        *,
        json_responses: list[dict[str, Any]] | None = None,
        handler: Callable[[RecordedModelRequest, Callable[[ModelStreamDelta], Awaitable[None]], asyncio.Event], Awaitable[ModelResponse]] | None = None,
        json_handler: Callable[[list[dict[str, Any]]], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self._steps: list[FauxScriptedStep] = list(steps or [])
        self._json_responses: list[dict[str, Any]] = list(json_responses or [])
        self._handler = handler
        self._json_handler = json_handler
        self.requests: list[RecordedModelRequest] = []
        self.json_requests: list[dict[str, Any]] = []

    def push_step(self, step: FauxScriptedStep) -> None:
        self._steps.append(step)

    def push_json(self, obj: dict[str, Any]) -> None:
        self._json_responses.append(obj)

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        session_id: str,
        cancel_event: asyncio.Event,
        on_delta: Callable[[ModelStreamDelta], Awaitable[None]],
    ) -> ModelResponse:
        req = RecordedModelRequest(
            model=model,
            messages=json.loads(json.dumps(messages)),
            tools=json.loads(json.dumps(tools)),
            session_id=session_id,
        )
        self.requests.append(req)

        if self._handler is not None:
            return await self._handler(req, on_delta, cancel_event)

        if not self._steps:
            step = FauxScriptedStep(content="OK")
        else:
            step = self._steps.pop(0)

        if step.ttft_delay_s > 0:
            await self._cancellable_sleep(step.ttft_delay_s, cancel_event)

        if step.error is not None:
            raise step.error

        if step.thinking:
            await on_delta(ModelStreamDelta(kind="thinking", text=step.thinking))

        chunks = step.chunks if step.chunks is not None else ([step.content] if step.content else [])
        for idx, chunk in enumerate(chunks):
            if cancel_event.is_set():
                raise asyncio.CancelledError("Cancelled during faux stream")
            if idx > 0 and step.chunk_delay_s > 0:
                await self._cancellable_sleep(step.chunk_delay_s, cancel_event)
            await on_delta(ModelStreamDelta(kind="text", text=chunk))

        for idx, tc in enumerate(step.tool_calls):
            if cancel_event.is_set():
                raise asyncio.CancelledError("Cancelled during faux tool_calls")
            if step.chunk_delay_s > 0:
                await self._cancellable_sleep(step.chunk_delay_s, cancel_event)
            await on_delta(
                ModelStreamDelta(
                    kind="tool_call_delta",
                    tool_call_index=idx,
                    tool_call_id=tc.call_id,
                    tool_name=tc.name,
                    arguments_delta=json.dumps(tc.arguments, ensure_ascii=False),
                )
            )

        await on_delta(ModelStreamDelta(kind="usage", usage=step.usage))
        return ModelResponse(
            content=step.content,
            thinking=step.thinking,
            tool_calls=[] if step.truncated_tool_calls else list(step.tool_calls),
            finish_reason=step.finish_reason,
            usage=step.usage,
            truncated_tool_calls=step.truncated_tool_calls,
        )

    async def complete_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.json_requests.append(
            {
                "model": model,
                "messages": json.loads(json.dumps(messages)),
                "json_schema": json_schema,
            }
        )
        if self._json_handler is not None:
            return await self._json_handler(messages)
        if self._json_responses:
            return self._json_responses.pop(0)
        return {"summary": "Compacted summary of previous conversation."}

    @staticmethod
    async def _cancellable_sleep(seconds: float, cancel_event: asyncio.Event) -> None:
        if cancel_event.is_set():
            raise asyncio.CancelledError("Cancelled")
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
            raise asyncio.CancelledError("Cancelled")
        except asyncio.TimeoutError:
            return
