from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from harness.kernel.harness import FalcoHarness
from harness.kernel.model_gateway import FauxModelGateway, FauxScriptedStep
from harness.kernel.store import RuntimeStore
from harness.kernel.types import ToolCall
from tests.l0_unit.test_m0_unit import make_test_settings


class TestM0Durable(unittest.IsolatedAsyncioTestCase):
    async def test_t_m0_07_crash_tail_reconcile_and_request_id_idempotency(self) -> None:
        """T-M0-07: Restarting RuntimeStore reconciles crashed 'running' state & enforces request_id idempotency."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)

            # 1. Simulate a process that crashed mid-execution
            store1 = RuntimeStore(settings.runtime.runtime_db_path)
            await store1.open()
            conv = await store1.create_conversation(conversation_id="conv_crash", title="Crash Test")
            await store1.update_conversation_status("conv_crash", status="running")
            sub, created = await store1.create_or_get_submission(
                "conv_crash",
                request_id="req-1",
                request_payload={"content": "hello"},
                mode="follow_up",
            )
            self.assertTrue(created)
            await store1.update_submission(sub.submission_id, status="running")
            extop = await store1.create_external_operation(
                "conv_crash",
                turn_id="turn_1",
                tool_call_id="tc_1",
                tool_name="exec_bash",
                request_hash="abc123",
                status="executing",
            )
            await store1.close()

            # 2. Restart FalcoHarness -> open() automatically runs reconcile_crash_tail()
            gw = FauxModelGateway([FauxScriptedStep(content="recovered")])
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            try:
                report = harness.startup_reconcile_report
                self.assertEqual(report["reconciled_conversations"], 1)
                self.assertEqual(report["reconciled_submissions"], 1)
                self.assertEqual(report["reconciled_external_operations"], 1)

                conv_after = await harness.store.get_conversation("conv_crash")
                self.assertIsNotNone(conv_after)
                self.assertEqual(conv_after.status, "interrupted")
                self.assertEqual(conv_after.generation, conv.generation + 1)

                ops = await harness.store.list_external_operations("conv_crash")
                self.assertEqual(ops[0].operation_id, extop.operation_id)
                self.assertEqual(ops[0].status, "outcome_unknown")

                # Verify system behavior entries (model_visible=False) were logged
                traj = await harness.get_trajectory("conv_crash", include_system=True)
                kinds = [e["kind"] for e in traj["entries"]]
                self.assertIn("watchdog", kinds)
                self.assertIn("policy_decision", kinds)
                self.assertTrue(all(not e["model_visible"] for e in traj["entries"]))

                # 3. Verify request_id idempotency on submit
                s1 = await harness.submit("conv_crash", "ping", request_id="idem-001")
                s2 = await harness.submit("conv_crash", "ping", request_id="idem-001")
                self.assertEqual(s1.submission_id, s2.submission_id)
                await harness.wait_idle("conv_crash", timeout_s=5.0)
                # Model called only once despite duplicate submit
                self.assertEqual(len(gw.requests), 1)

                # Reusing same request_id with DIFFERENT payload must raise ValueError
                with self.assertRaises(ValueError):
                    await harness.submit("conv_crash", "different payload", request_id="idem-001")
            finally:
                await harness.close()

    async def test_t_m0_06_region_compaction_stale_protection_and_admission_shrink(self) -> None:
        """T-M0-06: Region-Boundary compaction + stale check + RequestView 2-step admission shrink."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Small max_request_bytes to trigger RequestView folding & ProviderAdmission shrink
            settings = make_test_settings(
                tmp,
                runtime={
                    "data_dir": str(tmp / ".falco"),
                    "max_turn_tool_steps": 12,
                    "max_request_bytes": 6000,
                    "tool_output_inline_chars": 8000,
                    "compaction": {
                        "enabled": True,
                        "background_tokens": 200,
                        "blocking_tokens": 5000,
                        "keep_recent_entries": 2,
                    },
                },
            )
            # Slow json compaction gate so we can test stale check
            comp_started = asyncio.Event()
            comp_release = asyncio.Event()

            async def _slow_json(_msgs):
                comp_started.set()
                await comp_release.wait()
                return {"summary": "Stale background summary"}

            gw = FauxModelGateway(
                [FauxScriptedStep(content="final")],
                json_handler=_slow_json,
            )
            harness = FalcoHarness(settings, gateway=gw)
            await harness.open()
            try:
                conv = await harness.create_conversation(title="Compaction Test")
                cid = conv.conversation_id

                # Populate multi-region transcript with tool calls + large tool results
                await harness.store.append_entry(cid, kind="user", turn_id="t1", payload={"content": "hello " + "x" * 1800})
                await harness.store.append_entry(
                    cid,
                    kind="assistant",
                    turn_id="t1",
                    payload={
                        "content": "",
                        "tool_calls": [ToolCall(call_id="tc1", name="read_file", arguments={"path": "a.txt"}).to_dict()],
                    },
                )
                await harness.store.append_entry(
                    cid,
                    kind="tool_result",
                    turn_id="t1",
                    payload={
                        "tool_call_id": "tc1",
                        "tool_name": "read_file",
                        "model_output": "DATA_A " * 600,
                    },
                )
                await harness.store.append_entry(cid, kind="assistant", turn_id="t1", payload={"content": "done t1"})
                await harness.store.append_entry(cid, kind="user", turn_id="t2", payload={"content": "next " + "y" * 1800})
                await harness.store.append_entry(
                    cid,
                    kind="assistant",
                    turn_id="t2",
                    payload={
                        "content": "",
                        "tool_calls": [ToolCall(call_id="tc2", name="read_file", arguments={"path": "b.txt"}).to_dict()],
                    },
                )
                await harness.store.append_entry(
                    cid,
                    kind="tool_result",
                    turn_id="t2",
                    payload={
                        "tool_call_id": "tc2",
                        "tool_name": "read_file",
                        "model_output": "DATA_B " * 600,
                    },
                )

                # 1. RequestViewProjector + ProviderAdmission 2-step shrink keeps bytes bounded
                view = await harness._build_scoped_view(cid)
                built = await harness.context_builder.build(
                    cid,
                    view=view,
                    ctx=None,
                    active_tool_names=[],
                    tools_payload=[],
                    cwd=str(settings.workspace.default_working_directory),
                )
                self.assertGreaterEqual(built.folded_tool_results, 1)
                self.assertLessEqual(built.payload_bytes, settings.runtime.max_request_bytes)

                # 2. Background compaction stale protection: start compaction, bump generation mid-flight
                bg_task = asyncio.create_task(
                    harness.compaction.compact_now(cid, view=view, ctx=None, reason="bg", keep_recent_override=2)
                )
                await asyncio.wait_for(comp_started.wait(), timeout=3.0)
                # Bump generation while LLM summary is in-flight
                await harness.store.update_conversation_status(cid, bump_generation=True)
                comp_release.set()
                res = await bg_task
                self.assertIsNone(res)

                # Verify stale discard logged as system behavior
                traj = await harness.get_trajectory(cid, include_system=True)
                self.assertTrue(
                    any(
                        e["kind"] == "watchdog" and e["payload"].get("event") == "compaction_discarded_stale"
                        for e in traj["entries"]
                    )
                )

                # 3. Valid manual compaction succeeds on atomic region boundary
                gw._json_handler = None
                gw.push_json({"summary": "Clean region summary"})
                comp_entry = await harness.compact(cid, keep_recent_entries=2)
                self.assertIsNotNone(comp_entry)
                # seq 6 (assistant tc2) & seq 7 (tool_result tc2) must stay together!
                self.assertLess(comp_entry.payload["covers_until_seq"], 6)
            finally:
                await harness.close()


if __name__ == "__main__":
    unittest.main()
