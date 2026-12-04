from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from harness.app import assemble_harness
from harness.extensions.hitl import parse_approval_text
from harness.extensions.telemetry import ALLOWED_TELEMETRY_KEYS, TelemetryExtension
from harness.kernel.model_gateway import FauxModelGateway, FauxScriptedStep
from harness.kernel.types import ToolCall, WaitResolution, sha256_json
from service.app.runtime import PrineServiceController
from tests.l0_unit.test_m0_unit import make_test_settings


class TestM1HitlTelemetryService(unittest.IsolatedAsyncioTestCase):
    def test_t_m1_02_chinese_english_approval_parser_and_negation_guard(self) -> None:
        """T-M1-02: CN/EN approvals pass; negation phrases like '不同意'/'don't approve' deny."""
        for ok_txt in ("同意", "批准", "确认", "可以", "y", "yes", "approve"):
            res = parse_approval_text(ok_txt)
            self.assertIsNotNone(res, ok_txt)
            self.assertEqual(res.decision, "approve", ok_txt)
            self.assertFalse(res.session_grant, ok_txt)

        for grant_txt in ("s", "本会话同类放行", "session grant"):
            res = parse_approval_text(grant_txt)
            self.assertIsNotNone(res, grant_txt)
            self.assertEqual(res.decision, "approve", grant_txt)
            self.assertTrue(res.session_grant, grant_txt)

        for deny_txt in ("不同意", "不批准", "拒绝", "取消", "don't approve", "do not approve", "no", "deny"):
            res = parse_approval_text(deny_txt)
            self.assertIsNotNone(res, deny_txt)
            self.assertEqual(res.decision, "deny", deny_txt)

    async def test_t_m1_01_durable_wait_survives_restart_and_writes_file(self) -> None:
        """T-M1-01: write_file suspends Durable Wait releasing coroutine; after restart, structured approval writes file."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)

            # Process 1: submits turn, triggers write_file -> suspends on Durable Wait
            gw1 = FauxModelGateway(
                [
                    FauxScriptedStep(
                        tool_calls=[
                            ToolCall(
                                call_id="wc1",
                                name="write_file",
                                arguments={"path": "notes.txt", "content": "Hello Durable World"},
                            )
                        ]
                    ),
                ]
            )
            h1 = await assemble_harness(
                settings, gateway=gw1, enable_skills=False, enable_mcp=False, enable_memory=False, enable_subagents=False
            )
            try:
                conv = await h1.create_conversation(title="Restart Wait Test")
                cid = conv.conversation_id
                await h1.submit(cid, "Create notes.txt")
                await h1.wait_idle(cid, timeout_s=5.0)

                # Coroutine finished cleanly, conversation waiting, file NOT written yet
                self.assertFalse(h1.is_running(cid))
                conv_state = await h1.store.get_conversation(cid)
                self.assertEqual(conv_state.status, "waiting")
                waits = await h1.store.list_pending_waits(cid)
                self.assertEqual(len(waits), 1)
                wait_id = waits[0].wait_id
                self.assertFalse((settings.workspace.default_working_directory / "notes.txt").exists())
            finally:
                await h1.close()

            # Process 2 (fresh PrineHarness after restart): resolve wait -> executes write_file & finishes turn!
            gw2 = FauxModelGateway([FauxScriptedStep(content="File notes.txt has been created.")])
            h2 = await assemble_harness(
                settings, gateway=gw2, enable_skills=False, enable_mcp=False, enable_memory=False, enable_subagents=False
            )
            try:
                await h2.resolve_wait(wait_id, WaitResolution(decision="approve", session_grant=False))
                await h2.wait_idle(cid, timeout_s=5.0)

                target = settings.workspace.default_working_directory / "notes.txt"
                self.assertTrue(target.exists())
                self.assertEqual(target.read_text(encoding="utf-8"), "Hello Durable World")
                final_conv = await h2.store.get_conversation(cid)
                self.assertEqual(final_conv.status, "idle")
            finally:
                await h2.close()

    async def test_t_m1_03_session_grant_allows_second_write_but_not_exec_bash(self) -> None:
        """T-M1-03: Session Grant auto-approves 2nd write_file, while non-readonly exec_bash still requires approval."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            gw = FauxModelGateway(
                [
                    FauxScriptedStep(
                        tool_calls=[
                            ToolCall(call_id="w1", name="write_file", arguments={"path": "a.txt", "content": "A"})
                        ]
                    ),
                    FauxScriptedStep(
                        tool_calls=[
                            ToolCall(call_id="w2", name="write_file", arguments={"path": "b.txt", "content": "B"})
                        ]
                    ),
                    FauxScriptedStep(
                        tool_calls=[
                            ToolCall(
                                call_id="sh1",
                                name="exec_bash",
                                arguments={"command": "echo hi > out.txt"},
                            )
                        ]
                    ),
                    FauxScriptedStep(content="Done"),
                ]
            )
            harness = await assemble_harness(
                settings, gateway=gw, enable_skills=False, enable_mcp=False, enable_memory=False, enable_subagents=False
            )
            try:
                conv = await harness.create_conversation(title="Session Grant Test")
                cid = conv.conversation_id
                await harness.submit(cid, "Write a, write b, run bash")
                await harness.wait_idle(cid, timeout_s=5.0)

                # First wait: write_file a.txt -> approve WITH session_grant=True
                waits1 = await harness.store.list_pending_waits(cid)
                self.assertEqual(len(waits1), 1)
                self.assertEqual(waits1[0].payload["tool_name"], "write_file")
                self.assertTrue(waits1[0].payload["allow_session_grant"])

                await harness.resolve_wait(
                    waits1[0].wait_id, WaitResolution(decision="approve", session_grant=True)
                )
                await harness.wait_idle(cid, timeout_s=5.0)

                # Both a.txt AND b.txt are written without a second wait!
                self.assertEqual((settings.workspace.default_working_directory / "a.txt").read_text(), "A")
                self.assertEqual((settings.workspace.default_working_directory / "b.txt").read_text(), "B")

                # Next pending wait MUST be exec_bash (with allow_session_grant=False)
                waits2 = await harness.store.list_pending_waits(cid)
                self.assertEqual(len(waits2), 1)
                self.assertEqual(waits2[0].payload["tool_name"], "exec_bash")
                self.assertFalse(waits2[0].payload["allow_session_grant"])
            finally:
                await harness.close()

    async def test_t_m1_04_external_operation_outcome_unknown_blocks_blind_replay(self) -> None:
        """T-M1-04: Crashed exec_bash recorded as outcome_unknown; after restart, same call triggers external_reconcile."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            cmd_args = {"command": "touch marker.txt"}
            req_hash = sha256_json({"tool": "exec_bash", "arguments": cmd_args})

            # Seed an executing external operation before simulated crash
            h1 = await assemble_harness(
                settings,
                gateway=FauxModelGateway([]),
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            conv = await h1.create_conversation(title="ExtOp Crash")
            cid = conv.conversation_id
            await h1.store.create_external_operation(
                cid,
                turn_id="t_prev",
                tool_call_id="tc_prev",
                tool_name="exec_bash",
                request_hash=req_hash,
                status="executing",
            )
            await h1.close()

            # Restart -> reconcile_crash_tail marks it outcome_unknown; model tries same exec_bash again
            gw2 = FauxModelGateway(
                [
                    FauxScriptedStep(
                        tool_calls=[ToolCall(call_id="tc_retry", name="exec_bash", arguments=cmd_args)]
                    ),
                    FauxScriptedStep(content="Acknowledged."),
                ]
            )
            h2 = await assemble_harness(
                settings,
                gateway=gw2,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            try:
                ops = await h2.store.list_external_operations(cid)
                self.assertEqual(ops[0].status, "outcome_unknown")

                await h2.submit(cid, "Retry marker")
                await h2.wait_idle(cid, timeout_s=5.0)

                # Must pause with kind='external_reconcile', NOT blindly execute marker creation!
                waits = await h2.store.list_pending_waits(cid)
                self.assertEqual(len(waits), 1)
                self.assertEqual(waits[0].kind, "external_reconcile")
                self.assertFalse((settings.workspace.default_working_directory / "marker.txt").exists())
            finally:
                await h2.close()

    async def test_t_m1_05_telemetry_allowlist_and_write_error_isolation(self) -> None:
        """T-M1-05: Telemetry NDJSON enforces strict key allowlist (no secrets/content) & isolates I/O errors."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            secret_token = "sk-SUPER-SECRET-TOKEN-999999"
            gw = FauxModelGateway(
                [
                    FauxScriptedStep(
                        content=f"My secret answer with {secret_token}",
                        tool_calls=[ToolCall(call_id="l1", name="list_files", arguments={"path": "."})],
                    ),
                    FauxScriptedStep(content=f"Final {secret_token}"),
                ]
            )
            harness = await assemble_harness(
                settings,
                gateway=gw,
                enable_hitl=False,
                enable_telemetry=True,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            try:
                conv = await harness.create_conversation(title="Telemetry")
                await harness.submit(conv.conversation_id, f"Please process {secret_token}")
                await harness.wait_idle(conv.conversation_id, timeout_s=5.0)
            finally:
                await harness.close()

            ndjson_text = settings.runtime.telemetry_path.read_text(encoding="utf-8")
            self.assertNotIn(secret_token, ndjson_text)
            lines = [json.loads(line) for line in ndjson_text.splitlines() if line.strip()]
            self.assertGreaterEqual(len(lines), 2)
            for rec in lines:
                self.assertTrue(set(rec.keys()).issubset(ALLOWED_TELEMETRY_KEYS), rec.keys())

            # Error isolation: point telemetry to an unwritable directory path (directory instead of file)
            bad_path = tmp / "dir_as_file"
            bad_path.mkdir()
            telem = TelemetryExtension(bad_path)
            gw2 = FauxModelGateway([FauxScriptedStep(content="Still works despite telemetry failure")])
            h2 = await assemble_harness(
                settings,
                gateway=gw2,
                enable_hitl=False,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
                extra_extensions=[telem],
            )
            try:
                c2 = await h2.create_conversation(title="Telem Fail")
                await h2.submit(c2.conversation_id, "Hello")
                await h2.wait_idle(c2.conversation_id, timeout_s=5.0)
                await telem.flush()
                self.assertGreater(telem.write_errors, 0)
                st = await h2.store.get_conversation(c2.conversation_id)
                self.assertEqual(st.status, "idle")
            finally:
                await h2.close()

    async def test_t_m1_06_and_07_service_sse_and_trajectory_cursor_pagination(self) -> None:
        """T-M1-06 & T-M1-07: True SSE snapshot+deltas+wait resolution & cursor-paginated /trajectory with model_visible=0 isolation."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            gw = FauxModelGateway(
                [
                    FauxScriptedStep(
                        chunks=["Creating ", "file..."],
                        content="Creating file...",
                        tool_calls=[
                            ToolCall(
                                call_id="w_sse",
                                name="write_file",
                                arguments={"path": "sse.txt", "content": "from sse"},
                            )
                        ],
                    ),
                    FauxScriptedStep(chunks=["All ", "done!"], content="All done!"),
                ]
            )
            harness = await assemble_harness(
                settings,
                gateway=gw,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            ctrl = PrineServiceController(harness)
            try:
                conv = await ctrl.create_conversation(title="SSE E2E")
                cid = conv["conversation_id"]

                # Subscribe to SSE stream
                received_events: list[tuple[str, dict]] = []
                got_wait = asyncio.Event()
                got_done = asyncio.Event()

                async def _consume_sse() -> None:
                    async for frame in ctrl.stream_conversation_events(cid, heartbeat_s=5.0):
                        if frame.startswith(":"):
                            continue
                        ev_name = ""
                        data_str = ""
                        for line in frame.splitlines():
                            if line.startswith("event:"):
                                ev_name = line[6:].strip()
                            elif line.startswith("data:"):
                                data_str = line[5:].strip()
                        if ev_name and data_str:
                            payload = json.loads(data_str)
                            received_events.append((ev_name, payload))
                            if ev_name == "wait_created":
                                got_wait.set()
                            if ev_name == "turn_done":
                                got_done.set()
                                return

                sse_task = asyncio.create_task(_consume_sse())
                await asyncio.sleep(0.05)

                # Submit message -> triggers text_delta & wait_created
                await ctrl.submit(cid, content="Write sse.txt")
                await asyncio.wait_for(got_wait.wait(), timeout=5.0)

                # Resolve wait via service controller -> triggers tool execution & turn_done
                conv_state = await ctrl.get_conversation(cid)
                wait_id = conv_state["pending_waits"][0]["wait_id"]
                await ctrl.resolve_wait(cid, wait_id, decision="approve", session_grant=False)
                await asyncio.wait_for(got_done.wait(), timeout=5.0)
                await sse_task

                ev_names = [name for name, _ in received_events]
                self.assertEqual(ev_names[0], "snapshot")
                self.assertIn("text_delta", ev_names)
                self.assertIn("wait_created", ev_names)
                self.assertIn("wait_resolved", ev_names)
                self.assertIn("tool_start", ev_names)
                self.assertIn("tool_end", ev_names)
                self.assertIn("turn_done", ev_names)

                # T-M1-07: Trajectory cursor pagination returns full tree + model_visible=0 system behavior entries
                page1 = await ctrl.get_trajectory(cid, limit=3, include_system=True)
                self.assertTrue(page1["has_more"])
                self.assertIsNotNone(page1["next_before_seq"])

                page2 = await ctrl.get_trajectory(
                    cid, before_seq=page1["next_before_seq"], limit=50, include_system=True
                )
                all_entries = page2["entries"] + page1["entries"]
                # Verify strict chronological ordering with no duplicates
                seqs = [e["seq"] for e in all_entries]
                self.assertEqual(seqs, sorted(set(seqs)))

                sys_entries = [e for e in all_entries if not e["model_visible"]]
                self.assertTrue(any(e["kind"] == "policy_decision" for e in sys_entries))
                self.assertTrue(any(e["kind"] == "wait" for e in sys_entries))

                # Crucial invariant: NO model_visible=0 system behavior leaked into LLM request messages!
                for req in gw.requests:
                    serialized = json.dumps(req.messages, ensure_ascii=False)
                    self.assertNotIn("policy_decision", serialized)
                    self.assertNotIn("explicit_user_approval", serialized)
                    self.assertNotIn("wait_approval", serialized)
            finally:
                await harness.close()


if __name__ == "__main__":
    unittest.main()
