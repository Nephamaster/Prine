from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..config.settings import ModelApiFormat, ModelConfig, normalize_model_api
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
_REASONING_MODEL_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6")


def _is_reasoning_model(model_id: str) -> bool:
    low = (model_id or "").strip().lower()
    return any(low.startswith(p) for p in _REASONING_MODEL_PREFIXES)


def _strip_json_fences(raw_text: str) -> str:
    _, cleaned = extract_thinking_and_text(raw_text)
    text = cleaned.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2:
            text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:]).strip()
    return text


def _is_volatile_tail_message(msg: dict[str, Any]) -> bool:
    if msg.get("_falco_volatile_tail"):
        return True
    content = str(msg.get("content", "") or "").strip()
    return (
        msg.get("role") == "user"
        and content.startswith("<runtime_context>")
        and content.endswith("</runtime_context>")
    )


def _extract_volatile_tail_text(msg: dict[str, Any]) -> str:
    content = str(msg.get("content", "") or "").strip()
    if content.startswith("<runtime_context>") and content.endswith("</runtime_context>"):
        return content[len("<runtime_context>") : -len("</runtime_context>")].strip()
    return content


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


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def normalize_openai_usage(usage_obj: Any) -> UsageDelta:
    """Normalize Chat Completions usage (`prompt_tokens`/`completion_tokens`)."""
    if usage_obj is None:
        return UsageDelta()

    prompt_tokens = int(_get_field(usage_obj, "prompt_tokens", 0) or 0)
    completion_tokens = int(_get_field(usage_obj, "completion_tokens", 0) or 0)

    prompt_details = _get_field(usage_obj, "prompt_tokens_details", None)
    cached_tokens = int(_get_field(prompt_details, "cached_tokens", 0) or 0) if prompt_details else 0
    cache_write = int(_get_field(prompt_details, "cache_creation_tokens", 0) or 0) if prompt_details else 0

    completion_details = _get_field(usage_obj, "completion_tokens_details", None)
    reasoning_tokens = (
        int(_get_field(completion_details, "reasoning_tokens", 0) or 0) if completion_details else 0
    )

    input_uncached = max(0, prompt_tokens - cached_tokens - cache_write)
    return UsageDelta(
        input_uncached=input_uncached,
        input_cache_read=cached_tokens,
        input_cache_write=cache_write,
        output_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
    )


def normalize_responses_usage(usage_obj: Any) -> UsageDelta:
    """Normalize OpenAI Responses API usage (`input_tokens`/`output_tokens`)."""
    if usage_obj is None:
        return UsageDelta()

    input_tokens = int(_get_field(usage_obj, "input_tokens", 0) or 0)
    output_tokens = int(_get_field(usage_obj, "output_tokens", 0) or 0)

    in_details = _get_field(usage_obj, "input_tokens_details", None)
    cached_tokens = int(_get_field(in_details, "cached_tokens", 0) or 0) if in_details else 0

    out_details = _get_field(usage_obj, "output_tokens_details", None)
    reasoning_tokens = int(_get_field(out_details, "reasoning_tokens", 0) or 0) if out_details else 0

    input_uncached = max(0, input_tokens - cached_tokens)
    return UsageDelta(
        input_uncached=input_uncached,
        input_cache_read=cached_tokens,
        input_cache_write=0,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
    )


def normalize_anthropic_usage(usage_obj: Any) -> UsageDelta:
    """Normalize Anthropic Messages API usage (`input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`)."""
    if usage_obj is None:
        return UsageDelta()
    return UsageDelta(
        input_uncached=int(_get_field(usage_obj, "input_tokens", 0) or 0),
        input_cache_read=int(_get_field(usage_obj, "cache_read_input_tokens", 0) or 0),
        input_cache_write=int(_get_field(usage_obj, "cache_creation_input_tokens", 0) or 0),
        output_tokens=int(_get_field(usage_obj, "output_tokens", 0) or 0),
        reasoning_tokens=0,
    )


