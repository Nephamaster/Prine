from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from harness.config.settings import PrineSettings, SandboxConfig
from harness.environment.base import SandboxUnavailableError, WorkspaceAccessError
from harness.environment.local import LocalWorkspaceEnv
from harness.environment.sandbox import BwrapSandboxDriver, select_sandbox_driver
from harness.kernel.blobs import BlobStore
from harness.kernel.context import choose_compaction_boundary
from harness.kernel.registry import ExtensionRegistry, ExtensionScope, PromptSection
from harness.kernel.store import EventBus
from harness.kernel.types import Entry, RuntimeEvent, ToolResult, ToolSpec


def make_test_settings(tmp_dir: Path, **overrides) -> PrineSettings:
    raw = {
        "config_version": 3,
        "model": {"id": "faux-model", "base_url": "http://localhost:9999/v1"},
        "workspace": {
            "root": str(tmp_dir),
            "allowed_roots": [str(tmp_dir / "workspace")],
            "default_working_directory": str(tmp_dir / "workspace"),
            "uploads_root": str(tmp_dir / "workspace" / "uploads"),
            "runtime_root": str(tmp_dir / "workspace" / "runtime"),
            "deliverables_root": str(tmp_dir / "workspace" / "deliverables"),
        },
        "runtime": {
            "data_dir": str(tmp_dir / ".prine"),
            "max_turn_tool_steps": 12,
            "max_request_bytes": 2 * 1024 * 1024,
            "tool_output_inline_chars": 8000,
        },
        "governance": {
            "approval_mode": "policy",
            "bash_enabled": True,
            "sandbox": {
                "driver": "auto",
                "network": "none",
                "allow_unsandboxed_fallback": False,
            },
        },
        "agent": {"soul_path": str(tmp_dir / "soul.md")},
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(raw.get(k), dict):
            raw[k].update(v)
        else:
            raw[k] = v
    return PrineSettings.from_dict(raw, base_dir=tmp_dir)


class TestM0Unit(unittest.IsolatedAsyncioTestCase):
    def test_config_v3_and_profiles_load(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        default_cfg = PrineSettings.load(repo_root / "config.example.yaml", profile="default")
        readonly_cfg = PrineSettings.load(repo_root / "config.example.yaml", profile="readonly")
        eval_cfg = PrineSettings.load(repo_root / "config.example.yaml", profile="eval")

        self.assertEqual(default_cfg.config_version, 3)
        self.assertTrue(default_cfg.governance.bash_enabled)
        self.assertFalse(readonly_cfg.governance.bash_enabled)
        self.assertEqual(readonly_cfg.governance.approval_mode, "always")
        self.assertFalse(eval_cfg.memory.enabled)
        self.assertFalse(eval_cfg.mcp.enabled)

    async def test_t_m0_03_path_traversal_and_symlink_escape_blocked(self) -> None:
        """T-M0-03: Block path traversal (../../.env) and symlink escape."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            outside_secret = tmp / "outside_secret.txt"
            outside_secret.write_text("TOP_SECRET", encoding="utf-8")
            (tmp / ".env").write_text("API_KEY=secret", encoding="utf-8")

            settings = make_test_settings(tmp)
            blobs = BlobStore(settings.runtime.blobs_dir)
            env = LocalWorkspaceEnv(settings, blobs)

            ws_dir = settings.workspace.default_working_directory
            (ws_dir / ".env").write_text("LOCAL_SECRET=1", encoding="utf-8")
            (ws_dir / "private.pem").write_text("KEY", encoding="utf-8")
            symlink_escape = ws_dir / "escape_link.txt"
            os.symlink(outside_secret, symlink_escape)

            # 1. Path traversal outside workspace
            with self.assertRaises(WorkspaceAccessError):
                env.resolve_path("t1", "../../.env")

            # 2. Secret file inside workspace
            with self.assertRaises(WorkspaceAccessError):
                env.resolve_path("t1", ".env")
            with self.assertRaises(WorkspaceAccessError):
                env.resolve_path("t1", "private.pem")

            # 3. Symlink escape
            with self.assertRaises(WorkspaceAccessError):
                await env.read_text("t1", "escape_link.txt")

    async def test_t_m0_04_literal_preservation_and_exact_rollback(self) -> None:
        """T-M0-04: edit_file and write_file preserve \\n/\\t literals; rollback_file restores exact bytes."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            blobs = BlobStore(settings.runtime.blobs_dir)
            env = LocalWorkspaceEnv(settings, blobs)

            original_code = 'def greet():\n    return "line1\\nline2\\tcol"\n'
            wr1 = await env.write_text("t1", "sample.py", original_code)
            target = Path(wr1.path)
            self.assertEqual(target.read_text(encoding="utf-8"), original_code)
            self.assertFalse(wr1.existed_before)

            # Edit keeping \n and \t literals intact
            wr2 = await env.edit_text(
                "t1",
                "sample.py",
                '"line1\\nline2\\tcol"',
                '"updated\\nline2\\tcol"',
            )
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                'def greet():\n    return "updated\\nline2\\tcol"\n',
            )
            self.assertTrue(wr2.existed_before)

            # Rollback edit restores exact original bytes
            rb1 = await env.rollback_file("t1", wr2.snapshot_id)
            self.assertEqual(rb1.action, "restored")
            self.assertEqual(target.read_text(encoding="utf-8"), original_code)

            # Rollback initial creation deletes file
            rb2 = await env.rollback_file("t1", wr1.snapshot_id)
            self.assertEqual(rb2.action, "deleted")
            self.assertFalse(target.exists())

    async def test_t_m0_09_disposable_scope_and_scoped_view_isolation(self) -> None:
        """T-M0-09: DisposableScope uninstall/reload leaves zero tools/listeners; ScopedView isolates sessions."""
        bus = EventBus()
        reg = ExtensionRegistry(event_bus=bus)
        received: list[RuntimeEvent] = []

        class ExtA:
            name = "ext_a"

            def __init__(self, version: int) -> None:
                self.version = version

            async def setup(self, scope: ExtensionScope) -> None:
                scope.register_tool(
                    ToolSpec(
                        name="tool_a",
                        category="search",
                        description=f"v{self.version}",
                        parameters_schema={"type": "object", "properties": {}},
                    ),
                    lambda ctx, args: asyncio.sleep(0, result=ToolResult(model_output=f"v{self.version}")),
                )
                scope.register_prompt_section(
                    PromptSection(section_id="sec_a", title="A", content=f"A-{self.version}", stability="static")
                )
                scope.add_event_listener(lambda ev: received.append(ev))

        class ExtB:
            name = "ext_b"

            async def setup(self, scope: ExtensionScope) -> None:
                scope.register_tool(
                    ToolSpec(
                        name="tool_b",
                        category="search",
                        description="b",
                        parameters_schema={"type": "object", "properties": {}},
                    ),
                    lambda ctx, args: asyncio.sleep(0, result=ToolResult(model_output="b")),
                )

        await reg.install(ExtA(1))
        await reg.install(ExtB())
        self.assertEqual(bus.listener_count(), 1)

        # ScopedView isolation: session 1 sees only ext_a, session 2 sees only ext_b
        view_a = reg.view(allowed_extensions={"ext_a"})
        view_b = reg.view(allowed_extensions={"ext_b"})
        self.assertIn("tool_a", view_a.tools)
        self.assertNotIn("tool_b", view_a.tools)
        self.assertIn("tool_b", view_b.tools)
        self.assertNotIn("tool_a", view_b.tools)

        # Reload ext_a: old listener disposed, new listener registered -> count stays 1!
        await reg.reload(ExtA(2))
        self.assertEqual(bus.listener_count(), 1)
        self.assertEqual(reg.view().get_tool("tool_a").spec.description, "v2")

        # Uninstall ext_a: zero residual tools, sections, or listeners
        await reg.uninstall("ext_a")
        self.assertEqual(bus.listener_count(), 0)
        self.assertIsNone(reg.view().get_tool("tool_a"))
        self.assertEqual(len(reg.view().static_sections()), 0)

        # Snapshot captured before uninstall remains intact for in-flight turns
        self.assertEqual(view_a.get_tool("tool_a").spec.description, "v1")

    async def test_t_m0_10_sandbox_fail_closed_and_bwrap_isolation(self) -> None:
        """T-M0-10: Missing bwrap fails closed by default; bwrap isolates outside host files."""
        # 1. Fail-closed when bwrap binary is missing and allow_unsandboxed_fallback=False
        with self.assertRaises(SandboxUnavailableError):
            select_sandbox_driver(
                SandboxConfig(driver="auto", network="none", allow_unsandboxed_fallback=False),
                bwrap_path="",
            )
        with self.assertRaises(SandboxUnavailableError):
            select_sandbox_driver(
                SandboxConfig(driver="bwrap", network="none", allow_unsandboxed_fallback=True),
                bwrap_path="",
            )

        # 2. Explicit fallback selects HostProcessDriver
        host_drv = select_sandbox_driver(
            SandboxConfig(driver="auto", network="none", allow_unsandboxed_fallback=True),
            bwrap_path="",
        )
        self.assertEqual(host_drv.mode, "host")

        # 3. Verify BwrapSandboxDriver argument structure & live isolation if kernel permits userns
        bwrap_bin = shutil.which("bwrap")
        if bwrap_bin:
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                ws = tmp / "workspace"
                ws.mkdir()
                outside = tmp / "secret_host_file.txt"
                outside.write_text("HOST_ONLY_SECRET", encoding="utf-8")

                drv = BwrapSandboxDriver(bwrap_path=bwrap_bin)
                argv = drv.build_bwrap_argv(
                    "ls",
                    cwd=ws,
                    allowed_roots=(ws,),
                    blocked_paths=(ws / ".env",),
                    network="none",
                )
                self.assertIn("--unshare-net", argv)
                self.assertIn("--die-with-parent", argv)
                self.assertIn("--tmpfs", argv)

                # Run live bwrap command trying to read outside file
                res = await drv.execute(
                    f"cat {outside}",
                    cwd=ws,
                    allowed_roots=(ws,),
                    blocked_paths=(),
                    network="none",
                    timeout_s=5.0,
                    cancel_event=asyncio.Event(),
                )
                # Either bwrap ran and blocked access (non-zero exit, secret absent)
                # or nested sandbox denied bwrap creation (still fail-closed, secret absent)
                self.assertNotIn("HOST_ONLY_SECRET", res.stdout)
                self.assertNotEqual(res.exit_code, 0)

    def test_region_boundary_never_splits_tool_pair(self) -> None:
        """Unit check for Region-Boundary Compaction invariant."""
        def _e(seq: int, kind: str, payload: dict) -> Entry:
            return Entry(
                seq=seq,
                entry_id=f"e{seq}",
                conversation_id="c1",
                turn_id="t1",
                parent_entry_id=None,
                parent_tool_call_id=None,
                kind=kind,  # type: ignore[arg-type]
                payload=payload,
                meta={},
                model_visible=True,
                created_at=float(seq),
            )

        entries = [
            _e(1, "user", {"content": "u1"}),
            _e(2, "assistant", {"content": "", "tool_calls": [{"call_id": "tc1", "name": "read_file", "arguments": {}}]}),
            _e(3, "tool_result", {"tool_call_id": "tc1", "tool_name": "read_file", "model_output": "ok"}),
            _e(4, "assistant", {"content": "a1"}),
            _e(5, "user", {"content": "u2"}),
            _e(6, "assistant", {"content": "", "tool_calls": [{"call_id": "tc2", "name": "list_files", "arguments": {}}, {"call_id": "tc3", "name": "read_file", "arguments": {}}]}),
            _e(7, "tool_result", {"tool_call_id": "tc2", "tool_name": "list_files", "model_output": "ok2"}),
            _e(8, "tool_result", {"tool_call_id": "tc3", "tool_name": "read_file", "model_output": "ok3"}),
            _e(9, "assistant", {"content": "a2"}),
        ]

        # keep_recent_entries=2 would naively cut at seq 7 (splitting seq 6,7,8)!
        # Region-Boundary must keep the entire region [6,7,8] together with [9].
        to_compact, to_keep, covers_until = choose_compaction_boundary(entries, keep_recent_entries=2)
        self.assertEqual(covers_until, 5)
        self.assertEqual([e.seq for e in to_compact], [1, 2, 3, 4, 5])
        self.assertEqual([e.seq for e in to_keep], [6, 7, 8, 9])

    async def test_empty_content_ref_ignored_for_strict_schemas(self) -> None:
        """OpenAI strict schemas often supply content_ref='' alongside content; must not raise REF_ACCESS_DENIED."""
        from harness.kernel.store import RuntimeStore
        from harness.kernel.tool_runtime import ToolRuntime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            store = RuntimeStore(tmp / "rt.sqlite", event_bus=EventBus())
            await store.open()
            blobs = BlobStore(tmp / "blobs")
            rt = ToolRuntime(settings, store, blobs)
            new_args, refs, err = await rt._dereference_args(
                "conv_1",
                {"path": "runtime:/a.md", "content": "hello", "content_ref": ""},
                max_bytes=1024,
            )
            self.assertIsNone(err)
            self.assertEqual(refs, [])
            self.assertEqual(new_args["content"], "hello")
            self.assertNotIn("content_ref", new_args)

            # Non-empty invalid ref must still fail closed with REF_ACCESS_DENIED
            _, _, err2 = await rt._dereference_args(
                "conv_1",
                {"path": "runtime:/a.md", "content": "", "content_ref": "nonexistent"},
                max_bytes=1024,
            )
            self.assertIsNotNone(err2)
            self.assertTrue(err2.startswith("REF_ACCESS_DENIED:"))
            await store.close()

    async def test_mcp_error_formatting_and_sdk_v2_compatibility(self) -> None:
        """BUG-02 regression: unwrap ExceptionGroup, handle empty TimeoutError, support mcp 2.x input_schema/is_error."""
        from contextlib import asynccontextmanager
        from types import SimpleNamespace
        from harness.extensions.mcp import McpServerConfig, OfficialMcpClientBackend, _format_mcp_error

        # ExceptionGroup unwrapping + empty TimeoutError formatting
        eg = ExceptionGroup("unhandled errors in a TaskGroup", [AttributeError("bad attr"), TimeoutError()])
        formatted = _format_mcp_error(eg)
        self.assertIn("AttributeError: bad attr", formatted)
        self.assertIn("TimeoutError", formatted)
        self.assertNotIn("TimeoutError: ", formatted)

        # OfficialMcpClientBackend supports both mcp 2.x (input_schema/is_error) and 1.x (inputSchema/isError)
        class _FakeSession:
            async def list_tools(self):
                return SimpleNamespace(
                    tools=[
                        SimpleNamespace(name="v2_tool", description="v2", input_schema={"type": "object", "properties": {"a": {"type": "string"}}}),
                        SimpleNamespace(name="v1_tool", description="v1", inputSchema={"type": "object", "properties": {"b": {"type": "integer"}}}),
                    ]
                )

            async def call_tool(self, tool_name, arguments):
                if tool_name == "v2_tool":
                    return SimpleNamespace(content=[SimpleNamespace(text="ok")], is_error=True)
                return SimpleNamespace(content=[SimpleNamespace(text="ok")], isError=True)

        class _StubBackend(OfficialMcpClientBackend):
            @asynccontextmanager
            async def _open_session(self, server):
                yield _FakeSession()

        backend = _StubBackend()
        srv = McpServerConfig(name="stub", transport="stdio", command="python")
        tools = await backend.list_tools(srv)
        self.assertEqual([t.name for t in tools], ["v2_tool", "v1_tool"])
        self.assertIn("a", tools[0].input_schema["properties"])
        self.assertIn("b", tools[1].input_schema["properties"])
        self.assertTrue((await backend.call_tool(srv, "v2_tool", {}))["is_error"])
        self.assertTrue((await backend.call_tool(srv, "v1_tool", {}))["is_error"])

    async def test_update_model_settings_rejects_malformed_url_and_bounds(self) -> None:
        """BUG-03 regression: reject malformed base_url, out-of-range temperature, and non-positive max_output_tokens."""
        from harness.app import assemble_harness
        from harness.kernel.model_gateway import FauxModelGateway

        with tempfile.TemporaryDirectory() as td:
            settings = make_test_settings(Path(td))
            harness = await assemble_harness(
                settings,
                gateway=FauxModelGateway([]),
                enable_hitl=False,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            try:
                for bad_url in ("not-a-valid-url", "ftp://example.com/v1", "https://api.example.com/v1 extra"):
                    with self.assertRaises(ValueError):
                        await harness.update_model_settings(base_url=bad_url)
                for bad_temp in (-0.1, -99.0, 2.5, float("nan"), float("inf")):
                    with self.assertRaises(ValueError):
                        await harness.update_model_settings(temperature=bad_temp)
                for bad_max_out in (0, -50):
                    with self.assertRaises(ValueError):
                        await harness.update_model_settings(max_output_tokens=bad_max_out)
                # Valid update must still succeed
                ok = await harness.update_model_settings(
                    base_url="https://api.openai.com/v1",
                    temperature=0.7,
                    max_output_tokens=4096,
                )
                self.assertEqual(ok["temperature"], 0.7)
                self.assertEqual(ok["max_output_tokens"], 4096)
            finally:
                await harness.close()

    async def test_subagent_worker_counter_avoids_overwrite_after_restart(self) -> None:
        """BUG-12a regression: _next_worker_dir scans disk so restarts do not reuse worker_001."""
        from harness.extensions.subagents import SubagentExtension
        from harness.app import assemble_harness
        from harness.kernel.model_gateway import FauxModelGateway

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            settings = make_test_settings(tmp)
            blobs = BlobStore(tmp / "blobs")
            env = LocalWorkspaceEnv(settings, blobs)
            harness = await assemble_harness(
                settings,
                gateway=FauxModelGateway([]),
                enable_hitl=False,
                enable_telemetry=False,
                enable_skills=False,
                enable_mcp=False,
                enable_memory=False,
                enable_subagents=False,
            )
            try:
                ext1 = SubagentExtension(harness, env)
                w1, d1 = ext1._next_worker_dir("conv_restart_test")
                self.assertEqual(w1, "worker_001")
                (d1 / "result.md").write_text("first run", encoding="utf-8")

                # Simulate server restart with fresh SubagentExtension instance (_worker_counter=0)
                ext2 = SubagentExtension(harness, env)
                w2, d2 = ext2._next_worker_dir("conv_restart_test")
                self.assertEqual(w2, "worker_002")
                self.assertNotEqual(d1, d2)
                self.assertEqual((d1 / "result.md").read_text(encoding="utf-8"), "first run")
            finally:
                await harness.close()


if __name__ == "__main__":
    unittest.main()
