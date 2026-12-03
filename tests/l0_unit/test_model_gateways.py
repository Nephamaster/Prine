from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from harness.config.settings import ModelConfig
from harness.environment.local import LocalWorkspaceEnv
from harness.extensions.workspace import WorkspaceExtension
from harness.kernel.harness import FalcoHarness
from harness.kernel.model_gateway import (
    AnthropicMessagesGateway,
    AsyncOpenAIChatGateway,
    FauxModelGateway,
    FauxScriptedStep,
    OpenAIResponsesGateway,
    create_model_gateway,
    infer_model_api,
    messages_to_anthropic_payload,
    messages_to_responses_payload,
)
from harness.kernel.types import ModelStreamDelta, ToolCall
from tests.l0_unit.test_m0_unit import make_test_settings


class _AsyncIterStream:
    def __init__(self, events: list[Any]) -> None:
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)

    async def close(self) -> None:
        return None


class _FakeResponsesClient:
    def __init__(self, stream_events: list[Any], json_response: Any = None) -> None:
        self.recorded_kwargs: list[dict[str, Any]] = []
        self._stream_events = stream_events
        self._json_response = json_response
        self.responses = self

    async def create(self, **kwargs: Any) -> Any:
        self.recorded_kwargs.append(kwargs)
        if kwargs.get("stream"):
            return _AsyncIterStream(self._stream_events)
        return self._json_response


class _FakeChatClient:
    def __init__(self, chunks: list[Any]) -> None:
        self.recorded_kwargs: list[dict[str, Any]] = []
        self._chunks = chunks
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs: Any) -> Any:
        self.recorded_kwargs.append(kwargs)
        return _AsyncIterStream(self._chunks)


class _FakeHttpxStreamCtx:
    def __init__(self, sse_lines: list[str], status_code: int = 200) -> None:
        self.status_code = status_code
        self._lines = sse_lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return b""


class _FakeHttpxClient:
    def __init__(self, sse_lines: list[str], post_json: dict[str, Any] | None = None) -> None:
        self.recorded_requests: list[dict[str, Any]] = []
        self._sse_lines = sse_lines
        self._post_json = post_json or {"content": [{"type": "text", "text": '{"ok": true}'}]}

    def stream(self, method: str, url: str, *, headers: dict[str, str], json: dict[str, Any]):
        self.recorded_requests.append({"method": method, "url": url, "headers": headers, "json": json})
        return _FakeHttpxStreamCtx(self._sse_lines)

    async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]):
        self.recorded_requests.append({"method": "POST", "url": url, "headers": headers, "json": json})
        data = self._post_json
        return SimpleNamespace(status_code=200, json=lambda: data, text=str(data))


