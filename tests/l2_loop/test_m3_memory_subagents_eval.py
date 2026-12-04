from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from evaluation.case_loader import load_cases
from evaluation.runners.run_eval import run_suite_async
from harness.app import assemble_harness
from harness.extensions.memory.extension import MemoryExtension
from harness.extensions.memory.store import MemoryStore
from harness.extensions.subagents import run_mechanical_checks
from harness.kernel.model_gateway import FauxModelGateway, FauxScriptedStep
from harness.kernel.types import ModelResponse, ToolCall
from tests.l0_unit.test_m0_unit import make_test_settings


class TestM3MemorySubagentsEval(unittest.IsolatedAsyncioTestCase):
    async def test_t_m3_01_and_02_single_offlock_distill_idempotent_and_evergreen_supersede(self) -> None:
        """T-M3-01 & T-M3-02: Single off-lock LLM call per turn; turn_id idempotency; preference flip supersedes old slot."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp, memory={"enabled": True, "volatile_profile_max_tokens": 300})

            # Dedicated memory gateway verifies off-lock execution by reading memory_store during LLM call!
            mem_ext_holder: list[MemoryExtension] = []
            lock_was_free_during_llm = False

            async def _mem_json_handler(messages):
                nonlocal lock_was_free_during_llm
                # Acquire memory_store read while LLM call is in progress -> proves lock is NOT held!
                if mem_ext_holder:
                    _ = await mem_ext_holder[0].memory_store.list_evergreen_slots(status="active")
                    lock_was_free_during_llm = True

                user_blob = messages[-1]["content"]
                if "简洁" in user_blob:
                    return {
                        "daily_episode": {
                            "category": "preference",
                            "importance": 8,
                            "confidence": 0.95,
                            "summary": "User prefers concise answers.",
                            "tags": ["style"],
                        },
                        "evergreen_ops": [
                            {
                                "action": "ADD",
                                "slot_key": "style.response_detail",
                                "note": "回答务必保持简短精炼",
                                "importance": 9,
                                "confidence": 0.95,
                                "tags": ["style"],
                            }
                        ],
                        "reflections": [],
                    }
                return {
                    "daily_episode": {
                        "category": "preference",
                        "importance": 8,
                        "confidence": 0.95,
                        "summary": "User switched preference to detailed answers.",
                        "tags": ["style"],
                    },
                    "evergreen_ops": [
                        {
                            "action": "SUPERSEDE",
                            "slot_key": "style.response_detail",
                            "note": "回答需要详细展开，附带完整推理和示例",
                            "importance": 9,
                            "confidence": 0.98,
                            "tags": ["style"],
                        }
                    ],
                    "reflections": [],
                }

            mem_gw = FauxModelGateway(json_handler=_mem_json_handler)
            mem_ext = MemoryExtension(settings, mem_gw, dedicated_memory_gateway=mem_gw)
            mem_ext_holder.append(mem_ext)

            main_gw = FauxModelGateway(
                [
                    FauxScriptedStep(content="好的，以后会简洁回答。"),
                    FauxScriptedStep(content="收到，以后会详细展开。"),
                    FauxScriptedStep(content="已按详细风格回复。"),
                ]
            )
            harness = await assemble_harness(
                settings,
                gateway=main_gw,
                enable_hitl=False,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
                extra_extensions=[mem_ext],
            )
            try:
                conv = await harness.create_conversation(title="Memory Evolution")
                cid = conv.conversation_id

                # Turn 1: concise preference
                await harness.submit(cid, "以后回答请保持简洁")
                await harness.wait_idle(cid, timeout_s=5.0)
                await mem_ext.flush()

                self.assertTrue(lock_was_free_during_llm)
                self.assertEqual(mem_ext.distiller.llm_call_count, 1)

                # Verify idempotency: re-inserting same turn_id does NOT duplicate episode
                entries = await harness.store.list_entries(cid, model_visible_only=True)
                turn1_id = entries[0].turn_id
                _ep_id, created_dup = await mem_ext.memory_store.insert_daily_episode(
                    conversation_id=cid,
                    turn_id=turn1_id,
                    category="info",
                    importance=5,
                    confidence=0.9,
                    summary="duplicate",
                    structured={},
                )
                self.assertFalse(created_dup)

                # Turn 2: preference flip -> detailed
                await harness.submit(cid, "算了，以后回答请详细展开")
                await harness.wait_idle(cid, timeout_s=5.0)
                await mem_ext.flush()

                self.assertEqual(mem_ext.distiller.llm_call_count, 2)
                active_slots = await mem_ext.memory_store.list_evergreen_slots(status="active")
                superseded_slots = await mem_ext.memory_store.list_evergreen_slots(status="superseded")
                self.assertEqual(len(active_slots), 1)
                self.assertIn("详细展开", active_slots[0]["note"])
                self.assertEqual(len(superseded_slots), 1)
                self.assertIn("简短精炼", superseded_slots[0]["note"])
                self.assertEqual(active_slots[0]["supersedes_id"], superseded_slots[0]["slot_id"])

                # Turn 3: Volatile Tail injects ONLY the new active profile (not old superseded one)
                await harness.submit(cid, "解释下异步IO")
                await harness.wait_idle(cid, timeout_s=5.0)
                last_req_tail = main_gw.requests[-1].messages[-1]["content"]
                self.assertIn("详细展开", last_req_tail)
                self.assertNotIn("简短精炼", last_req_tail)

                # Verify memory_distill system behavior recorded with model_visible=False
                traj = await harness.get_trajectory(cid, include_system=True)
                distill_nodes = [e for e in traj["entries"] if e["kind"] == "memory_distill"]
                self.assertGreaterEqual(len(distill_nodes), 2)
                self.assertTrue(all(not e["model_visible"] for e in distill_nodes))
            finally:
                await harness.close()

    async def test_t_m3_03_hybrid_fts_decay_vector_rrf_and_reflection_governance(self) -> None:
        """T-M3-03: FTS5 BM25 + 30d decay + optional vector RRF fallback; Reflection quota & negative feedback disable."""
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.sqlite")
            await store.open()
            try:
                now = time.time()
                # Recent daily episode vs 90-day-old episode with identical keywords
                ep_old, _ = await store.insert_daily_episode(
                    conversation_id="c1",
                    turn_id="t_old",
                    category="decision",
                    importance=7,
                    confidence=0.9,
                    summary="Database migration uses SQLite WAL checkpoint tuning",
                    structured={"tags": ["sqlite"]},
                    created_at=now - (90 * 86400),
                    embedding=("local-emb", [0.1, 0.9, 0.0]),
                )
                ep_new, _ = await store.insert_daily_episode(
                    conversation_id="c1",
                    turn_id="t_new",
                    category="decision",
                    importance=7,
                    confidence=0.9,
                    summary="Database migration uses SQLite WAL checkpoint tuning",
                    structured={"tags": ["sqlite"]},
                    created_at=now - (1 * 86400),
                    embedding=("local-emb", [0.9, 0.1, 0.0]),
                )

                # 1. Pure FTS5 + 30-day decay: recent episode outranks 90-day-old episode
                fts_hits = await store.search_hybrid("SQLite WAL checkpoint", now_timestamp=now)
                self.assertEqual(len(fts_hits), 2)
                self.assertEqual(fts_hits[0]["item_id"], ep_new)
                self.assertGreater(fts_hits[0]["score"], fts_hits[1]["score"])

                # 2. Vector RRF fusion: query vector strongly favoring ep_new keeps it top
                vec_hits = await store.search_hybrid(
                    "SQLite WAL", query_vector=[1.0, 0.0, 0.0], now_timestamp=now
                )
                self.assertEqual(vec_hits[0]["item_id"], ep_new)

                # 3. Reflection independent quota (max_active=2) & negative feedback auto-disable
                r1 = await store.add_reflection(
                    lesson="Always verify path before writing",
                    trigger_pattern="write_file",
                    recommendation="Check list_files first",
                    confidence=0.8,
                    importance=5,
                    tags=["files"],
                    source_conv_id="c1",
                    source_turn_id="t1",
                    max_active=2,
                )
                r2 = await store.add_reflection(
                    lesson="Run unit tests after refactor",
                    trigger_pattern="refactor",
                    recommendation="Execute unittest",
                    confidence=0.95,
                    importance=9,
                    tags=["test"],
                    source_conv_id="c1",
                    source_turn_id="t2",
                    max_active=2,
                )
                r3 = await store.add_reflection(
                    lesson="Check schema hash drift on MCP",
                    trigger_pattern="mcp",
                    recommendation="Inspect pins",
                    confidence=0.9,
                    importance=8,
                    tags=["mcp"],
                    source_conv_id="c1",
                    source_turn_id="t3",
                    max_active=2,
                )
                active_refls = await store.list_reflections(status="active")
                self.assertEqual(len(active_refls), 2)
                # Lowest utility r1 should be evicted to disabled
                active_ids = {r["reflection_id"] for r in active_refls}
                self.assertNotIn(r1, active_ids)
                self.assertIn(r2, active_ids)
                self.assertIn(r3, active_ids)

                # Two negative feedbacks disable r3
                await store.record_reflection_feedback(r3, positive=False)
                updated_r3 = await store.record_reflection_feedback(r3, positive=False)
                self.assertEqual(updated_r3["status"], "disabled")
            finally:
                await store.close()

    async def test_t_m3_04_parallel_subagents_manifest_and_3state_checks(self) -> None:
        """T-M3-04: 3 parallel delegate_subagent calls bounded by semaphore, seal manifest.json, and run PASS/FAIL/ERROR checks."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(
                tmp,
                runtime={
                    "data_dir": str(tmp / ".prine"),
                    "max_turn_tool_steps": 12,
                    "max_request_bytes": 2 * 1024 * 1024,
                    "tool_output_inline_chars": 8000,
                    "subagents": {"max_concurrent": 2, "max_steps": 5, "timeout_s": 30},
                },
            )

            in_flight_children = 0
            peak_children = 0

            async def _handler(req, on_delta, cancel_event):
                nonlocal in_flight_children, peak_children
                user_texts = " ".join(str(m.get("content", "")) for m in req.messages if m.get("role") == "user")
                # Child subagent prompt detection
                if "You are isolated worker" in user_texts:
                    in_flight_children += 1
                    peak_children = max(peak_children, in_flight_children)
                    await asyncio.sleep(0.08)
                    in_flight_children -= 1
                    if "Task: task-1" in user_texts:
                        return ModelResponse(content="ALPHA_OK")
                    if "Task: task-2" in user_texts:
                        return ModelResponse(content="BETA_NO_MATCH")
                    return ModelResponse(content="GAMMA_DONE")

                # Parent conversation
                has_tool_res = any(m.get("role") == "tool" for m in req.messages)
                if not has_tool_res:
                    return ModelResponse(
                        content="",
                        tool_calls=[
                            ToolCall(
                                call_id="s1",
                                name="delegate_subagent",
                                arguments={
                                    "task": "task-1",
                                    "checks": [
                                        {"type": "file_exists", "path": "result.md"},
                                        {"type": "contains", "path": "result.md", "text": "ALPHA_OK"},
                                    ],
                                },
                            ),
                            ToolCall(
                                call_id="s2",
                                name="delegate_subagent",
                                arguments={
                                    "task": "task-2",
                                    "checks": [
                                        {"type": "contains", "path": "result.md", "text": "EXPECTED_MISSING"},
                                    ],
                                },
                            ),
                            ToolCall(
                                call_id="s3",
                                name="delegate_subagent",
                                arguments={
                                    "task": "task-3",
                                    "checks": [
                                        {"type": "unknown_checker_type", "path": "result.md"},
                                    ],
                                },
                            ),
                        ],
                    )
                return ModelResponse(content="All 3 subagents collected.")

            gw = FauxModelGateway(handler=_handler)
            harness = await assemble_harness(
                settings,
                gateway=gw,
                enable_hitl=False,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=True,
            )
            try:
                conv = await harness.create_conversation(title="Parallel Subagents")
                cid = conv.conversation_id
                await harness.submit(cid, "Run 3 parallel subagents")
                await harness.wait_idle(cid, timeout_s=10.0)

                # Concurrency bounded by semaphore(2) while still running in parallel (>1)
                self.assertEqual(peak_children, 2)

                entries = await harness.store.list_entries(cid, model_visible_only=True)
                tool_results = [
                    e for e in entries if e.kind == "tool_result" and e.payload.get("tool_name") == "delegate_subagent"
                ]
                self.assertEqual(len(tool_results), 3)

                by_call = {e.payload["tool_call_id"]: e.payload for e in tool_results}
                # s1 -> PASS
                self.assertFalse(by_call["s1"]["is_error"])
                self.assertTrue(all(c["status"] == "PASS" for c in by_call["s1"]["structured_output"]["checks"]))
                # s2 -> FAIL
                self.assertTrue(by_call["s2"]["is_error"])
                self.assertEqual(by_call["s2"]["structured_output"]["checks"][0]["status"], "FAIL")
                # s3 -> ERROR (invalid checker type)
                self.assertTrue(by_call["s3"]["is_error"])
                self.assertEqual(by_call["s3"]["structured_output"]["checks"][0]["status"], "ERROR")

                # Verify manifest.json SHA-256 sealing & ui_details.child_conversation_id
                for cid_key in ("s1", "s2", "s3"):
                    so = by_call[cid_key]["structured_output"]
                    manifest_path = Path(so["manifest_path"])
                    self.assertTrue(manifest_path.exists())
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    self.assertTrue(any(f["path"] == "result.md" and len(f["sha256"]) == 64 for f in manifest["files"]))
                    self.assertIn("child_conversation_id", by_call[cid_key]["ui_details"])
            finally:
                await harness.close()

    async def test_t_m3_05_parent_abort_cascades_to_running_subagents(self) -> None:
        """T-M3-05: Aborting parent conversation cascades cancellation to all active child subagents."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            child_started = asyncio.Event()
            child_cancelled = asyncio.Event()
            child_conv_ids: list[str] = []

            async def _handler(req, on_delta, cancel_event):
                user_texts = " ".join(str(m.get("content", "")) for m in req.messages if m.get("role") == "user")
                if "You are isolated worker" in user_texts:
                    child_started.set()
                    try:
                        await cancel_event.wait()
                    finally:
                        child_cancelled.set()
                    raise asyncio.CancelledError("Child cancelled by parent abort")

                return ModelResponse(
                    content="",
                    tool_calls=[ToolCall(call_id="sub_hang", name="delegate_subagent", arguments={"task": "hang forever"})],
                )

            gw = FauxModelGateway(handler=_handler)
            harness = await assemble_harness(
                settings,
                gateway=gw,
                enable_hitl=False,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=True,
            )
            try:
                conv = await harness.create_conversation(title="Cascade Abort")
                cid = conv.conversation_id
                await harness.submit(cid, "Spawn hanging subagent")
                await asyncio.wait_for(child_started.wait(), timeout=5.0)

                # Capture child conversation record
                all_convs = await harness.list_conversations(include_children=True)
                child_conv_ids = [c.conversation_id for c in all_convs if c.parent_id == cid]
                self.assertEqual(len(child_conv_ids), 1)

                # Abort parent -> must cascade to child!
                await harness.abort(cid)
                await asyncio.wait_for(child_cancelled.wait(), timeout=3.0)

                parent_st = await harness.store.get_conversation(cid)
                child_st = await harness.store.get_conversation(child_conv_ids[0])
                self.assertEqual(parent_st.status, "cancelled")
                self.assertEqual(child_st.status, "cancelled")
            finally:
                await harness.close()

    async def test_t_m3_06_evaluation_runner_dry_run_and_faux_regression(self) -> None:
        """T-M3-06: Upgraded evaluation/ runner loads all suites and passes offline Faux regression via public PrineHarness API."""
        repo_root = Path(__file__).resolve().parents[2]
        case_dir = repo_root / "evaluation" / "cases"
        all_cases = load_cases(case_dir, ["smoke", "memory", "subagents"])
        self.assertGreaterEqual(len(all_cases), 5)

        smoke_and_sub = load_cases(case_dir, ["smoke", "subagents"])
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            outcomes = await run_suite_async(
                smoke_and_sub,
                settings=settings,
                use_faux=True,
                use_llm_judge=False,
            )
            self.assertEqual(len(outcomes), len(smoke_and_sub))
            for o in outcomes:
                self.assertTrue(o.passed, f"Eval case failed: {o.case.id} -> {o.to_json()}")


if __name__ == "__main__":
    unittest.main()