def _sanitize_chat_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip internal Falco metadata keys before sending to Chat Completions endpoints."""
    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        cleaned.append({k: v for k, v in msg.items() if not k.startswith("_falco_")})
    return cleaned


def messages_to_responses_payload(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str | None, list[dict[str, Any]]]:
    """
    Convert canonical Falco 4-segment messages + tools to OpenAI Responses API (/v1/responses) format:
      - Segment 1 (Static Frame `messages[0]`) -> `input[0]` with `role: "developer"` (eligible for GPT-6.2 Prompt Cache!)
      - Segment 4 (Volatile Tail `<runtime_context>`) -> top-level `instructions` (appended after input, never pollutes cache)
      - Assistant `_falco_provider_items` (encrypted reasoning blocks) -> emitted verbatim before assistant text/tool calls
      - `assistant.tool_calls` -> `{"type": "function_call", "call_id", "name", "arguments"}`
      - `role: "tool"` -> `{"type": "function_call_output", "call_id", "output"}`
      - Tools flattened to `{"type": "function", "name", "description", "parameters"}`
    """
    input_items: list[dict[str, Any]] = []
    instructions: str | None = None

    for idx, msg in enumerate(messages):
        role = str(msg.get("role", "user"))
        content = str(msg.get("content", "") or "")

        # Segment 1: Static Frame -> developer message at input[0] for GPT-6.2 Prompt Caching
        if idx == 0 and role in ("system", "developer"):
            if content:
                input_items.append({"role": "developer", "content": content})
            continue

        # Segment 4: Volatile Tail -> top-level instructions (GPT-6.2 appends after input, uncached)
        if idx == len(messages) - 1 and _is_volatile_tail_message(msg):
            tail_text = _extract_volatile_tail_text(msg)
            if tail_text:
                instructions = tail_text
            continue

        if role in ("system", "developer"):
            if content:
                input_items.append({"role": "developer", "content": content})
        elif role == "user":
            input_items.append({"role": "user", "content": content})
        elif role == "assistant":
            # Replay opaque reasoning items verbatim so GPT-6.2 preserves chain-of-thought statelessly
            provider_items = msg.get("_falco_provider_items") or []
            for pitem in provider_items:
                if isinstance(pitem, dict) and pitem.get("type") == "reasoning":
                    input_items.append(dict(pitem))

            if content:
                input_items.append({"role": "assistant", "content": content})

            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                call_id = str(tc.get("id") or tc.get("call_id") or "")
                name = str(fn.get("name") or tc.get("name") or "")
                raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", "{}")
                args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
                if call_id and name:
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": call_id,
                            "name": name,
                            "arguments": args_str,
                        }
                    )
        elif role == "tool":
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": content,
                }
            )

    flat_tools: list[dict[str, Any]] = []
    for t in tools:
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            flat_tools.append(
                {
                    "type": "function",
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                }
            )
        elif t.get("type") == "function" and t.get("name"):
            flat_tools.append(dict(t))

    return input_items, instructions, flat_tools


def messages_to_anthropic_payload(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    enable_prompt_cache: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Convert canonical Falco 4-segment messages + tools to Anthropic Messages API (/v1/messages):
      - Segment 1 (Static Frame) -> `system` array with `cache_control: {"type": "ephemeral"}`
      - Tool definitions -> Anthropic `{"name", "description", "input_schema"}` (last tool marked cacheable)
      - Adjacent same-role messages merged to satisfy Anthropic strict user/assistant alternation
      - `role: "tool"` converted to `tool_result` blocks inside `role: "user"`
      - `assistant._falco_provider_items` (`thinking` blocks with `signature`) preserved at start of assistant content
    """
    system_blocks: list[dict[str, Any]] = []
    conv_messages: list[dict[str, Any]] = []

    def _append_msg(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if conv_messages and conv_messages[-1]["role"] == role:
            conv_messages[-1]["content"].extend(blocks)
        else:
            conv_messages.append({"role": role, "content": list(blocks)})

    for idx, msg in enumerate(messages):
        role = str(msg.get("role", "user"))
        content = str(msg.get("content", "") or "")

        if idx == 0 and role in ("system", "developer"):
            if content:
                block: dict[str, Any] = {"type": "text", "text": content}
                if enable_prompt_cache:
                    block["cache_control"] = {"type": "ephemeral"}
                system_blocks.append(block)
            continue

        if role in ("system", "developer"):
            if content:
                _append_msg("user", [{"type": "text", "text": f"[SYSTEM]\n{content}"}])
        elif role == "user":
            if content:
                _append_msg("user", [{"type": "text", "text": content}])
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            for pitem in msg.get("_falco_provider_items") or []:
                if isinstance(pitem, dict) and pitem.get("type") in ("thinking", "redacted_thinking"):
                    blocks.append(dict(pitem))
            if content:
                blocks.append({"type": "text", "text": content})
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                call_id = str(tc.get("id") or tc.get("call_id") or "")
                name = str(fn.get("name") or tc.get("name") or "")
                raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", {})
                if isinstance(raw_args, str):
                    try:
                        parsed_input = json.loads(raw_args) if raw_args.strip() else {}
                    except Exception:
                        parsed_input = {}
                elif isinstance(raw_args, dict):
                    parsed_input = raw_args
                else:
                    parsed_input = {}
                if call_id and name:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": name,
                            "input": parsed_input,
                        }
                    )
            _append_msg("assistant", blocks)
        elif role == "tool":
            _append_msg(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": str(msg.get("tool_call_id") or ""),
                        "content": content,
                    }
                ],
            )

    # Anthropic requires conversation to begin with a user message
    if not conv_messages or conv_messages[0]["role"] != "user":
        conv_messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "Continue."}]})

    anthropic_tools: list[dict[str, Any]] = []
    for t in tools:
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            anthropic_tools.append(
                {
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
                }
            )
        elif t.get("name") and "input_schema" in t:
            anthropic_tools.append(dict(t))

    if enable_prompt_cache and anthropic_tools:
        anthropic_tools[-1] = {
            **anthropic_tools[-1],
            "cache_control": {"type": "ephemeral"},
        }

    return system_blocks, conv_messages, anthropic_tools


