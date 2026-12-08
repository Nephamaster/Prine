from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from ..environment.base import MountSpec
from ..environment.local import LocalWorkspaceEnv
from ..kernel.harness import PrineHarness
from ..kernel.registry import ExtensionScope
from ..kernel.tool_runtime import ToolExecutionContext
from ..kernel.types import RuntimeEvent, ToolResult, ToolSpec, new_id


def run_mechanical_checks(worker_dir: Path, checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Execute 3-state mechanical checks (PASS | FAIL | ERROR) against files in worker_dir.
    Checker defects or malformed specs yield ERROR — never silently PASS or ambiguous FAIL.
    """
    results: list[dict[str, Any]] = []
    for idx, chk in enumerate(checks):
        if not isinstance(chk, dict) or not chk.get("type"):
            results.append({"index": idx, "status": "ERROR", "detail": "Invalid check spec (missing 'type')"})
            continue
        ctype = str(chk["type"])
        rel_path = str(chk.get("path") or "result.md").lstrip("/")
        target = (worker_dir / rel_path).resolve()
        try:
            target.relative_to(worker_dir.resolve())
        except ValueError:
            results.append(
                {"index": idx, "type": ctype, "status": "ERROR", "detail": f"Check path escapes worker_dir: {rel_path}"}
            )
            continue

        if ctype == "file_exists":
            ok = target.exists() and target.is_file()
            results.append(
                {
                    "index": idx,
                    "type": ctype,
                    "path": rel_path,
                    "status": "PASS" if ok else "FAIL",
                    "detail": "exists" if ok else "file missing",
                }
            )
        elif ctype == "contains":
            needle = chk.get("text")
            if not isinstance(needle, str):
                results.append({"index": idx, "type": ctype, "status": "ERROR", "detail": "Missing string 'text'"})
                continue
            if not target.exists():
                results.append({"index": idx, "type": ctype, "path": rel_path, "status": "FAIL", "detail": "file missing"})
                continue
            body = target.read_text(encoding="utf-8", errors="replace")
            ok = needle in body
            results.append(
                {
                    "index": idx,
                    "type": ctype,
                    "path": rel_path,
                    "status": "PASS" if ok else "FAIL",
                    "detail": "matched" if ok else f"missing substring: {needle[:60]}",
                }
            )
        elif ctype == "regex":
            pattern = chk.get("pattern")
            if not isinstance(pattern, str):
                results.append({"index": idx, "type": ctype, "status": "ERROR", "detail": "Missing string 'pattern'"})
                continue
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                results.append({"index": idx, "type": ctype, "status": "ERROR", "detail": f"Invalid regex: {exc}"})
                continue
            if not target.exists():
                results.append({"index": idx, "type": ctype, "path": rel_path, "status": "FAIL", "detail": "file missing"})
                continue
            body = target.read_text(encoding="utf-8", errors="replace")
            ok = compiled.search(body) is not None
            results.append(
                {
                    "index": idx,
                    "type": ctype,
                    "path": rel_path,
                    "status": "PASS" if ok else "FAIL",
                    "detail": "matched" if ok else f"pattern not matched: {pattern[:60]}",
                }
            )
        elif ctype == "json_valid":
            if not target.exists():
                results.append({"index": idx, "type": ctype, "path": rel_path, "status": "FAIL", "detail": "file missing"})
                continue
            try:
                json.loads(target.read_text(encoding="utf-8"))
                results.append({"index": idx, "type": ctype, "path": rel_path, "status": "PASS", "detail": "valid json"})
            except Exception as exc:
                results.append({"index": idx, "type": ctype, "path": rel_path, "status": "FAIL", "detail": f"invalid json: {exc}"})
        else:
            results.append({"index": idx, "type": ctype, "status": "ERROR", "detail": f"Unsupported check type: {ctype}"})
    return results


def seal_worker_manifest(
    worker_dir: Path,
    *,
    task_id: str,
    child_conversation_id: str,
    status: str,
    duration_ms: float,
    usage: dict[str, Any],
    checks: list[dict[str, Any]],
) -> Path:
    files_manifest: list[dict[str, Any]] = []
    for fp in sorted(worker_dir.rglob("*")):
        if not fp.is_file() or fp.name == "manifest.json":
            continue
        raw = fp.read_bytes()
        files_manifest.append(
            {
                "path": fp.relative_to(worker_dir).as_posix(),
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    manifest = {
        "task_id": task_id,
        "child_conversation_id": child_conversation_id,
        "status": status,
        "duration_ms": round(duration_ms, 2),
        "usage": usage,
        "checks": checks,
        "files": files_manifest,
    }
    manifest_path = worker_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest_path


class SubagentExtension:
    """
    Single-step parallelizable `delegate_subagent` reusing microkernel child Conversations:
      - Bounded concurrency via asyncio.Semaphore(subagents.max_concurrent)
      - Child Conversation has ownership=task_id & ScopedView (no HITL, no nested subagents, write locked to worker_NNN/)
      - Bottom-up parent abort cascades cleanly to all active subagents
      - Seals `result.md` + `manifest.json` (SHA-256) and runs 3-state checks (PASS/FAIL/ERROR)
    """

    name = "subagents"

    def __init__(self, harness: PrineHarness, env: LocalWorkspaceEnv) -> None:
        self.harness = harness
        self.env = env
        self._sem = asyncio.Semaphore(harness.settings.runtime.subagents.max_concurrent)
        self._worker_counter = 0

    async def setup(self, scope: ExtensionScope) -> None:
        scope.register_tool(
            ToolSpec(
                name="delegate_subagent",
                category="delegate",
                description=(
                    "Delegate a focused subtask to an isolated worker subagent (parallelizable). "
                    "The subagent writes deliverables to its isolated worker directory, seals manifest.json, "
                    "and optionally runs 3-state mechanical checks (PASS/FAIL/ERROR)."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "task": {"type": "string", "description": "Clear objective for the subagent"},
                        "context": {"type": "string", "default": ""},
                        "expected_output": {"type": "string", "default": ""},
                        "checks": {
                            "type": "array",
                            "items": {"type": "object"},
                            "description": "Optional mechanical checks: file_exists, contains, regex, json_valid",
                        },
                    },
                    "required": ["task"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                callers=("model",),
                source="subagent",
            ),
            self._handle_delegate_subagent,
        )

    async def _next_worker_dir_and_mounts(
        self, parent_conv_id: str
    ) -> tuple[str, Path, tuple[MountSpec, ...]]:
        ws_doc = await self.harness.store.get_document(parent_conv_id, "prine.workspace", default={})
        raw_user = ws_doc.get("user_mounts")
        extra_mounts = (
            tuple(MountSpec.from_dict(m) for m in raw_user if isinstance(m, dict))
            if isinstance(raw_user, list)
            else ()
        )
        parent_mounts = self.env.get_mounts(parent_conv_id, extra_mounts=extra_mounts)
        parent_work = next(m.host_path for m in parent_mounts if m.virtual_path == "/workspace")
        parent_uploads = next(
            (m.host_path for m in parent_mounts if m.virtual_path == "/uploads"),
            parent_work,
        )

        subagents_base = (parent_work / "subagents").resolve()
        subagents_base.mkdir(parents=True, exist_ok=True)
        existing_max = 0
        for child in subagents_base.iterdir():
            m = re.fullmatch(r"worker_(\d+)", child.name)
            if m:
                existing_max = max(existing_max, int(m.group(1)))
        next_num = max(self._worker_counter, existing_max) + 1
        self._worker_counter = next_num
        worker_name = f"worker_{next_num:03d}"
        worker_dir = (subagents_base / worker_name).resolve()
        worker_dir.mkdir(parents=True, exist_ok=True)

        # Declarative child mount table: writable ONLY inside /workspace (worker_NNN); parent & user mounts RO
        child_mounts: list[MountSpec] = [
            MountSpec("workspace", "/workspace", worker_dir, "rw", "system"),
            MountSpec("parent_workspace", "/parent/workspace", parent_work, "ro", "system"),
            MountSpec("uploads", "/uploads", parent_uploads, "ro", "system"),
        ]
        for pm in parent_mounts:
            if pm.origin == "user_mount":
                child_mounts.append(
                    MountSpec(pm.alias, pm.virtual_path, pm.host_path, "ro", "user_mount")
                )
        return worker_name, worker_dir, tuple(child_mounts)

    def _next_worker_dir(self, parent_conv_id: str) -> tuple[str, Path]:
        """Synchronous helper retained for direct unit tests."""
        parent_mounts = self.env.get_mounts(parent_conv_id)
        parent_work = next(m.host_path for m in parent_mounts if m.virtual_path == "/workspace")
        base_runtime = (parent_work / "subagents").resolve()
        base_runtime.mkdir(parents=True, exist_ok=True)
        existing_max = 0
        for child in base_runtime.iterdir():
            m = re.fullmatch(r"worker_(\d+)", child.name)
            if m:
                existing_max = max(existing_max, int(m.group(1)))
        next_num = max(self._worker_counter, existing_max) + 1
        self._worker_counter = next_num
        worker_name = f"worker_{next_num:03d}"
        worker_dir = (base_runtime / worker_name).resolve()
        worker_dir.mkdir(parents=True, exist_ok=True)
        return worker_name, worker_dir

    async def _handle_delegate_subagent(
        self, ctx: ToolExecutionContext, args: dict[str, Any]
    ) -> ToolResult:
        task = str(args["task"]).strip()
        context_str = str(args.get("context") or "").strip()
        expected = str(args.get("expected_output") or "").strip()
        checks_spec = list(args.get("checks") or [])

        task_id = new_id("subtask")
        worker_name, worker_dir, child_mounts = await self._next_worker_dir_and_mounts(ctx.conversation_id)
        t0 = time.monotonic()

        child_conv = await self.harness.create_conversation(
            title=f"Subagent {worker_name}: {task[:40]}",
            parent_id=ctx.conversation_id,
            owner_task_id=task_id,
            scope_policy={
                "denied_extensions": ["governance_hitl", "subagents", "memory"],
                "denied_tools": ["exec_bash", "write_final_file", "delegate_subagent"],
            },
        )
        child_id = child_conv.conversation_id

        # Bind child's isolated mount table and set canonical virtual cwd = /workspace
        await self.harness.store.update_document(
            child_id,
            "prine.workspace",
            lambda doc: {**doc, "mounts_override": [m.to_dict() for m in child_mounts]},
            default={},
        )
        await self.harness.store.update_document(
            child_id,
            "prine.agent",
            lambda doc: {**doc, "cwd": "/workspace"},
            default={},
        )

        prompt_parts = [
            f"You are isolated worker `{worker_name}`.",
            f"Task: {task}",
            "Isolated working directory: `/workspace` (write deliverables such as `/workspace/result.md` here; "
            "parent files are read-only under `/parent/workspace` and `/uploads`).",
        ]
        if context_str:
            prompt_parts.append(f"Context:\n{context_str}")
        if expected:
            prompt_parts.append(f"Expected output:\n{expected}")
        child_prompt = "\n\n".join(prompt_parts)

        self.harness.event_bus.publish(
            RuntimeEvent(
                event_type="subagent_event",
                conversation_id=ctx.conversation_id,
                turn_id=ctx.turn_id,
                payload={
                    "phase": "queued",
                    "task_id": task_id,
                    "worker_name": worker_name,
                    "child_conversation_id": child_id,
                },
            )
        )

        # Bridge parent cancel_event -> child abort!
        async def _cascade_cancel() -> None:
            await ctx.fence.cancel_event.wait()
            await self.harness.abort(child_id)

        cancel_bridge = asyncio.create_task(_cascade_cancel())
        status = "succeeded"
        final_text = ""

        try:
            async with self._sem:
                if ctx.fence.cancel_event.is_set():
                    await self.harness.abort(child_id)
                    raise asyncio.CancelledError("Parent conversation aborted before subagent started")

                self.harness.event_bus.publish(
                    RuntimeEvent(
                        event_type="subagent_event",
                        conversation_id=ctx.conversation_id,
                        turn_id=ctx.turn_id,
                        payload={
                            "phase": "running",
                            "task_id": task_id,
                            "worker_name": worker_name,
                            "child_conversation_id": child_id,
                        },
                    )
                )

                await self.harness.submit(
                    child_id,
                    child_prompt,
                    extra_context={
                        "max_turn_tool_steps": self.harness.settings.runtime.subagents.max_steps,
                    },
                )
                await self.harness.wait_idle(
                    child_id, timeout_s=self.harness.settings.runtime.subagents.timeout_s
                )

                # Extract child final assistant response
                child_entries = await self.harness.store.list_entries(child_id, model_visible_only=True)
                asst_entries = [e for e in child_entries if e.kind == "assistant"]
                final_text = str(asst_entries[-1].payload.get("content", "")) if asst_entries else ""

                child_state = await self.harness.store.get_conversation(child_id)
                if child_state and child_state.status in ("failed", "cancelled"):
                    status = child_state.status
        except asyncio.TimeoutError:
            status = "timed_out"
            await self.harness.abort(child_id)
            final_text = f"Subagent '{worker_name}' timed out after {self.harness.settings.runtime.subagents.timeout_s}s."
        except asyncio.CancelledError:
            status = "cancelled"
            await self.harness.abort(child_id)
            raise
        finally:
            cancel_bridge.cancel()
            await asyncio.gather(cancel_bridge, return_exceptions=True)

        # Ensure result.md exists in worker_dir
        result_md = worker_dir / "result.md"
        if not result_md.exists():
            result_md.write_text(final_text or "(no output)", encoding="utf-8")

        check_results = run_mechanical_checks(worker_dir, checks_spec) if checks_spec else []
        usage_doc = await self.harness.store.get_document(child_id, "prine.usage", default={})
        duration_ms = (time.monotonic() - t0) * 1000.0
        manifest_path = seal_worker_manifest(
            worker_dir,
            task_id=task_id,
            child_conversation_id=child_id,
            status=status,
            duration_ms=duration_ms,
            usage=usage_doc,
            checks=check_results,
        )

        self.harness.event_bus.publish(
            RuntimeEvent(
                event_type="subagent_event",
                conversation_id=ctx.conversation_id,
                turn_id=ctx.turn_id,
                payload={
                    "phase": "finished",
                    "task_id": task_id,
                    "worker_name": worker_name,
                    "child_conversation_id": child_id,
                    "status": status,
                    "manifest_path": str(manifest_path),
                    "checks": check_results,
                },
            )
        )

        has_check_failure = any(c["status"] in ("FAIL", "ERROR") for c in check_results)
        is_error = status != "succeeded" or has_check_failure
        error_code = None
        if status != "succeeded":
            error_code = f"SUBAGENT_{status.upper()}"
        elif any(c["status"] == "ERROR" for c in check_results):
            error_code = "SUBAGENT_CHECK_ERROR"
        elif has_check_failure:
            error_code = "SUBAGENT_CHECK_FAILED"

        summary_lines = [
            f"[Subagent {worker_name} | status={status} | child={child_id}]",
            f"Deliverable: {result_md}",
            f"Manifest: {manifest_path}",
        ]
        if check_results:
            summary_lines.append("Mechanical Checks: " + json.dumps(check_results, ensure_ascii=False))
        summary_lines.append("\n--- Subagent Output ---\n" + final_text)

        return ToolResult(
            model_output="\n".join(summary_lines),
            structured_output={
                "task_id": task_id,
                "worker_name": worker_name,
                "child_conversation_id": child_id,
                "status": status,
                "result_md": str(result_md),
                "manifest_path": str(manifest_path),
                "checks": check_results,
            },
            ui_details={
                "child_conversation_id": child_id,
                "worker_name": worker_name,
                "worker_dir": str(worker_dir),
                "manifest_path": str(manifest_path),
                "checks": check_results,
            },
            is_error=is_error,
            error_code=error_code,
        )
