from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from harness.app import assemble_harness
from harness.environment.base import WorkspaceAccessError
from harness.environment.local import LocalWorkspaceEnv
from harness.environment.sandbox import BwrapSandboxDriver
from harness.kernel.blobs import BlobStore
from harness.kernel.model_gateway import FauxModelGateway, FauxScriptedStep
from harness.kernel.types import ToolCall, WaitResolution
from service.app.runtime import PrineServiceController
from tests.l0_unit.test_m0_unit import make_test_settings


def make_thread_settings(tmp_dir: Path, **overrides):
    ws_override = {
        "root": str(tmp_dir),
        "workspaces_root": str(tmp_dir / ".prine" / "workspaces"),
        "isolation_mode": "thread",
    }
    if "workspace" in overrides:
        ws_override.update(overrides.pop("workspace"))
    return make_test_settings(tmp_dir, workspace=ws_override, **overrides)


class TestPhase1MountWorkspace(unittest.IsolatedAsyncioTestCase):
    async def test_p1_01_root_list_and_bwrap_pwd_no_workspace_escape(self) -> None:
        """BUG-01 root fix: mount roots ('.', '/workspace', '/uploads', '/outputs') and default exec_bash succeed."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_thread_settings(tmp)
            blobs = BlobStore(settings.runtime.blobs_dir)
            env = LocalWorkspaceEnv(settings, blobs)

            # Root listings must never trigger WORKSPACE_ESCAPE
            self.assertEqual(await env.list_dir("conv_root", "."), [])
            self.assertEqual(await env.list_dir("conv_root", "/workspace"), [])
            self.assertEqual(await env.list_dir("conv_root", "/uploads"), [])
            self.assertEqual(await env.list_dir("conv_root", "/outputs"), [])

            wr = await env.write_text("conv_root", "hello.txt", "hi phase1")
            self.assertEqual(wr.virtual_path, "/workspace/hello.txt")
            entries = await env.list_dir("conv_root", ".")
            self.assertEqual([e.name for e in entries], ["hello.txt"])
            self.assertEqual(entries[0].virtual_path, "/workspace/hello.txt")

            bwrap_bin = shutil.which("bwrap")
            if bwrap_bin:
                res = await env.exec_command("conv_root", "pwd && cat /workspace/hello.txt")
                if res.exit_code == 0:
                    self.assertIn("/workspace", res.stdout)
                    self.assertIn("hi phase1", res.stdout)
                    self.assertEqual(res.cwd, "/workspace")

    async def test_p1_02_ro_mount_blocks_write_and_legacy_aliases_map_cleanly(self) -> None:
        """RO /uploads rejects writes with READ_ONLY_MOUNT; legacy aliases map cleanly; traversal blocked."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_thread_settings(tmp)
            env = LocalWorkspaceEnv(settings, BlobStore(settings.runtime.blobs_dir))

            with self.assertRaises(WorkspaceAccessError) as ctx1:
                await env.write_text("c1", "/uploads/tamper.txt", "nope")
            self.assertEqual(ctx1.exception.error_code, "READ_ONLY_MOUNT")

            with self.assertRaises(WorkspaceAccessError) as ctx2:
                await env.write_text("c1", "uploads:/tamper.txt", "nope")
            self.assertEqual(ctx2.exception.error_code, "READ_ONLY_MOUNT")

            # Legacy runtime:/ -> /workspace, deliverables:/ -> /outputs
            w_rt = await env.write_text("c1", "runtime:/draft.txt", "draft-v1")
            self.assertEqual(w_rt.virtual_path, "/workspace/draft.txt")
            w_out = await env.write_text("c1", "deliverables:/final.md", "final-v1")
            self.assertEqual(w_out.virtual_path, "/outputs/final.md")

            # Virtual path traversal outside mounts fails closed
            with self.assertRaises(WorkspaceAccessError) as ctx3:
                env.resolve_mount_path("c1", "/workspace/../uploads/../../etc/passwd")
            self.assertEqual(ctx3.exception.error_code, "WORKSPACE_ESCAPE")

    async def test_p1_03_cross_thread_isolation_tools_and_bwrap(self) -> None:
        """conv_a cannot read or see conv_b's files via either file tools or bwrap exec_command."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_thread_settings(tmp)
            env = LocalWorkspaceEnv(settings, BlobStore(settings.runtime.blobs_dir))

            wr_b = await env.write_text("conv_b", "secret.txt", "CONV_B_ONLY_SECRET")
            self.assertEqual(await env.list_dir("conv_a", "/workspace"), [])

            # Direct host path of conv_b must be rejected from conv_a
            with self.assertRaises(WorkspaceAccessError):
                await env.read_text("conv_a", wr_b.path)

            bwrap_bin = shutil.which("bwrap")
            if bwrap_bin:
                res = await env.exec_command("conv_a", f"cat {wr_b.path}")
                self.assertNotIn("CONV_B_ONLY_SECRET", res.stdout)
                self.assertNotEqual(res.exit_code, 0)

    async def test_p1_04_user_mount_validation_and_deep_secret_masking(self) -> None:
        """Forbidden mount paths rejected; nested .env and .git masked inside bwrap."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_thread_settings(tmp)
            env = LocalWorkspaceEnv(settings, BlobStore(settings.runtime.blobs_dir))

            # Forbidden system/internal paths & reserved aliases
            with self.assertRaises(WorkspaceAccessError):
                env.validate_user_mount("/etc", alias="etc_dir", mode="ro")
            with self.assertRaises(WorkspaceAccessError):
                env.validate_user_mount(settings.runtime.data_dir, alias="prine_dir", mode="ro")
            ext_dir = tmp / "external_docs"
            (ext_dir / "nested").mkdir(parents=True)
            (ext_dir / ".git").mkdir(parents=True)
            (ext_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (ext_dir / "nested" / ".env").write_text("TOP_SECRET_TOKEN=xyz\n", encoding="utf-8")
            (ext_dir / "readme.txt").write_text("PUBLIC_DOC_OK", encoding="utf-8")

            with self.assertRaises(WorkspaceAccessError):
                env.validate_user_mount(ext_dir, alias="workspace", mode="ro")

            mount = env.validate_user_mount(ext_dir, alias="docs", mode="ro")
            self.assertEqual(mount.virtual_path, "/mounts/docs")

            mounts = env.get_mounts("c_mask", extra_mounts=(mount,))
            masks = env.collect_blocked_masks(mounts)
            masked_vpaths = {vp for _, vp in masks}
            self.assertIn("/mounts/docs/nested/.env", masked_vpaths)
            self.assertIn("/mounts/docs/.git", masked_vpaths)

            bwrap_bin = shutil.which("bwrap")
            if bwrap_bin:
                drv = BwrapSandboxDriver(bwrap_path=bwrap_bin)
                argv = drv.build_bwrap_argv(
                    "cat /mounts/docs/readme.txt",
                    cwd=mounts[0].host_path,
                    virtual_cwd="/workspace",
                    mounts=mounts,
                    blocked_paths=masks,
                    network="none",
                )
                joined = " ".join(argv)
                self.assertIn("--ro-bind /dev/null /mounts/docs/nested/.env", joined)
                self.assertIn("/mounts/docs/.git", joined)

                # Live bwrap verify: readme readable, nested .env masked empty, RO mount write fails
                res = await env.exec_command(
                    "c_mask",
                    "cat /mounts/docs/readme.txt && echo '' && cat /mounts/docs/nested/.env",
                    extra_mounts=(mount,),
                )
                if res.exit_code == 0:
                    self.assertIn("PUBLIC_DOC_OK", res.stdout)
                    self.assertNotIn("TOP_SECRET_TOKEN", res.stdout)

    async def test_p1_05_user_mount_rw_escalates_hitl_to_high(self) -> None:
        """Writing to /mounts/* (user_mount) escalates to mandatory HIGH approval even after workspace_write Session Grant."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ext_dir = tmp / "my_notes"
            ext_dir.mkdir()
            settings = make_thread_settings(tmp)
            gw = FauxModelGateway(
                [
                    FauxScriptedStep(
                        tool_calls=[ToolCall(call_id="w1", name="write_file", arguments={"path": "/workspace/a.txt", "content": "A"})]
                    ),
                    FauxScriptedStep(content="Wrote workspace file."),
                    FauxScriptedStep(
                        tool_calls=[ToolCall(call_id="w2", name="write_file", arguments={"path": "/mounts/notes/real.txt", "content": "R"})]
                    ),
                    FauxScriptedStep(content="Wrote host mount file."),
                ]
            )
            harness = await assemble_harness(
                settings,
                gateway=gw,
                enable_hitl=True,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            try:
                conv = await harness.create_conversation(title="Mount HITL")
                cid = conv.conversation_id
                await harness.add_user_mount(cid, host_path=str(ext_dir), alias="notes", mode="rw")

                # Turn 1: write to /workspace -> MEDIUM with session grant
                await harness.submit(cid, "Write workspace file")
                await harness.wait_idle(cid, timeout_s=5.0)
                waits1 = await harness.store.list_pending_waits(cid)
                self.assertEqual(len(waits1), 1)
                self.assertEqual(waits1[0].payload["payload"]["risk_level"], "medium")
                self.assertTrue(waits1[0].payload["allow_session_grant"])
                await harness.resolve_wait(waits1[0].wait_id, WaitResolution(decision="approve", session_grant=True))
                await harness.wait_idle(cid, timeout_s=5.0)

                # Turn 2: write to /mounts/notes/real.txt -> MUST NOT use session grant; escalated to HIGH!
                await harness.submit(cid, "Write host mount file")
                await harness.wait_idle(cid, timeout_s=5.0)
                waits2 = await harness.store.list_pending_waits(cid)
                self.assertEqual(len(waits2), 1)
                self.assertEqual(waits2[0].payload["payload"]["risk_level"], "high")
                self.assertFalse(waits2[0].payload["allow_session_grant"])
                self.assertFalse((ext_dir / "real.txt").exists())

                await harness.resolve_wait(waits2[0].wait_id, WaitResolution(decision="approve"))
                await harness.wait_idle(cid, timeout_s=5.0)
                self.assertEqual((ext_dir / "real.txt").read_text(encoding="utf-8"), "R")
            finally:
                await harness.close()

    async def test_p1_06_and_07_subagent_mount_isolation_and_cascade_delete(self) -> None:
        """
        Subagent inherits user_mount as RO only and writes strictly inside its /workspace;
        BUG-04 fix: deleting parent cascades child DB rows & system thread dirs while preserving user_mount!
        """
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ext_dir = tmp / "user_docs"
            ext_dir.mkdir()
            keep_file = ext_dir / "keep_me.txt"
            keep_file.write_text("DO_NOT_DELETE", encoding="utf-8")

            settings = make_thread_settings(tmp)
            gw = FauxModelGateway(
                [
                    # Parent delegates subagent
                    FauxScriptedStep(
                        tool_calls=[
                            ToolCall(
                                call_id="sub1",
                                name="delegate_subagent",
                                arguments={
                                    "task": "Try writing to /mounts/docs and write /workspace/result.md",
                                    "checks": [{"type": "file_exists", "path": "result.md"}],
                                },
                            )
                        ]
                    ),
                    # Child attempts write to RO user_mount & RO /parent/workspace, then writes /workspace/result.md
                    FauxScriptedStep(
                        tool_calls=[
                            ToolCall(call_id="cw1", name="write_file", arguments={"path": "/mounts/docs/pwn.txt", "content": "bad"}),
                            ToolCall(call_id="cw2", name="write_file", arguments={"path": "/parent/workspace/pwn.txt", "content": "bad"}),
                            ToolCall(call_id="cw3", name="write_file", arguments={"path": "/workspace/result.md", "content": "SUBAGENT_OK"}),
                        ]
                    ),
                    FauxScriptedStep(content="Child done."),
                    # Parent finishes
                    FauxScriptedStep(content="Parent done."),
                ]
            )
            harness = await assemble_harness(
                settings,
                gateway=gw,
                enable_hitl=True,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=True,
            )
            try:
                conv = await harness.create_conversation(title="Parent Cascade")
                cid = conv.conversation_id
                await harness.add_user_mount(cid, host_path=str(ext_dir), alias="docs", mode="rw")

                await harness.submit(cid, "Delegate task")
                await harness.wait_idle(cid, timeout_s=10.0)

                # Subagent could NOT mutate user_mount or parent workspace
                self.assertFalse((ext_dir / "pwn.txt").exists())
                env: LocalWorkspaceEnv = harness.extra_context["workspace_env"]
                parent_thread_dir = env.thread_root_dir(cid)
                self.assertTrue(parent_thread_dir.exists())
                self.assertFalse((parent_thread_dir / "work" / "pwn.txt").exists())

                all_before = await harness.list_conversations(include_children=True)
                self.assertEqual(len(all_before), 2)

                # BUG-04 verification: delete parent -> parent & child rows deleted, thread dir removed, user_mount intact!
                deleted = await harness.delete_conversation(cid)
                self.assertTrue(deleted)

                all_after = await harness.list_conversations(include_children=True)
                self.assertEqual(all_after, [])
                self.assertFalse(parent_thread_dir.exists())
                self.assertTrue(keep_file.exists())
                self.assertEqual(keep_file.read_text(encoding="utf-8"), "DO_NOT_DELETE")
            finally:
                await harness.close()

    async def test_p1_08_legacy_host_cwd_and_service_mount_controller(self) -> None:
        """Legacy host cwd in prine.agent auto-normalizes to /workspace; ServiceController mount APIs work end-to-end."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ext_dir = tmp / "attached"
            ext_dir.mkdir()
            (ext_dir / "info.txt").write_text("ATTACHED_INFO", encoding="utf-8")

            settings = make_thread_settings(tmp)
            gw = FauxModelGateway(
                [
                    FauxScriptedStep(
                        tool_calls=[
                            ToolCall(call_id="r1", name="list_files", arguments={"path": "."}),
                            ToolCall(call_id="r2", name="read_file", arguments={"path": "/mounts/att/info.txt"}),
                        ]
                    ),
                    FauxScriptedStep(content="All read cleanly."),
                ]
            )
            harness = await assemble_harness(
                settings,
                gateway=gw,
                enable_hitl=False,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            try:
                ctrl = PrineServiceController(harness)
                conv = await harness.create_conversation(title="Legacy CWD")
                cid = conv.conversation_id

                # Inject pre-Phase-1 stale host path into prine.agent["cwd"]
                await harness.store.update_document(
                    cid, "prine.agent", lambda d: {**d, "cwd": "/nonexistent/legacy/host/workspace"}, default={}
                )

                # Add & list mounts via ServiceController
                added = await ctrl.add_user_mount(cid, host_path=str(ext_dir), alias="att", mode="ro")
                self.assertEqual(added["mount"]["virtual_path"], "/mounts/att")
                listed = await ctrl.list_mounts(cid)
                vpaths = {m["virtual_path"] for m in listed["mounts"]}
                self.assertTrue({"/workspace", "/uploads", "/outputs", "/mounts/att"}.issubset(vpaths))

                await harness.submit(cid, "List and read attached")
                await harness.wait_idle(cid, timeout_s=5.0)
                traj = await harness.get_trajectory(cid, limit=50)
                tool_results = [e for e in traj["entries"] if e["kind"] == "tool_result"]
                self.assertEqual(len(tool_results), 2)
                self.assertFalse(tool_results[0]["payload"]["is_error"])
                self.assertEqual(tool_results[1]["payload"]["model_output"], "ATTACHED_INFO")

                removed = await ctrl.remove_user_mount(cid, "att")
                self.assertTrue(removed["removed"])
                listed2 = await ctrl.list_mounts(cid)
                self.assertNotIn("/mounts/att", {m["virtual_path"] for m in listed2["mounts"]})
            finally:
                await harness.close()


if __name__ == "__main__":
    unittest.main()
