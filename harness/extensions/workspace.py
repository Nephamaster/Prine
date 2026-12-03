from __future__ import annotations

from pathlib import Path
from typing import Any

from ..environment.base import SandboxUnavailableError, WorkspaceAccessError
from ..environment.local import LocalWorkspaceEnv
from ..kernel.registry import ExtensionScope, PromptSection
from ..kernel.tool_runtime import ToolExecutionContext
from ..kernel.types import ToolResult, ToolSpec


class WorkspaceExtension:
    """
    Exposes controlled workspace tools delegated to LocalWorkspaceEnv:
      - list_files, read_file, search_in_files (parallel, replay='safe', risk='low')
      - edit_file, write_file, rollback_file, change_cwd (sequential, replay='none', risk='medium')
      - write_final_file, exec_bash (sequential, replay='none', risk='high')
    """

    name = "workspace"

    def __init__(self, env: LocalWorkspaceEnv) -> None:
        self.env = env

    async def setup(self, scope: ExtensionScope) -> None:
        ws = self.env.settings.workspace
        scope.register_prompt_section(
            PromptSection(
                section_id="workspace.aliases",
                title="Workspace Directories",
                content=(
                    f"- Workspace default root: `{ws.default_working_directory}`\n"
                    "- Thread-scoped path aliases: `uploads:/`, `runtime:/`, `deliverables:/`\n"
                    "- Use `edit_file` / `write_file` for workspace changes (auto-snapshotted for `rollback_file`); "
                    "use `write_final_file` for final user deliverables under `deliverables:/`."
                ),
                stability="static",
                order=30,
            )
        )

        scope.register_tool(
            ToolSpec(
                name="list_files",
                category="search",
                description="List files and subdirectories inside an allowed workspace directory.",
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
                description="Read UTF-8 text content of a workspace file (supports uploads:/, runtime:/, deliverables:/).",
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
                description="Search workspace files using a Python regular expression.",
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
                description="Create or overwrite a text file inside the workspace (preserves exact literals and records rollback snapshot).",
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
                description="Replace exact text in a workspace file (preserves exact literals and records rollback snapshot).",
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
                description="Write a final deliverable file under deliverables:/ (always approval-gated).",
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
                description="Change the conversation's working directory within allowed workspace roots.",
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
                description="Execute a shell command inside the sandboxed workspace environment.",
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

    async def _get_cwd(self, ctx: ToolExecutionContext) -> Path:
        agent_doc = await ctx.store.get_document(ctx.conversation_id, "falco.agent", default={})
        raw = agent_doc.get("cwd")
        if raw:
            return Path(str(raw))
        return self.env.settings.workspace.default_working_directory

    def _get_write_override(self, ctx: ToolExecutionContext) -> Path | None:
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
        cwd = await self._get_cwd(ctx)
        raw_path = str(args.get("path", ".") or ".")
        max_items = int(args.get("max_items", 100) or 100)
        try:
            items = await self.env.list_dir(
                ctx.conversation_id, raw_path, cwd=cwd, max_items=max_items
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
                    {"name": e.name, "path": e.path, "is_dir": e.is_dir, "size_bytes": e.size_bytes}
                    for e in items
                ]
            },
        )

    async def _read_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd = await self._get_cwd(ctx)
        raw_path = str(args["path"])
        max_tokens = args.get("max_tokens")
        try:
            res = await self.env.read_text(
                ctx.conversation_id,
                raw_path,
                cwd=cwd,
                max_tokens=int(max_tokens) if max_tokens else None,
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="READ_ERROR")

        return ToolResult(
            model_output=res.content,
            structured_output={
                "path": res.path,
                "total_chars": res.total_chars,
                "truncated": res.truncated,
            },
            ui_details={"path": res.path, "truncated": res.truncated},
        )

    async def _search_in_files(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd = await self._get_cwd(ctx)
        pattern = str(args["pattern"])
        raw_path = str(args.get("path", ".") or ".")
        try:
            res = await self.env.search_regex(ctx.conversation_id, pattern, raw_path, cwd=cwd)
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="SEARCH_ERROR")

        lines = [f"{m.path}:{m.line_number}: {m.line}" for m in res.matches]
        body = "\n".join(lines) if lines else f"No matches for /{pattern}/"
        return ToolResult(
            model_output=body,
            structured_output={
                "pattern": res.pattern,
                "root": res.root,
                "match_count": len(res.matches),
                "files_scanned": res.files_scanned,
                "truncated": res.truncated,
            },
        )

    async def _write_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd = await self._get_cwd(ctx)
        raw_path = str(args["path"])
        content = str(args.get("content", ""))
        try:
            res = await self.env.write_text(
                ctx.conversation_id,
                raw_path,
                content,
                cwd=cwd,
                write_root_override=self._get_write_override(ctx),
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="WRITE_ERROR")

        await self._persist_snapshot_doc(ctx, res.snapshot_id)
        return ToolResult(
            model_output=(
                f"Wrote {res.bytes_written} bytes to {res.path} (snapshot_id={res.snapshot_id})."
            ),
            structured_output={
                "path": res.path,
                "bytes_written": res.bytes_written,
                "snapshot_id": res.snapshot_id,
                "existed_before": res.existed_before,
            },
            ui_details={
                "path": res.path,
                "snapshot_id": res.snapshot_id,
                "diff": res.diff_preview,
            },
        )

    async def _edit_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd = await self._get_cwd(ctx)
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
                write_root_override=self._get_write_override(ctx),
            )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="EDIT_ERROR")

        await self._persist_snapshot_doc(ctx, res.snapshot_id)
        return ToolResult(
            model_output=(
                f"Edited {res.path} ({res.bytes_written} bytes, snapshot_id={res.snapshot_id})."
            ),
            structured_output={
                "path": res.path,
                "bytes_written": res.bytes_written,
                "snapshot_id": res.snapshot_id,
            },
            ui_details={
                "path": res.path,
                "snapshot_id": res.snapshot_id,
                "diff": res.diff_preview,
            },
        )

    async def _write_final_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args["path"]).strip()
        if not raw_path.startswith("deliverables:/"):
            raw_path = f"deliverables:/{raw_path.lstrip('/')}"
        return await self._write_file(ctx, {**args, "path": raw_path})

    async def _rollback_file(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        snapshot_id = str(args["snapshot_id"])
        # Hydrate snapshot metadata from durable store if restarted
        if self.env.get_snapshot_meta(snapshot_id) is None:
            doc = await ctx.store.get_document(ctx.conversation_id, "workspace.snapshots", default={})
            meta = (doc.get("snapshots") or {}).get(snapshot_id)
            if isinstance(meta, dict):
                self.env.register_snapshot_meta(meta)

        try:
            res = await self.env.rollback_file(ctx.conversation_id, snapshot_id)
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="ROLLBACK_ERROR")

        return ToolResult(
            model_output=f"Rollback {res.action} for {res.path} ({res.bytes_restored} bytes).",
            structured_output={
                "snapshot_id": res.snapshot_id,
                "path": res.path,
                "action": res.action,
                "bytes_restored": res.bytes_restored,
            },
        )

    async def _change_cwd(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd = await self._get_cwd(ctx)
        raw_path = str(args["path"])
        try:
            target = self.env.resolve_path(ctx.conversation_id, raw_path, cwd=cwd, write=False)
            if not target.exists() or not target.is_dir():
                return ToolResult(
                    model_output=f"Directory does not exist: {raw_path}",
                    is_error=True,
                    error_code="NOT_A_DIRECTORY",
                )
        except WorkspaceAccessError as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)

        def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
            doc["cwd"] = str(target)
            return doc

        await ctx.store.update_document(ctx.conversation_id, "falco.agent", _mutate, default={})
        return ToolResult(
            model_output=f"Working directory changed to {target}",
            structured_output={"cwd": str(target)},
        )

    async def _exec_bash(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        cwd = await self._get_cwd(ctx)
        if args.get("cwd"):
            try:
                cwd = self.env.resolve_path(ctx.conversation_id, str(args["cwd"]), cwd=cwd, write=False)
            except WorkspaceAccessError as exc:
                return ToolResult(model_output=str(exc), is_error=True, error_code=exc.error_code)

        command = str(args["command"])
        timeout_s = float(args["timeout_s"]) if args.get("timeout_s") else None

        try:
            res = await self.env.exec_command(
                ctx.conversation_id,
                command,
                cwd=cwd,
                timeout_s=timeout_s,
                cancel_event=ctx.fence.cancel_event,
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