# ----------------------------------------------------------------------
# ModelGateway Protocol
# ----------------------------------------------------------------------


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


# ----------------------------------------------------------------------
# 1. OpenAI-Compatible Chat Completions Gateway (/v1/chat/completions)
# ----------------------------------------------------------------------


class AsyncOpenAIChatGateway:
    """OpenAI-compatible /v1/chat/completions async streaming gateway (vLLM, SGLang, Ollama, DeepSeek, MiniMax, etc.)."""

    api_format: ModelApiFormat = "openai_compatible"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        temperature: float | None = 0.0,
        max_output_tokens: int | None = None,
        reasoning_effort: str | None = None,
        request_timeout_s: float = 120.0,
        client: Any | None = None,
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key or "EMPTY"
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.reasoning_effort = reasoning_effort
        self.request_timeout_s = request_timeout_s
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from openai import AsyncOpenAI  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "The 'openai' package is required for OpenAI gateways. "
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
            "messages": _sanitize_chat_messages(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
            "extra_headers": {"X-Falco-Session-Id": session_id},
        }
        if self.temperature is not None and not _is_reasoning_model(model):
            kwargs["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            kwargs["max_tokens"] = self.max_output_tokens
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort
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
            "messages": _sanitize_chat_messages(messages),
        }
        if not _is_reasoning_model(model):
            kwargs["temperature"] = 0.0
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
            kwargs.pop("response_format", None)
            kwargs.pop("temperature", None)
            resp = await client.chat.completions.create(**kwargs)

        raw_content = resp.choices[0].message.content or "{}"
        return json.loads(_strip_json_fences(raw_content))


# Backward-compatible alias
AsyncOpenAIGateway = AsyncOpenAIChatGateway


# ----------------------------------------------------------------------
# 2. OpenAI Official Responses API Gateway (/v1/responses, GPT-6.2 / GPT-5 / o3 / o4)
# ----------------------------------------------------------------------


def _serialize_provider_item(item: Any) -> dict[str, Any] | None:
    """Convert SDK response output item (e.g. reasoning w/ encrypted_content) into plain dict."""
    if isinstance(item, dict):
        return dict(item)
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        try:
            return dict(dump(exclude_none=True))
        except TypeError:
            return dict(dump())
    return None