class TestMultiProtocolGateways(unittest.IsolatedAsyncioTestCase):
    def test_infer_and_factory_selection(self) -> None:
        self.assertEqual(
            infer_model_api(api="auto", base_url="https://api.openai.com/v1", model_id="gpt-6.2-sol"),
            "openai_responses",
        )
        self.assertEqual(
            infer_model_api(api="auto", base_url="https://api.anthropic.com", model_id="claude-sonnet-4-5"),
            "anthropic",
        )
        self.assertEqual(
            infer_model_api(api="auto", base_url="http://127.0.0.1:9999/v1", model_id="qwen3-32b"),
            "openai_compatible",
        )
        # Explicit overrides via aliases
        gw_resp = create_model_gateway(ModelConfig(id="gpt-6.2-astra", api="openai_responses", base_url="https://api.openai.com/v1"))
        gw_chat = create_model_gateway(ModelConfig(id="qwen3-32b", api="openai_compatible", base_url="http://127.0.0.1:9999/v1"))
        gw_anth = create_model_gateway(ModelConfig(id="claude-sonnet-4-5", api="anthropic", base_url="https://api.anthropic.com"))
        self.assertIsInstance(gw_resp, OpenAIResponsesGateway)
        self.assertIsInstance(gw_chat, AsyncOpenAIChatGateway)
        self.assertIsInstance(gw_anth, AnthropicMessagesGateway)

    async def test_openai_responses_gateway_gpt62_cache_reasoning_and_tools(self) -> None:
        """OpenAI Responses API (/v1/responses): Static Frame -> developer[0], Volatile Tail -> instructions, encrypted reasoning replay."""
        messages = [
            {"role": "system", "content": "STATIC_FRAME_PROMPT"},
            {"role": "user", "content": "Inspect workspace"},
            {
                "role": "assistant",
                "content": "",
                "_falco_provider_items": [
                    {"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC_PAYLOAD_XYZ"}
                ],
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "list_files", "arguments": '{"path":"."}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "name": "list_files", "content": "README.md"},
            {"role": "user", "content": "<runtime_context>\nCurrent Date: 2026-12-03\n</runtime_context>", "_falco_volatile_tail": True},
        ]
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ]

        # 1. Verify payload transformation
        inp, instructions, flat_tools = messages_to_responses_payload(messages, tools)
        self.assertEqual(inp[0], {"role": "developer", "content": "STATIC_FRAME_PROMPT"})
        self.assertEqual(instructions, "Current Date: 2026-12-03")
        self.assertEqual(inp[2]["type"], "reasoning")
        self.assertEqual(inp[2]["encrypted_content"], "ENC_PAYLOAD_XYZ")
        self.assertEqual(inp[3]["type"], "function_call")
        self.assertEqual(inp[4], {"type": "function_call_output", "call_id": "call_1", "output": "README.md"})
        self.assertEqual(flat_tools[0]["name"], "read_file")
        self.assertNotIn("function", flat_tools[0])

        # 2. Verify streaming consumption, usage normalization, and provider_items capture
        events = [
            {"type": "response.reasoning_summary_text.delta", "delta": "Checking README..."},
            {"type": "response.output_text.delta", "delta": "Reading "},
            {"type": "response.output_text.delta", "delta": "file."},
            {
                "type": "response.output_item.done",
                "item": {"type": "reasoning", "id": "rs_2", "encrypted_content": "ENC_STEP_2"},
            },
            {
                "type": "response.output_item.added",
                "item": {"type": "function_call", "id": "fc_item_1", "call_id": "call_2", "name": "read_file"},
            },
            {"type": "response.function_call_arguments.delta", "item_id": "fc_item_1", "delta": '{"path":'},
            {"type": "response.function_call_arguments.delta", "item_id": "fc_item_1", "delta": '"README.md"}'},
            {
                "type": "response.completed",
                "response": {
                    "usage": {
                        "input_tokens": 1000,
                        "input_tokens_details": {"cached_tokens": 800},
                        "output_tokens": 150,
                        "output_tokens_details": {"reasoning_tokens": 90},
                    },
                    "output": [],
                },
            },
        ]
        fake_client = _FakeResponsesClient(events, json_response={"output_text": '{"summary": "compact ok"}'})
        gw = OpenAIResponsesGateway(
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            temperature=0.0,
            reasoning_effort="medium",
            client=fake_client,
        )
        deltas: list[ModelStreamDelta] = []
        resp = await gw.stream(
            model="gpt-6.2-sol",
            messages=messages,
            tools=tools,
            session_id="sess-uuid7",
            cancel_event=asyncio.Event(),
            on_delta=lambda d: asyncio.sleep(0, result=deltas.append(d)),
        )

        sent = fake_client.recorded_kwargs[0]
        self.assertEqual(sent["store"], False)
        self.assertEqual(sent["include"], ["reasoning.encrypted_content"])
        self.assertEqual(sent["prompt_cache_key"], "sess-uuid7")
        self.assertEqual(sent["reasoning"]["effort"], "medium")
        self.assertNotIn("temperature", sent)  # Omitted for gpt-6.2 reasoning model!

        self.assertEqual(resp.content, "Reading file.")
        self.assertEqual(resp.thinking, "Checking README...")
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(resp.tool_calls[0].name, "read_file")
        self.assertEqual(resp.tool_calls[0].arguments, {"path": "README.md"})
        self.assertEqual(resp.usage.input_cache_read, 800)
        self.assertEqual(resp.usage.input_uncached, 200)
        self.assertEqual(resp.usage.reasoning_tokens, 90)
        self.assertEqual(resp.provider_items[0]["encrypted_content"], "ENC_STEP_2")

        # 3. Verify complete_json over Responses API
        jres = await gw.complete_json(
            model="gpt-6.2-sol",
            messages=[{"role": "system", "content": "Return JSON"}, {"role": "user", "content": "Summarize"}],
        )
        self.assertEqual(jres, {"summary": "compact ok"})

    async def test_anthropic_messages_gateway_cache_thinking_and_tool_merge(self) -> None:
        """Anthropic Messages API (/v1/messages): cache_control breakpoints, strict role alternation, thinking+signature replay."""
        messages = [
            {"role": "system", "content": "STATIC_ANTHROPIC_FRAME"},
            {"role": "user", "content": "Check two files"},
            {
                "role": "assistant",
                "content": "Checking both.",
                "_falco_provider_items": [
                    {"type": "thinking", "thinking": "Plan A", "signature": "sig_123"}
                ],
                "tool_calls": [
                    {"id": "tu_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}},
                    {"id": "tu_2", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"b.txt"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "tu_1", "name": "read_file", "content": "AAA"},
            {"role": "tool", "tool_call_id": "tu_2", "name": "read_file", "content": "BBB"},
            {"role": "user", "content": "<runtime_context>\nDate: 2026-12-03\n</runtime_context>", "_falco_volatile_tail": True},
        ]
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ]

        sys_blocks, conv_msgs, anth_tools = messages_to_anthropic_payload(messages, tools)
        self.assertEqual(sys_blocks[0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(anth_tools[-1]["cache_control"], {"type": "ephemeral"})
        # Strict user/assistant/user alternation: 2 tool_results + volatile tail merged into single user message!
        self.assertEqual([m["role"] for m in conv_msgs], ["user", "assistant", "user"])
        self.assertEqual(conv_msgs[1]["content"][0]["type"], "thinking")
        self.assertEqual(conv_msgs[1]["content"][0]["signature"], "sig_123")
        self.assertEqual(len(conv_msgs[2]["content"]), 3)  # 2 tool_results + 1 runtime_context text

        sse_lines = [
            "event: message_start",
            'data: {"type":"message_start","message":{"usage":{"input_tokens":120,"cache_read_input_tokens":900,"cache_creation_input_tokens":50,"output_tokens":0}}}',
            "",
            "event: content_block_start",
            'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking"}}',
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Deep thought"}}',
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig_xyz"}}',
            "event: content_block_start",
            'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}',
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Answer ready."}}',
            "event: content_block_start",
            'data: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"toolu_9","name":"read_file"}}',
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"c.txt\\"}"}}',
            "event: message_delta",
            'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":77}}',
            "",
        ]
        fake_http = _FakeHttpxClient(sse_lines)
        gw = AnthropicMessagesGateway(
            base_url="https://api.anthropic.com",
            api_key="sk-ant-test",
            reasoning_effort="medium",
            http_client=fake_http,
        )
        deltas: list[ModelStreamDelta] = []
        resp = await gw.stream(
            model="claude-sonnet-4-5",
            messages=messages,
            tools=tools,
            session_id="sess-1",
            cancel_event=asyncio.Event(),
            on_delta=lambda d: asyncio.sleep(0, result=deltas.append(d)),
        )

        req_sent = fake_http.recorded_requests[0]
        self.assertEqual(req_sent["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(req_sent["headers"]["x-api-key"], "sk-ant-test")
        self.assertIn("thinking", req_sent["json"])
        self.assertNotIn("temperature", req_sent["json"])  # Omitted when extended thinking enabled

        self.assertEqual(resp.content, "Answer ready.")
        self.assertEqual(resp.thinking, "Deep thought")
        self.assertEqual(resp.provider_items, [{"type": "thinking", "thinking": "Deep thought", "signature": "sig_xyz"}])
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(resp.tool_calls[0].arguments, {"path": "c.txt"})
        self.assertEqual(resp.usage.input_uncached, 120)
        self.assertEqual(resp.usage.input_cache_read, 900)
        self.assertEqual(resp.usage.input_cache_write, 50)
        self.assertEqual(resp.usage.output_tokens, 77)

        # complete_json
        jres = await gw.complete_json(model="claude-sonnet-4-5", messages=[{"role": "user", "content": "hi"}])
        self.assertEqual(jres, {"ok": True})

    async def test_openai_compatible_chat_gateway_strips_internal_fields(self) -> None:
        """OpenAI-compatible /v1/chat/completions strips internal _falco_* fields cleanly."""
        chunks = [
            SimpleNamespace(
                usage=None,
                choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(content="Hi!", reasoning_content=None, tool_calls=None))],
            ),
            SimpleNamespace(
                usage={"prompt_tokens": 500, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 300}},
                choices=[SimpleNamespace(finish_reason="stop", delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=None))],
            ),
        ]
        fake_chat = _FakeChatClient(chunks)
        gw = AsyncOpenAIChatGateway(base_url="http://127.0.0.1:9999/v1", api_key="EMPTY", client=fake_chat)
        resp = await gw.stream(
            model="qwen3-32b",
            messages=[
                {"role": "system", "content": "sys"},
                {"role": "assistant", "content": "prev", "_falco_provider_items": [{"type": "reasoning"}]},
                {"role": "user", "content": "hi", "_falco_volatile_tail": True},
            ],
            tools=[],
            session_id="s1",
            cancel_event=asyncio.Event(),
            on_delta=lambda _d: asyncio.sleep(0),
        )
        sent_msgs = fake_chat.recorded_kwargs[0]["messages"]
        for m in sent_msgs:
            self.assertFalse(any(k.startswith("_falco_") for k in m.keys()))
        self.assertEqual(resp.content, "Hi!")
        self.assertEqual(resp.usage.input_cache_read, 300)
        self.assertEqual(resp.usage.input_uncached, 200)

    async def test_end_to_end_provider_items_persisted_and_replayed_in_kernel_loop(self) -> None:
        """Microkernel persists assistant provider_items in SQLite and replays them into subsequent model requests."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            gw = FauxModelGateway(
                [
                    FauxScriptedStep(
                        tool_calls=[ToolCall(call_id="c1", name="list_files", arguments={"path": "."})],
                        provider_items=[{"type": "reasoning", "id": "rs_persist", "encrypted_content": "ENC_999"}],
                    ),
                    FauxScriptedStep(content="All listed."),
                ]
            )
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            env = LocalWorkspaceEnv(settings, harness.blobs)
            await harness.register_extension(WorkspaceExtension(env))
            try:
                conv = await harness.create_conversation(title="Provider Items Replay")
                await harness.submit(conv.conversation_id, "List files")
                await harness.wait_idle(conv.conversation_id, timeout_s=5.0)

                # Step 2 request MUST receive _falco_provider_items on the assistant message!
                self.assertEqual(len(gw.requests), 2)
                asst_msgs = [m for m in gw.requests[1].messages if m.get("role") == "assistant"]
                self.assertEqual(len(asst_msgs), 1)
                self.assertEqual(
                    asst_msgs[0].get("_falco_provider_items"),
                    [{"type": "reasoning", "id": "rs_persist", "encrypted_content": "ENC_999"}],
                )
            finally:
                await harness.close()

    async def test_runtime_model_settings_hot_swap_and_secret_protection(self) -> None:
        """GET/PUT model settings hot-swaps gateway protocol, persists non-secret config, and never leaks raw api_key."""
        import yaml
        from service.app.runtime import FalcoServiceController

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_file = tmp / "config.yaml"
            cfg_file.write_text(
                yaml.safe_dump(
                    {
                        "config_version": 3,
                        "model": {
                            "id": "qwen3-32b",
                            "api": "openai_compatible",
                            "base_url": "http://127.0.0.1:9999/v1",
                            "api_key_env": "LLM_API_KEY",
                            "temperature": 0.0,
                        },
                        "workspace": {
                            "root": str(tmp),
                            "allowed_roots": [str(tmp / "workspace")],
                            "default_working_directory": str(tmp / "workspace"),
                        },
                        "runtime": {"data_dir": str(tmp / ".falco")},
                    }
                ),
                encoding="utf-8",
            )
            from harness.config.settings import FalcoSettings

            settings = FalcoSettings.load(cfg_file)
            harness = FalcoHarness(settings)
            await harness.open()
            ctrl = FalcoServiceController(harness)
            try:
                before = await ctrl.get_model_settings()
                self.assertEqual(before["resolved_api"], "openai_compatible")
                self.assertIsInstance(harness.gateway, AsyncOpenAIChatGateway)

                secret_key = "sk-live-DO-NOT-PERSIST-12345"
                updated = await ctrl.update_model_settings(
                    id="gpt-6.2-sol",
                    api="openai_responses",
                    base_url="https://api.openai.com/v1",
                    api_key_env="OPENAI_API_KEY",
                    api_key=secret_key,
                    clear_temperature=True,
                    reasoning_effort="high",
                    persist_to_config=True,
                )
                self.assertEqual(updated["id"], "gpt-6.2-sol")
                self.assertEqual(updated["resolved_api"], "openai_responses")
                self.assertIsNone(updated["temperature"])
                self.assertEqual(updated["reasoning_effort"], "high")
                self.assertTrue(updated["api_key_configured"])
                self.assertEqual(updated["api_key_source"], "runtime_override")
                self.assertTrue(updated["persisted_to_config"])
                self.assertIsInstance(harness.gateway, OpenAIResponsesGateway)

                # Secret key MUST NOT appear in GET response or persisted config.yaml!
                self.assertNotIn(secret_key, json.dumps(updated))
                saved_yaml = cfg_file.read_text(encoding="utf-8")
                self.assertNotIn(secret_key, saved_yaml)
                self.assertIn("gpt-6.2-sol", saved_yaml)
                self.assertIn("openai_responses", saved_yaml)

                # Switch to Anthropic cleanly and clear temporary runtime key
                updated2 = await ctrl.update_model_settings(
                    id="claude-sonnet-4-5",
                    api="anthropic",
                    base_url="https://api.anthropic.com",
                    clear_api_key_override=True,
                )
                self.assertEqual(updated2["resolved_api"], "anthropic")
                self.assertIsInstance(harness.gateway, AnthropicMessagesGateway)
                self.assertNotEqual(updated2["api_key_source"], "runtime_override")
            finally:
                await harness.close()


if __name__ == "__main__":
    unittest.main()
