from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from pathlib import Path

from harness.environment.local import LocalWorkspaceEnv
from harness.extensions.workspace import WorkspaceExtension
from harness.kernel.harness import FalcoHarness
from harness.kernel.model_gateway import FauxModelGateway, FauxScriptedStep
from harness.kernel.types import ToolCall, sha256_text
from tests.l0_unit.test_m0_unit import make_test_settings


class TestM0Loop(unittest.IsolatedAsyncioTestCase):
    async def test_t_m0_01_multi_turn_tool_budget_isolation(self) -> None:
        """T-M0-01: Exhausting tool budget in Turn 1 does NOT prevent tools from running in Turn 2."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(
                tmp,
                runtime={
                    "data_dir": str(tmp / ".falco"),
                    "max_turn_tool_steps": 2,
                    "max_request_bytes": 2 * 1024 * 1024,
                    "tool_output_inline_chars": 8000,
                },
            )
            gw = FauxModelGateway(
                [
                    # Turn 1: step 1
                    FauxScriptedStep(tool_calls=[ToolCall(call_id="c1", name="list_files", arguments={"path": "."})]),
                    # Turn 1: step 2 (exhausts budget of 2)
                    FauxScriptedStep(tool_calls=[ToolCall(call_id="c2", name="list_files", arguments={"path": "."})]),
                    # Turn 1: final answer (tools list passed to model should now be empty)
                    FauxScriptedStep(content="Turn 1 done"),
                    # Turn 2: budget reset! Can call list_files again
                    FauxScriptedStep(tool_calls=[ToolCall(call_id="c3", name="list_files", arguments={"path": "."})]),
                    FauxScriptedStep(content="Turn 2 done"),
                ]
            )
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            env = LocalWorkspaceEnv(settings, harness.blobs)
            await harness.register_extension(WorkspaceExtension(env))
            try:
                conv = await harness.create_conversation(title="Budget Test")
                await harness.submit(conv.conversation_id, "Run turn 1")
                await harness.wait_idle(conv.conversation_id, timeout_s=5.0)

                # Request #3 (after 2 tool calls) had empty tools due to budget exhaustion
                self.assertEqual(len(gw.requests), 3)
                self.assertGreater(len(gw.requests[0].tools), 0)
                self.assertEqual(len(gw.requests[2].tools), 0)

                # Turn 2 starts fresh with full tool budget!
                await harness.submit(conv.conversation_id, "Run turn 2")
                await harness.wait_idle(conv.conversation_id, timeout_s=5.0)
                self.assertEqual(len(gw.requests), 5)
                self.assertGreater(len(gw.requests[3].tools), 0)
            finally:
                await harness.close()

    async def test_t_m0_02_kv_cache_static_frame_invariance(self) -> None:
        """T-M0-02: Static Frame byte hash stays 100% identical across multi-step tool calls with zero second-level timestamps."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "soul.md").write_text("You are Falco v2.", encoding="utf-8")
            settings = make_test_settings(tmp)
            gw = FauxModelGateway(
                [
                    FauxScriptedStep(tool_calls=[ToolCall(call_id="c1", name="list_files", arguments={"path": "."})]),
                    FauxScriptedStep(
                        ttft_delay_s=0.05,
                        tool_calls=[ToolCall(call_id="c2", name="list_files", arguments={"path": "."})],
                    ),
                    FauxScriptedStep(content="All clear."),
                ]
            )
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            env = LocalWorkspaceEnv(settings, harness.blobs)
            await harness.register_extension(WorkspaceExtension(env))
            try:
                conv = await harness.create_conversation(title="Cache Invariance")
                await harness.submit(conv.conversation_id, "Check files")
                await harness.wait_idle(conv.conversation_id, timeout_s=5.0)

                self.assertEqual(len(gw.requests), 3)
                sys_msgs = [req.messages[0]["content"] for req in gw.requests]
                hashes = [sha256_text(m) for m in sys_msgs]
                self.assertEqual(len(set(hashes)), 1)
                # Ensure no HH:MM:SS timestamp leaked into static frame
                self.assertIsNone(re.search(r"\d{2}:\d{2}:\d{2}", sys_msgs[0]))
            finally:
                await harness.close()

    async def test_t_m0_05_large_output_offload_read_evidence_and_ref_deref(self) -> None:
        """T-M0-05: Large tool output auto-offloads to $ref -> read_evidence pagination -> downstream $ref auto-deref."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(
                tmp,
                runtime={
                    "data_dir": str(tmp / ".falco"),
                    "max_turn_tool_steps": 12,
                    "max_request_bytes": 2 * 1024 * 1024,
                    "tool_output_inline_chars": 500,  # low threshold for test
                },
            )
            large_text = "LINE_HEADER\n" + ("ABCDEFGHIJ0123456789\n" * 60) + "LINE_FOOTER"

            # Dynamic faux handler to extract the emitted ref_id and chain read_evidence + write_file($ref:...)
            step_idx = 0
            captured_ref: list[str] = []

            async def _handler(req, on_delta, cancel_event):
                nonlocal step_idx
                from harness.kernel.types import ModelResponse

                step_idx += 1
                if step_idx == 1:
                    return ModelResponse(
                        content="",
                        tool_calls=[ToolCall(call_id="c1", name="read_file", arguments={"path": "big.txt"})],
                    )
                if step_idx == 2:
                    tool_msg = [m for m in req.messages if m.get("role") == "tool"][-1]["content"]
                    m = re.search(r"\$ref:(ref_[0-9a-f]{12})", tool_msg)
                    assert m is not None, f"Expected $ref in offloaded output: {tool_msg}"
                    ref_id = m.group(1)
                    captured_ref.append(ref_id)
                    return ModelResponse(
                        content="",
                        tool_calls=[
                            ToolCall(
                                call_id="c2",
                                name="read_evidence",
                                arguments={"ref_id": ref_id, "offset": 0, "limit": 60},
                            )
                        ],
                    )
                if step_idx == 3:
                    ref_id = captured_ref[0]
                    return ModelResponse(
                        content="",
                        tool_calls=[
                            ToolCall(
                                call_id="c3",
                                name="write_file",
                                arguments={"path": "copied.txt", "content": f"$ref:{ref_id}"},
                            )
                        ],
                    )
                return ModelResponse(content="Done copying via $ref.")

            gw = FauxModelGateway(handler=_handler)
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            env = LocalWorkspaceEnv(settings, harness.blobs)
            await harness.register_extension(WorkspaceExtension(env))
            try:
                (settings.workspace.default_working_directory / "big.txt").write_text(
                    large_text, encoding="utf-8"
                )
                conv = await harness.create_conversation(title="Ref Test")
                await harness.submit(conv.conversation_id, "Read big.txt and copy it")
                await harness.wait_idle(conv.conversation_id, timeout_s=5.0)

                self.assertEqual(len(captured_ref), 1)
                copied = (settings.workspace.default_working_directory / "copied.txt").read_text(
                    encoding="utf-8"
                )
                self.assertEqual(copied, large_text)

                # Verify read_evidence returned paginated slice with has_more=True
                entries = await harness.store.list_entries(conv.conversation_id)
                ev_res = [
                    e for e in entries if e.kind == "tool_result" and e.payload.get("tool_name") == "read_evidence"
                ]
                self.assertEqual(len(ev_res), 1)
                self.assertTrue(ev_res[0].payload["structured_output"]["has_more"])
                self.assertIn("LINE_HEADER", ev_res[0].payload["model_output"])
            finally:
                await harness.close()

    async def test_t_m0_08_steer_followup_and_abort(self) -> None:
        """T-M0-08: In-flight steer injection, follow_up queueing, and real-time abort."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)

            # Part A: steer + follow_up
            step1_started = asyncio.Event()
            step1_continue = asyncio.Event()
            seen_messages_per_call: list[list[dict]] = []
            call_num = 0

            async def _handler(req, on_delta, cancel_event):
                nonlocal call_num
                from harness.kernel.types import ModelResponse

                call_num += 1
                seen_messages_per_call.append(req.messages)
                if call_num == 1:
                    step1_started.set()
                    await step1_continue.wait()
                    return ModelResponse(
                        content="",
                        tool_calls=[ToolCall(call_id="c1", name="list_files", arguments={"path": "."})],
                    )
                if call_num == 2:
                    return ModelResponse(content="Adjusted by steer")
                return ModelResponse(content="Handled follow_up")

            gw = FauxModelGateway(handler=_handler)
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            env = LocalWorkspaceEnv(settings, harness.blobs)
            await harness.register_extension(WorkspaceExtension(env))
            try:
                conv = await harness.create_conversation(title="Inbox Test")
                cid = conv.conversation_id
                await harness.submit(cid, "Initial task")
                await asyncio.wait_for(step1_started.wait(), timeout=3.0)

                # Submit steer AND follow_up while turn 1 is running
                await harness.submit(cid, "Actually focus on B", when_busy="steer")
                await harness.submit(cid, "Then do C next turn", when_busy="follow_up")
                step1_continue.set()

                await harness.wait_idle(cid, timeout_s=5.0)
                self.assertEqual(call_num, 3)
                # Call #2 (same turn) received steer message!
                call2_texts = " ".join(str(m.get("content", "")) for m in seen_messages_per_call[1])
                self.assertIn("Actually focus on B", call2_texts)
                # Call #3 (next turn) received follow_up message!
                call3_texts = " ".join(str(m.get("content", "")) for m in seen_messages_per_call[2])
                self.assertIn("Then do C next turn", call3_texts)

                # Part B: Real-time abort interrupts an active stream
                abort_started = asyncio.Event()

                async def _hanging_handler(req, on_delta, cancel_event):
                    abort_started.set()
                    await cancel_event.wait()
                    raise asyncio.CancelledError("Aborted")

                gw._handler = _hanging_handler
                await harness.submit(cid, "Long running request")
                await asyncio.wait_for(abort_started.wait(), timeout=3.0)
                await harness.abort(cid)
                conv_after = await harness.store.get_conversation(cid)
                self.assertEqual(conv_after.status, "cancelled")
            finally:
                await harness.close()

    async def test_t_m0_11_dual_watchdog_ttft_idle_and_stagnation(self) -> None:
        """T-M0-11: Long TTFT is tolerated; stream idle timeout trips; 3 identical tool errors trip stagnation breaker."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(
                tmp,
                runtime={
                    "data_dir": str(tmp / ".falco"),
                    "max_turn_tool_steps": 12,
                    "max_request_bytes": 2 * 1024 * 1024,
                    "tool_output_inline_chars": 8000,
                    "watchdog": {
                        "ttft_timeout_s": 0.6,
                        "stream_idle_timeout_s": 0.15,
                        "max_identical_error_repeats": 3,
                    },
                },
            )
            gw = FauxModelGateway(
                [
                    # Step 1: TTFT=0.25s (> stream_idle_timeout_s 0.15s, < ttft_timeout_s 0.6s) -> MUST SUCCEED!
                    FauxScriptedStep(
                        content="Hello world",
                        chunks=["Hello ", "world"],
                        ttft_delay_s=0.25,
                        chunk_delay_s=0.02,
                    ),
                    # Step 2: Fast TTFT, then stalls 0.35s mid-stream (> stream_idle_timeout_s 0.15s) -> MUST TIMEOUT!
                    FauxScriptedStep(
                        content="Part1 Part2",
                        chunks=["Part1 ", "Part2"],
                        ttft_delay_s=0.02,
                        chunk_delay_s=0.35,
                    ),
                ]
            )
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            env = LocalWorkspaceEnv(settings, harness.blobs)
            await harness.register_extension(WorkspaceExtension(env))
            try:
                conv1 = await harness.create_conversation(title="TTFT OK")
                await harness.submit(conv1.conversation_id, "Slow prefill prompt")
                await harness.wait_idle(conv1.conversation_id, timeout_s=5.0)
                c1 = await harness.store.get_conversation(conv1.conversation_id)
                self.assertEqual(c1.status, "idle")

                conv2 = await harness.create_conversation(title="Idle Timeout")
                await harness.submit(conv2.conversation_id, "Stalling stream prompt")
                await harness.wait_idle(conv2.conversation_id, timeout_s=5.0)
                c2 = await harness.store.get_conversation(conv2.conversation_id)
                self.assertEqual(c2.status, "failed")
                traj2 = await harness.get_trajectory(conv2.conversation_id, include_system=True)
                self.assertTrue(
                    any(
                        e["kind"] == "watchdog" and e["payload"].get("event") == "stream_idle_timeout"
                        for e in traj2["entries"]
                    )
                )

                # Part 3: Stagnation breaker trips after 3 identical failing tool calls and blocks 4th
                bad_call = ToolCall(call_id="b1", name="read_file", arguments={"path": "missing_file.txt"})
                gw.push_step(FauxScriptedStep(tool_calls=[ToolCall(call_id="b1", name="read_file", arguments={"path": "missing_file.txt"})]))
                gw.push_step(FauxScriptedStep(tool_calls=[ToolCall(call_id="b2", name="read_file", arguments={"path": "missing_file.txt"})]))
                gw.push_step(FauxScriptedStep(tool_calls=[ToolCall(call_id="b3", name="read_file", arguments={"path": "missing_file.txt"})]))
                gw.push_step(FauxScriptedStep(tool_calls=[ToolCall(call_id="b4", name="read_file", arguments={"path": "missing_file.txt"})]))
                gw.push_step(FauxScriptedStep(content="I give up on missing_file.txt"))

                conv3 = await harness.create_conversation(title="Stagnation")
                await harness.submit(conv3.conversation_id, "Read missing_file.txt")
                await harness.wait_idle(conv3.conversation_id, timeout_s=5.0)

                traj3 = await harness.get_trajectory(conv3.conversation_id, include_system=True)
                wd_events = [e["payload"].get("event") for e in traj3["entries"] if e["kind"] == "watchdog"]
                self.assertIn("stagnation_tripped", wd_events)
                self.assertIn("stagnation_blocked", wd_events)
                tool_results = [e for e in traj3["entries"] if e["kind"] == "tool_result"]
                self.assertEqual(tool_results[-1]["payload"]["error_code"], "STAGNATION_BLOCKED")
            finally:
                await harness.close()


if __name__ == "__main__":
    unittest.main()