class OpenAIResponsesGateway:
    """
    Native OpenAI Responses API (/v1/responses) gateway for GPT-6.2+, GPT-5+, and o-series models:
      - Static Frame -> input[0] (`role: "developer"`) for GPT-6.2 Prompt Cache eligibility
      - Volatile Tail -> top-level `instructions` (appended after input, never pollutes cache)
      - Stateless `store=False` + `include=["reasoning.encrypted_content"]` with verbatim `provider_items` replay
      - Native `prompt_cache_key=session_id`, `reasoning.effort/summary`, semantic streaming, flat tools
    """

    api_format: ModelApiFormat = "openai_responses"

    def __init__(
        self,
        *,
        base_url: str = "https://api.openai.com/v1",
        api_key: str = "",
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        reasoning_effort: str | None = None,
        reasoning_summary: str | None = "auto",
        request_timeout_s: float = 120.0,
        client: Any | None = None,
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key or "EMPTY"
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.reasoning_effort = reasoning_effort
        self.reasoning_summary = reasoning_summary
        self.request_timeout_s = request_timeout_s
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from openai import AsyncOpenAI  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "The 'openai' package is required for OpenAIResponsesGateway. "
                    "Install dependencies via `pip install -r requirements.txt`."
                ) from exc
            self._client = AsyncOpenAI(
                base_url=self.base_url,
                api_key=self.api_key,
                timeout=self.request_timeout_s,
            )
        return self._client

    def build_stream_kwargs(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        session_id: str,
    ) -> dict[str, Any]:
        input_items, instructions, flat_tools = messages_to_responses_payload(messages, tools)
        kwargs: dict[str, Any] = {
            "model": model,
            "input": input_items,
            "stream": True,
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "prompt_cache_key": session_id,
        }
        if instructions:
            kwargs["instructions"] = instructions
        if flat_tools:
            kwargs["tools"] = flat_tools
            kwargs["tool_choice"] = "auto"
        if self.temperature is not None and not _is_reasoning_model(model):
            kwargs["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            kwargs["max_output_tokens"] = self.max_output_tokens
        reasoning_cfg: dict[str, Any] = {}
        if self.reasoning_effort:
            reasoning_cfg["effort"] = self.reasoning_effort
        if self.reasoning_summary and _is_reasoning_model(model):
            reasoning_cfg["summary"] = self.reasoning_summary
        if reasoning_cfg:
            kwargs["reasoning"] = reasoning_cfg
        return kwargs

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
        kwargs = self.build_stream_kwargs(
            model=model, messages=messages, tools=tools, session_id=session_id
        )

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        # Map item_id (or output_index) -> {call_id, name, arguments}
        fc_buffers: dict[str, dict[str, str]] = {}
        fc_order: list[str] = []
        provider_items: list[dict[str, Any]] = []
        completed_response: Any = None
        finish_reason = "stop"
        usage = UsageDelta()

        stream = await client.responses.create(**kwargs)
        try:
            async for event in stream:
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Responses stream cancelled by execution fence")

                etype = str(_get_field(event, "type", "") or "")

                if etype == "response.output_text.delta":
                    delta_txt = str(_get_field(event, "delta", "") or "")
                    if delta_txt:
                        text_parts.append(delta_txt)
                        await on_delta(ModelStreamDelta(kind="text", text=delta_txt))

                elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                    delta_th = str(_get_field(event, "delta", "") or "")
                    if delta_th:
                        thinking_parts.append(delta_th)
                        await on_delta(ModelStreamDelta(kind="thinking", text=delta_th))

                elif etype == "response.output_item.added":
                    item = _get_field(event, "item", None)
                    if item is not None and _get_field(item, "type") == "function_call":
                        key = str(_get_field(item, "id") or _get_field(item, "call_id") or new_id("fc"))
                        call_id = str(_get_field(item, "call_id") or key)
                        name = str(_get_field(item, "name") or "")
                        fc_buffers[key] = {"call_id": call_id, "name": name, "arguments": ""}
                        if key not in fc_order:
                            fc_order.append(key)

                elif etype == "response.function_call_arguments.delta":
                    key = str(_get_field(event, "item_id") or _get_field(event, "output_index") or "0")
                    delta_args = str(_get_field(event, "delta", "") or "")
                    buf = fc_buffers.setdefault(key, {"call_id": new_id("call"), "name": "", "arguments": ""})
                    if key not in fc_order:
                        fc_order.append(key)
                    buf["arguments"] += delta_args
                    await on_delta(
                        ModelStreamDelta(
                            kind="tool_call_delta",
                            tool_call_index=fc_order.index(key),
                            tool_call_id=buf["call_id"],
                            tool_name=buf["name"] or None,
                            arguments_delta=delta_args,
                        )
                    )

                elif etype == "response.output_item.done":
                    item = _get_field(event, "item", None)
                    if item is None:
                        continue
                    itype = _get_field(item, "type")
                    if itype == "function_call":
                        key = str(_get_field(item, "id") or _get_field(item, "call_id") or "")
                        if key:
                            buf = fc_buffers.setdefault(key, {"call_id": "", "name": "", "arguments": ""})
                            if key not in fc_order:
                                fc_order.append(key)
                            buf["call_id"] = str(_get_field(item, "call_id") or buf["call_id"] or new_id("call"))
                            buf["name"] = str(_get_field(item, "name") or buf["name"])
                            done_args = _get_field(item, "arguments")
                            if done_args is not None:
                                buf["arguments"] = str(done_args)
                    elif itype == "reasoning":
                        ser = _serialize_provider_item(item)
                        if ser is not None:
                            provider_items.append(ser)

                elif etype in ("response.completed", "response.incomplete"):
                    completed_response = _get_field(event, "response", None)
                    if etype == "response.incomplete":
                        inc = _get_field(completed_response, "incomplete_details", None)
                        reason = str(_get_field(inc, "reason", "length") or "length")
                        finish_reason = "length" if "token" in reason or reason == "length" else reason
                    resp_usage = _get_field(completed_response, "usage", None)
                    if resp_usage is not None:
                        usage = normalize_responses_usage(resp_usage)
                        await on_delta(ModelStreamDelta(kind="usage", usage=usage))
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res

        # Reconcile authoritative items from completed_response.output when available
        if completed_response is not None:
            out_items = _get_field(completed_response, "output", None) or []
            seen_reasoning = bool(provider_items)
            for item in out_items:
                itype = _get_field(item, "type")
                if itype == "reasoning" and not seen_reasoning:
                    ser = _serialize_provider_item(item)
                    if ser is not None:
                        provider_items.append(ser)
                elif itype == "function_call" and not fc_order:
                    key = str(_get_field(item, "id") or _get_field(item, "call_id") or new_id("fc"))
                    fc_order.append(key)
                    fc_buffers[key] = {
                        "call_id": str(_get_field(item, "call_id") or new_id("call")),
                        "name": str(_get_field(item, "name") or ""),
                        "arguments": str(_get_field(item, "arguments") or "{}"),
                    }

        parsed_calls: list[ToolCall] = []
        truncated = False
        for key in fc_order:
            buf = fc_buffers[key]
            name = buf["name"].strip()
            raw_args = buf["arguments"].strip()
            if not name:
                truncated = True
                continue
            try:
                parsed_args = json.loads(raw_args) if raw_args else {}
                if not isinstance(parsed_args, dict):
                    raise ValueError("Tool arguments must be JSON object")
            except Exception:
                truncated = True
                continue
            parsed_calls.append(
                ToolCall(
                    call_id=buf["call_id"] or new_id("call"),
                    name=name,
                    arguments=parsed_args,
                    raw_arguments=raw_args,
                )
            )

        if finish_reason == "length" and fc_order and (truncated or not parsed_calls):
            truncated = True
            parsed_calls = []

        return ModelResponse(
            content="".join(text_parts).strip(),
            thinking="".join(thinking_parts).strip(),
            tool_calls=parsed_calls,
            finish_reason=finish_reason,
            usage=usage,
            truncated_tool_calls=truncated,
            provider_items=provider_items,
        )

    async def complete_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._get_client()
        input_items, instructions, _ = messages_to_responses_payload(messages, [])
        kwargs: dict[str, Any] = {
            "model": model,
            "input": input_items,
            "store": False,
        }
        if instructions:
            kwargs["instructions"] = instructions
        if json_schema is not None:
            kwargs["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "falco_structured",
                    "schema": json_schema,
                }
            }
        else:
            kwargs["text"] = {"format": {"type": "json_object"}}

        try:
            resp = await client.responses.create(**kwargs)
        except Exception:
            kwargs.pop("text", None)
            resp = await client.responses.create(**kwargs)

        raw_text = str(_get_field(resp, "output_text", "") or "")
        if not raw_text:
            # Extract from output items if output_text property not present
            parts: list[str] = []
            for item in _get_field(resp, "output", None) or []:
                for content_block in _get_field(item, "content", None) or []:
                    txt = _get_field(content_block, "text", None)
                    if txt:
                        parts.append(str(txt))
            raw_text = "".join(parts) or "{}"
        return json.loads(_strip_json_fences(raw_text))


