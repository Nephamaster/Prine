from __future__ import annotations

from typing import Any

from ..environment.base import MountSpec, SandboxUnavailableError, WorkspaceAccessError
from ..environment.local import LocalWorkspaceEnv
from ..kernel.registry import ExtensionHooks, ExtensionScope, PromptSection
from ..kernel.tool_runtime import ToolExecutionContext
from ..kernel.types import ToolResult, ToolSpec


class WorkspaceExtension:
    """
    Exposes controlled workspace tools delegated to LocalWorkspaceEnv (Mount-Based POSIX view):
      - list_files, read_file, search_in_files (parallel, replay='safe', risk='low')
      - edit_file, write_file, rollback_file, change_cwd (sequential, replay='none', risk='medium';
        writes to user_mount are escalated to 'high' by GovernanceHitlExtension)
      - write_final_file, exec_bash (sequential, replay='none', risk='high')
    """

    name = "workspace"

    def __init__(self, env: LocalWorkspaceEnv) -> None:
        self.env = env
        self._turn_mount_notes: dict[str, str] = {}

    async def setup(self, scope: ExtensionScope) -> None:
        scope.register_prompt_section(
            PromptSection(
                section_id="workspace.aliases",
                title="Workspace Filesystem",
                content=(
                    "- All file tools and `exec_bash` share the same canonical POSIX path view:\n"
                    "  - `/workspace` (RW, default working directory): thread-isolated working files & scripts\n"
                    "  - `/uploads` (RO): user-uploaded reference files (read-only)\n"
                    "  - `/outputs` (RW): final user deliverables\n"
                    "  - `/mounts/<alias>` (RO/RW): user-authorized host folders when attached\n"
                    "- Use `edit_file` / `write_file` for workspace changes (auto-snapshotted for `rollback_file`); "
                    "use `write_final_file` for final deliverables under `/outputs`."
                ),
                stability="static",
                order=30,
            )
        )

        scope.register_prompt_section(
            PromptSection(
                section_id="workspace.dynamic_mounts",
                title="Attached Host Mounts",
                content=lambda ctx: self._turn_mount_notes.get(ctx.conversation_id, ""),
                stability="volatile",
                order=25,
            )
        )

        scope.register_hooks(ExtensionHooks(prepare_request=self._on_prepare_request))

        scope.register_tool(
            ToolSpec(
                name="list_files",
                category="search",
                description="List files and subdirectories inside a mounted workspace directory (default '/workspace').",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "default": "."},
                        "max_items": {"type": "integer", "default": 100},
                    },
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                source="builtin",
            ),
            self._list_files,
        )

        scope.register_tool(
            ToolSpec(
                name="read_file",
                category="search",
                description="Read UTF-8 text content of a workspace file (supports /workspace, /uploads, /outputs, /mounts/<alias>).",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_tokens": {"type": "integer"},
                    },
                    "required": ["path"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                source="builtin",
            ),
            self._read_file,
        )

        scope.register_tool(
            ToolSpec(
                name="search_in_files",
                category="search",
                description="Search mounted workspace files using a Python regular expression.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "path": {"type": "string", "default": "."},
                    },
                    "required": ["pattern"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                source="builtin",
            ),
            self._search_in_files,
        )

        scope.register_tool(
            ToolSpec(
                name="write_file",
                category="action",
                description="Create or overwrite a text file inside a writable mount (preserves exact literals and records rollback snapshot).",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "content_ref": {"type": "string", "description": "Optional $ref:<id> blob reference"},
                    },
                    "required": ["path"],
                },
                risk_level="medium",
                replay="none",
                execution_mode="sequential",
                source="builtin",
            ),
            self._write_file,
        )

        scope.register_tool(
            ToolSpec(
                name="edit_file",
                category="action",
                description="Replace exact text in a writable workspace file (preserves exact literals and records rollback snapshot).",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                        "replace_all": {"type": "boolean", "default": False},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
                risk_level="medium",
                replay="none",
                execution_mode="sequential",
                source="builtin",
            ),
            self._edit_file,
        )

        scope.register_tool(
            ToolSpec(
                name="write_final_file",
                category="action",
                description="Write a final deliverable file under /outputs (always approval-gated).",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "content_ref": {"type": "string"},
                    },
                    "required": ["path"],
                },
                risk_level="high",
                replay="none",
                execution_mode="sequential",
                source="builtin",
            ),
            self._write_final_file,
        )

        scope.register_tool(
            ToolSpec(
                name="rollback_file",
                category="action",
                description="Rollback a previous file write or edit using its snapshot_id.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "snapshot_id": {"type": "string"},
                    },
                    "required": ["snapshot_id"],
                },
                risk_level="medium",
                replay="none",
                execution_mode="sequential",
                source="builtin",
            ),
            self._rollback_file,
        )

        scope.register_tool(
            ToolSpec(
                name="change_cwd",
                category="action",
                description="Change the conversation's working directory within mounted workspace paths.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                    },
                    "required": ["path"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="sequential",
                source="builtin",
            ),
            self._change_cwd,
        )

        scope.register_tool(
            ToolSpec(
                name="exec_bash",
                category="action",
                description="Execute a shell command inside the sandboxed workspace environment (same POSIX mount view as file tools).",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string"},
                        "timeout_s": {"type": "number"},
                    },
                    "required": ["command"],
                },
                risk_level="high",
                replay="none",
                execution_mode="sequential",
                source="builtin",
            ),
            self._exec_bash,
        )

    async def _load_mount_context(
        self, store: Any, conversation_id: str
    ) -> tuple[tuple[MountSpec, ...] | None, tuple[MountSpec, ...]]:
        ws_doc = await store.get_document(conversation_id, "prine.workspace", default={})
        raw_override = ws_doc.get("mounts_override")
        if isinstance(raw_override, list) and raw_override:
            return tuple(MountSpec.from_dict(m) for m in raw_override if isinstance(m, dict)), ()
        raw_user = ws_doc.get("user_mounts")
        if isinstance(raw_user, list) and raw_user:
            return None, tuple(MountSpec.from_dict(m) for m in raw_user if isinstance(m, dict))
        return None, ()

    async def _on_prepare_request(self, ctx: Any) -> None:
        mounts_override, extra_mounts = await self._load_mount_context(ctx.store, ctx.conversation_id)
        mounts = (
            mounts_override
            if mounts_override is not None
            else self.env.get_mounts(ctx.conversation_id, extra_mounts=extra_mounts)
        )
        # Normalize ctx.cwd to canonical virtual POSIX path so host paths never leak into Volatile Tail
        ctx.cwd = self.env.normalize_cwd(ctx.conversation_id, ctx.cwd, mounts=mounts)

        custom_lines: list[str] = []
        for m in mounts:
            if m.origin == "user_mount" or m.virtual_path.startswith("/parent/"):
                custom_lines.append(f"- `{m.virtual_path}` ({m.mode.upper()}, origin={m.origin})")
        if custom_lines:
            self._turn_mount_notes[ctx.conversation_id] = "\n".join(custom_lines)
        else:
            self._turn_mount_notes.pop(ctx.conversation_id, None)

    async def _get_cwd_and_mounts(
        self, ctx: ToolExecutionContext
    ) -> tuple[str, tuple[MountSpec, ...] | None, tuple[MountSpec, ...]]:
        mounts_override, extra_mounts = await self._load_mount_context(ctx.store, ctx.conversation_id)
        mounts = (
            mounts_override
            if mounts_override is not None
            else self.env.get_mounts(ctx.conversation_id, extra_mounts=extra_mounts)
        )
        agent_doc = await ctx.store.get_document(ctx.conversation_id, "prine.agent", default={})
        virtual_cwd = self.env.normalize_cwd(ctx.conversation_id, agent_doc.get("cwd"), mounts=mounts)
        return virtual_cwd, mounts_override, extra_mounts

    def _get_write_override(self, ctx: ToolExecutionContext):
        from pathlib import Path

        raw = ctx.extra.get("write_root_override")
        return Path(str(raw)) if raw else None

    async def _persist_snapshot_doc(self, ctx: ToolExecutionContext, snapshot_id: str) -> None:
        meta = self.env.get_snapshot_meta(snapshot_id)
        if not meta:
            return

        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            snaps = dict(doc.get("snapshots") or {})
            snaps[snapshot_id] = meta
            doc["snapshots"] = snaps
            return doc

        await ctx.store.update_document(
            ctx.conversation_id, "workspace.snapshots", _mutate, default={"snapshots": {}}
        )

    async def _list_files(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        raw_path = str(args.get("path", ".") or ".")
        max_items = int(args.get("max_items", 100) or 100)
        try:
            items = await self.env.list_dir(
                ctx.conversation_id,
                raw_path,
                cwd=cwd,
                max_items=max_items,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="LIST_ERROR")

        lines = [
            f"{'[DIR] ' if e.is_dir else '[FILE]'} {e.name} ({e.size_bytes}B)" for e in items
        ]
        return ToolResult(
            model_output="\n".join(lines) if lines else "(empty directory)",
            structured_output={
                "entries": [
                    {
                        "name": e.name,
                        "path": e.virtual_path or e.path,
                        "is_dir": e.is_dir,
                        "size_bytes": e.size_bytes,
                    }
                    for e in items
                ]
            },
        )

    async def _read_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        raw_path = str(args["path"])
        max_tokens = args.get("max_tokens")
        try:
            res = await self.env.read_text(
                ctx.conversation_id,
                raw_path,
                cwd=cwd,
                max_tokens=int(max_tokens) if max_tokens else None,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="READ_ERROR")

        display_path = res.virtual_path or res.path
        return ToolResult(
            model_output=res.content,
            structured_output={
                "path": display_path,
                "total_chars": res.total_chars,
                "truncated": res.truncated,
            },
            ui_details={"path": display_path, "truncated": res.truncated},
        )

    async def _search_in_files(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        pattern = str(args["pattern"])
        raw_path = str(args.get("path", ".") or ".")
        try:
            res = await self.env.search_regex(
                ctx.conversation_id,
                pattern,
                raw_path,
                cwd=cwd,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="SEARCH_ERROR")

        lines = [f"{m.virtual_path or m.path}:{m.line_number}: {m.line}" for m in res.matches]
        body = "\n".join(lines) if lines else f"No matches for /{pattern}/"
        return ToolResult(
            model_output=body,
            structured_output={
                "pattern": res.pattern,
                "root": res.virtual_root or res.root,
                "match_count": len(res.matches),
                "files_scanned": res.files_scanned,
                "truncated": res.truncated,
            },
        )

    async def _write_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        raw_path = str(args["path"])
        content = str(args.get("content", ""))
        try:
            res = await self.env.write_text(
                ctx.conversation_id,
                raw_path,
                content,
                cwd=cwd,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
                write_root_override=self._get_write_override(ctx),
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="WRITE_ERROR")

        await self._persist_snapshot_doc(ctx, res.snapshot_id)
        display_path = res.virtual_path or res.path
        return ToolResult(
            model_output=f"Wrote {res.bytes_written} bytes to {display_path} (snapshot_id={res.snapshot_id}).",
            structured_output={
                "path": display_path,
                "bytes_written": res.bytes_written,
                "snapshot_id": res.snapshot_id,
                "existed_before": res.existed_before,
            },
            ui_details={
                "path": display_path,
                "snapshot_id": res.snapshot_id,
                "diff": res.diff_preview,
            },
        )

    async def _edit_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        raw_path = str(args["path"])
        old_text = str(args["old_text"])
        new_text = str(args["new_text"])
        replace_all = bool(args.get("replace_all", False))
        try:
            res = await self.env.edit_text(
                ctx.conversation_id,
                raw_path,
                old_text,
                new_text,
                cwd=cwd,
                replace_all=replace_all,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
                write_root_override=self._get_write_override(ctx),
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="EDIT_ERROR")

        await self._persist_snapshot_doc(ctx, res.snapshot_id)
        display_path = res.virtual_path or res.path
        return ToolResult(
            model_output=f"Edited {display_path} ({res.bytes_written} bytes, snapshot_id={res.snapshot_id}).",
            structured_output={
                "path": display_path,
                "bytes_written": res.bytes_written,
                "snapshot_id": res.snapshot_id,
            },
            ui_details={
                "path": display_path,
                "snapshot_id": res.snapshot_id,
                "diff": res.diff_preview,
            },
        )

    async def _write_final_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args["path"]).strip()
        if raw_path.startswith("deliverables:/"):
            raw_path = f"/outputs/{raw_path[len('deliverables:/'):].lstrip('/')}"
        elif not raw_path.startswith("/outputs/") and raw_path != "/outputs":
            raw_path = f"/outputs/{raw_path.lstrip('/')}"
        return await self._write_file(ctx, {**args, "path": raw_path})

    async def _rollback_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        snapshot_id = str(args["snapshot_id"])
        _, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        # Hydrate snapshot metadata from durable store if restarted
        if self.env.get_snapshot_meta(snapshot_id) is None:
            doc = await ctx.store.get_document(ctx.conversation_id, "workspace.snapshots", default={})
            meta = (doc.get("snapshots") or {}).get(snapshot_id)
            if isinstance(meta, dict):
                self.env.register_snapshot_meta(meta)

        try:
            res = await self.env.rollback_file(
                ctx.conversation_id,
                snapshot_id,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="ROLLBACK_ERROR")

        display_path = res.virtual_path or res.path
        return ToolResult(
            model_output=f"Rollback {res.action} for {display_path} ({res.bytes_restored} bytes).",
            structured_output={
                "snapshot_id": res.snapshot_id,
                "path": display_path,
                "action": res.action,
                "bytes_restored": res.bytes_restored,
            },
        )

    async def _change_cwd(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        raw_path = str(args["path"])
        try:
            resolved = self.env.resolve_mount_path(
                ctx.conversation_id,
                raw_path,
                cwd=cwd,
                write=False,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
            )
            if not resolved.host_path.exists() or not resolved.host_path.is_dir():
                return ToolResult(
                    model_output=f"Directory does not exist: {resolved.virtual_path}",
                    is_error=True,
                    error_code="NOT_A_DIRECTORY",
                )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)

        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            doc["cwd"] = resolved.virtual_path
            return doc

        await ctx.store.update_document(ctx.conversation_id, "prine.agent", _mutate, default={})
        return ToolResult(
            model_output=f"Working directory changed to {resolved.virtual_path}",
            structured_output={"cwd": resolved.virtual_path},
        )

    async def _exec_bash(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd, mounts_override, extra_mounts = await self._get_cwd_and_mounts(ctx)
        exec_cwd: str = cwd
        if args.get("cwd"):
            try:
                resolved = self.env.resolve_mount_path(
                    ctx.conversation_id,
                    str(args["cwd"]),
                    cwd=cwd,
                    write=False,
                    mounts_override=mounts_override,
                    extra_mounts=extra_mounts,
                )
                exec_cwd = resolved.virtual_path
            except WorkspaceAccessError as exc:
                return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)

        command = str(args["command"])
        timeout_s = float(args["timeout_s"]) if args.get("timeout_s") else None

        try:
            res = await self.env.exec_command(
                ctx.conversation_id,
                command,
                cwd=exec_cwd,
                timeout_s=timeout_s,
                cancel_event=ctx.fence.cancel_event,
                mounts_override=mounts_override,
                extra_mounts=extra_mounts,
            )
        except SandboxUnavailableError as exc:
            await ctx.store.append_entry(
                ctx.conversation_id,
                kind="sandbox_event",
                turn_id=ctx.turn_id,
                parent_tool_call_id=ctx.call.call_id,
                payload={"event": "sandbox_unavailable", "command": command, "error": str(exc)},
                meta={"source": "workspace_extension"},
                model_visible=False,
                publish_event_type="system_behavior",
            )
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="EXEC_ERROR")

        # Record system behavior entry for Trajectory DevTools
        await ctx.store.append_entry(
            ctx.conversation_id,
            kind="sandbox_event",
            turn_id=ctx.turn_id,
            parent_tool_call_id=ctx.call.call_id,
            payload={
                "event": "exec_bash",
                "sandbox_mode": res.sandbox_mode,
                "exit_code": res.exit_code,
                "timed_out": res.timed_out,
                "cancelled": res.cancelled,
                "cwd": res.cwd,
            },
            meta={"duration_ms": res.duration_ms, "source": "workspace_extension"},
            model_visible=False,
            publish_event_type="system_behavior",
        )

        combined = f"[exit_code={res.exit_code} | sandbox={res.sandbox_mode}]"
        if res.timed_out:
            combined += " [TIMED_OUT]"
        if res.stdout:
            combined += f"\n--- stdout ---\n{res.stdout}"
        if res.stderr:
            combined += f"\n--- stderr ---\n{res.stderr}"

        is_err = res.exit_code != 0 or res.timed_out or res.cancelled
        err_code = None
        if res.timed_out:
            err_code = "BASH_TIMEOUT"
        elif res.cancelled:
            err_code = "BASH_CANCELLED"
        elif res.exit_code != 0:
            err_code = f"BASH_EXIT_{res.exit_code}"

        return ToolResult(
            model_output=combined,
            structured_output={
                "exit_code": res.exit_code,
                "sandbox_mode": res.sandbox_mode,
                "timed_out": res.timed_out,
                "stdout_tail": res.stdout[-2000:],
                "stderr_tail": res.stderr[-2000:],
            },
            ui_details={
                "sandbox_mode": res.sandbox_mode,
                "exit_code": res.exit_code,
                "duration_ms": res.duration_ms,
            },
            is_error=is_err,
            error_code=err_code,
        )