# ----------------------------------------------------------------------
# 3. Anthropic Messages API Gateway (/v1/messages, Claude 4.x / Anthropic-compatible)
# ----------------------------------------------------------------------


class AnthropicMessagesGateway:
    """
    Native Anthropic Messages API (/v1/messages) async streaming gateway over httpx:
      - Zero extra SDK dependency beyond `httpx`
      - Automatic Prompt Caching breakpoints (`cache_control: {"type": "ephemeral"}`) on Static Frame & last tool
      - Strict user/assistant alternation + merged `tool_result` blocks
      - Extended Thinking (`thinking` + `signature`) preserved in `provider_items`
      - Exact normalization of `cache_read_input_tokens` & `cache_creation_input_tokens`
    """

    api_format: ModelApiFormat = "anthropic"

    def __init__(
        self,
        *,
        base_url: str = "https://api.anthropic.com",
        api_key: str = "",
        anthropic_version: str = "2023-06-01",
        temperature: float | None = 0.0,
        max_output_tokens: int | None = None,
        reasoning_effort: str | None = None,
        request_timeout_s: float = 120.0,
        http_client: Any | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or ""
        self.anthropic_version = anthropic_version
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens or 8192
        self.reasoning_effort = reasoning_effort
        self.request_timeout_s = request_timeout_s
        self._http_client = http_client

    def _messages_url(self) -> str:
        if self.base_url.endswith("/v1/messages"):
            return self.base_url
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/messages"
        return f"{self.base_url}/v1/messages"

    def _headers(self) -> dict[str, str]:
        return {
            "content-type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": self.anthropic_version,
        }

    def _get_http_client(self) -> Any:
        if self._http_client is None:
            try:
                import httpx  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "The 'httpx' package is required for AnthropicMessagesGateway. "
                    "Install dependencies via `pip install -r requirements.txt`."
                ) from exc
            self._http_client = httpx.AsyncClient(timeout=self.request_timeout_s)
        return self._http_client

    def build_request_body(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        stream: bool,
    ) -> dict[str, Any]:
        system_blocks, conv_messages, anthropic_tools = messages_to_anthropic_payload(
            messages, tools, enable_prompt_cache=True
        )
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": self.max_output_tokens,
            "messages": conv_messages,
            "stream": stream,
        }
        if system_blocks:
            body["system"] = system_blocks
        if anthropic_tools:
            body["tools"] = anthropic_tools

        # Map reasoning_effort to Anthropic extended thinking budget when enabled
        if self.reasoning_effort and self.reasoning_effort.lower() not in ("none", "off", "0"):
            budget_map = {"low": 2048, "medium": 4096, "high": 8192, "xhigh": 16384, "max": 16384}
            budget = budget_map.get(self.reasoning_effort.lower(), 4096)
            if body["max_tokens"] <= budget:
                body["max_tokens"] = budget + 4096
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # Anthropic requires temperature=1 (or omitted) when extended thinking is enabled
        elif self.temperature is not None:
            body["temperature"] = self.temperature

        return body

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
        client = self._get_http_client()
        body = self.build_request_body(model=model, messages=messages, tools=tools, stream=True)

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        # Block state indexed by content block index
        blocks: dict[int, dict[str, Any]] = {}
        finish_reason = "stop"
        in_uncached = 0
        in_cache_read = 0
        in_cache_write = 0
        out_tokens = 0

        async with client.stream(
            "POST", self._messages_url(), headers=self._headers(), json=body
        ) as response:
            if response.status_code >= 400:
                err_body = (await response.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"Anthropic API error {response.status_code}: {err_body[:500]}")

            current_event = ""
            async for raw_line in response.aiter_lines():
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Anthropic stream cancelled by execution fence")

                line = raw_line.strip()
                if not line:
                    current_event = ""
                    continue
                if line.startswith("event:"):
                    current_event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue

                payload = json.loads(data_str)
                etype = str(payload.get("type") or current_event)

                if etype == "message_start":
                    msg_obj = payload.get("message") or {}
                    u = msg_obj.get("usage") or {}
                    in_uncached = int(u.get("input_tokens", 0) or 0)
                    in_cache_read = int(u.get("cache_read_input_tokens", 0) or 0)
                    in_cache_write = int(u.get("cache_creation_input_tokens", 0) or 0)
                    out_tokens = int(u.get("output_tokens", 0) or 0)

                elif etype == "content_block_start":
                    idx = int(payload.get("index", 0) or 0)
                    cb = payload.get("content_block") or {}
                    btype = str(cb.get("type") or "")
                    if btype == "tool_use":
                        blocks[idx] = {
                            "type": "tool_use",
                            "id": str(cb.get("id") or new_id("toolu")),
                            "name": str(cb.get("name") or ""),
                            "arguments": "",
                        }
                    elif btype == "thinking":
                        blocks[idx] = {"type": "thinking", "thinking": "", "signature": ""}
                    else:
                        blocks[idx] = {"type": btype or "text", "text": str(cb.get("text") or "")}

                elif etype == "content_block_delta":
                    idx = int(payload.get("index", 0) or 0)
                    delta = payload.get("delta") or {}
                    dtype = str(delta.get("type") or "")
                    blk = blocks.setdefault(idx, {"type": "text", "text": ""})

                    if dtype == "text_delta":
                        txt = str(delta.get("text") or "")
                        if txt:
                            text_parts.append(txt)
                            blk["text"] = blk.get("text", "") + txt
                            await on_delta(ModelStreamDelta(kind="text", text=txt))
                    elif dtype == "thinking_delta":
                        th = str(delta.get("thinking") or "")
                        if th:
                            thinking_parts.append(th)
                            blk["thinking"] = blk.get("thinking", "") + th
                            await on_delta(ModelStreamDelta(kind="thinking", text=th))
                    elif dtype == "signature_delta":
                        sig = str(delta.get("signature") or "")
                        blk["signature"] = blk.get("signature", "") + sig
                    elif dtype == "input_json_delta":
                        pj = str(delta.get("partial_json") or "")
                        blk["arguments"] = blk.get("arguments", "") + pj
                        await on_delta(
                            ModelStreamDelta(
                                kind="tool_call_delta",
                                tool_call_index=idx,
                                tool_call_id=blk.get("id"),
                                tool_name=blk.get("name"),
                                arguments_delta=pj,
                            )
                        )

                elif etype == "message_delta":
                    delta = payload.get("delta") or {}
                    sr = delta.get("stop_reason")
                    if sr:
                        finish_reason = "length" if sr == "max_tokens" else str(sr)
                    u = payload.get("usage") or {}
                    if "output_tokens" in u:
                        out_tokens = int(u.get("output_tokens", 0) or 0)

        usage = UsageDelta(
            input_uncached=in_uncached,
            input_cache_read=in_cache_read,
            input_cache_write=in_cache_write,
            output_tokens=out_tokens,
            reasoning_tokens=0,
        )
        await on_delta(ModelStreamDelta(kind="usage", usage=usage))

        parsed_calls: list[ToolCall] = []
        provider_items: list[dict[str, Any]] = []
        truncated = False
        had_tool_blocks = False

        for idx in sorted(blocks.keys()):
            blk = blocks[idx]
            if blk.get("type") == "thinking" and blk.get("thinking"):
                item: dict[str, Any] = {"type": "thinking", "thinking": blk["thinking"]}
                if blk.get("signature"):
                    item["signature"] = blk["signature"]
                provider_items.append(item)
            elif blk.get("type") == "tool_use":
                had_tool_blocks = True
                raw_args = str(blk.get("arguments", "")).strip()
                name = str(blk.get("name", "")).strip()
                if not name:
                    truncated = True
                    continue
                try:
                    parsed_args = json.loads(raw_args) if raw_args else {}
                    if not isinstance(parsed_args, dict):
                        raise ValueError("Anthropic tool input must be JSON object")
                except Exception:
                    truncated = True
                    continue
                parsed_calls.append(
                    ToolCall(
                        call_id=str(blk.get("id") or new_id("toolu")),
                        name=name,
                        arguments=parsed_args,
                        raw_arguments=raw_args,
                    )
                )

        if finish_reason == "length" and had_tool_blocks and (truncated or not parsed_calls):
            truncated = True
            parsed_calls = []

        return ModelResponse(
            content="".join(text_parts).strip(),
            thinking="".join(thinking_parts).strip(),
            tool_calls=parsed_calls,
            finish_reason=finish_reason,
            usage=usage,
            truncated_tool_calls=truncated,
            provider_items=provider_items,
        )

    async def complete_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._get_http_client()
        # Disable extended thinking for quick structured JSON distillation calls
        orig_effort = self.reasoning_effort
        self.reasoning_effort = None
        try:
            body = self.build_request_body(model=model, messages=messages, tools=[], stream=False)
        finally:
            self.reasoning_effort = orig_effort

        resp = await client.post(self._messages_url(), headers=self._headers(), json=body)
        if resp.status_code >= 400:
            raise RuntimeError(f"Anthropic API error {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        texts = [
            str(b.get("text", ""))
            for b in (data.get("content") or [])
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return json.loads(_strip_json_fences("".join(texts) or "{}"))


# ----------------------------------------------------------------------
# Unified Multi-Protocol Factory
# ----------------------------------------------------------------------


def infer_model_api(
    *,
    api: str | None = "auto",
    base_url: str = "",
    model_id: str = "",
) -> ModelApiFormat:
    normalized = normalize_model_api(api)
    if normalized != "auto":
        return normalized

    url_low = (base_url or "").strip().lower()
    mod_low = (model_id or "").strip().lower()

    if "anthropic" in url_low or mod_low.startswith("claude"):
        return "anthropic"
    if "api.openai.com" in url_low or _is_reasoning_model(mod_low):
        # Official OpenAI or GPT-5/GPT-6/o-series defaults to modern Responses API
        if "api.openai.com" in url_low or not url_low or "openai" in url_low:
            return "openai_responses"
    return "openai_compatible"


def create_model_gateway(
    config: ModelConfig,
    *,
    api_override: str | None = None,
    base_url_override: str | None = None,
    api_key_override: str | None = None,
    model_id_override: str | None = None,
) -> ModelGateway:
    """Instantiate the appropriate protocol gateway (OpenAI Responses, OpenAI Compatible, or Anthropic)."""
    base_url = (base_url_override or config.base_url).strip()
    model_id = (model_id_override or config.id).strip()
    api_key = api_key_override if api_key_override is not None else config.resolve_api_key()
    resolved_api = infer_model_api(
        api=api_override or config.api,
        base_url=base_url,
        model_id=model_id,
    )

    if resolved_api == "anthropic":
        return AnthropicMessagesGateway(
            base_url=base_url or "https://api.anthropic.com",
            api_key=api_key,
            anthropic_version=config.anthropic_version,
            temperature=config.temperature,
            max_output_tokens=config.max_output_tokens,
            reasoning_effort=config.reasoning_effort,
            request_timeout_s=config.request_timeout_s,
        )

    if resolved_api == "openai_responses":
        return OpenAIResponsesGateway(
            base_url=base_url or "https://api.openai.com/v1",
            api_key=api_key,
            temperature=config.temperature,
            max_output_tokens=config.max_output_tokens,
            reasoning_effort=config.reasoning_effort,
            reasoning_summary=config.reasoning_summary,
            request_timeout_s=config.request_timeout_s,
        )

    return AsyncOpenAIChatGateway(
        base_url=base_url,
        api_key=api_key,
        temperature=config.temperature,
        max_output_tokens=config.max_output_tokens,
        reasoning_effort=config.reasoning_effort,
        request_timeout_s=config.request_timeout_s,
    )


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
    provider_items: list[dict[str, Any]] = field(default_factory=list)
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
        handler: Callable[
            [RecordedModelRequest, Callable[[ModelStreamDelta], Awaitable[None]], asyncio.Event],
            Awaitable[ModelResponse],
        ]
        | None = None,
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
            provider_items=list(step.provider_items),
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
