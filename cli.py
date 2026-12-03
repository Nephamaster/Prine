#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from harness.app import assemble_harness
from harness.config.settings import FalcoSettings
from harness.extensions.hitl import parse_approval_text
from harness.kernel.harness import FalcoHarness
from harness.kernel.types import WaitResolution


def _print_help() -> None:
    print(
        "\nFalco v2 Commands:\n"
        "  /sessions                列出所有持久化会话\n"
        "  /new [title]             新建并切换会话\n"
        "  /switch <conv_id>        切换至指定会话\n"
        "  /trace [limit]           打印最近执行轨迹与系统行为摘要\n"
        "  /compact                 手动触发 Region-Boundary 区域压缩\n"
        "  /abort                   中止当前会话及子代理\n"
        "  /mcp                     查看 MCP Server 状态与工具目录\n"
        "  /reload-mcp              热重载 MCP 配置\n"
        "  /memory <query>          检索跨会话长期记忆\n"
        "  /rollback <snapshot_id>  回滚指定文件写前快照\n"
        "  /exit                    退出\n"
    )


async def _print_trace(harness: FalcoHarness, conv_id: str, limit: int = 20) -> None:
    traj = await harness.get_trajectory(conv_id, limit=limit, include_system=True)
    entries = traj.get("entries") or []
    print(f"\n--- Trajectory ({len(entries)} entries, conv={conv_id}) ---")
    for e in entries:
        kind = e["kind"]
        vis = "MODEL" if e["model_visible"] else "SYS  "
        seq = e["seq"]
        dur = e.get("meta", {}).get("duration_ms")
        dur_str = f" ({dur}ms)" if dur is not None else ""
        p = e["payload"]
        if kind == "user":
            preview = str(p.get("content", ""))[:80]
        elif kind == "assistant":
            tcs = [tc.get("name") for tc in (p.get("tool_calls") or [])]
            preview = str(p.get("content", ""))[:60] + (f" tools={tcs}" if tcs else "")
        elif kind == "tool_result":
            preview = f"{p.get('tool_name')} err={p.get('is_error')} ref={p.get('blob_ref')}"
        else:
            preview = json.dumps(p, ensure_ascii=False)[:100]
        print(f"  #{seq:04d} [{vis}] {kind:<16}{dur_str}: {preview}")
    print("--- End Trajectory ---\n")


async def _handle_pending_waits(harness: FalcoHarness, conv_id: str) -> None:
    while True:
        waits = await harness.store.list_pending_waits(conv_id)
        if not waits:
            return
        wait = waits[0]
        print(f"\n[HITL {wait.kind.upper()}] {wait.payload.get('question', '')}")
        if wait.kind == "clarification":
            options = wait.payload.get("options") or []
            if options:
                print("  可选建议:", " / ".join(str(o) for o in options))
            ans = (await asyncio.to_thread(input, "请输入澄清回复> ")).strip()
            await harness.resolve_wait(wait.wait_id, WaitResolution(decision="answer", answer=ans))
        else:
            allow_grant = bool(wait.payload.get("allow_session_grant"))
            prompt = (
                "审批决定 [y(同意)/s(本会话同类放行)/n(拒绝)]> "
                if allow_grant
                else "审批决定 [y(同意)/n(拒绝)]> "
            )
            while True:
                raw = (await asyncio.to_thread(input, prompt)).strip()
                parsed = parse_approval_text(raw)
                if parsed is None:
                    print("未识别的审批指令，请输入 y / s / n 或 同意 / 拒绝。")
                    continue
                if parsed.session_grant and not allow_grant:
                    parsed = WaitResolution(decision="approve", session_grant=False, comment=raw)
                await harness.resolve_wait(wait.wait_id, parsed)
                break
        await harness.wait_idle(conv_id)


async def _run_turn_streaming(harness: FalcoHarness, conv_id: str, text: str) -> None:
    done_ev = asyncio.Event()

    async def _printer() -> None:
        in_thinking = False
        async for ev in harness.watch_events(conv_id):
            et = ev.event_type
            p = ev.payload
            if et == "thinking_delta":
                if not in_thinking:
                    print("\n[thinking] ", end="", flush=True)
                    in_thinking = True
                print(p.get("delta", ""), end="", flush=True)
            elif et == "text_delta":
                if in_thinking:
                    print("\n", flush=True)
                    in_thinking = False
                print(p.get("delta", ""), end="", flush=True)
            elif et == "tool_start":
                if in_thinking:
                    print("\n", flush=True)
                    in_thinking = False
                print(f"\n  -> tool: {p.get('tool_name')} ...", flush=True)
            elif et == "tool_end":
                status = "ERR" if p.get("is_error") else "OK"
                print(
                    f"  <- tool: {p.get('tool_name')} [{status} {p.get('duration_ms', 0)}ms]",
                    flush=True,
                )
            elif et in ("turn_done", "wait_created", "turn_cancelled", "error"):
                if et == "error":
                    print(f"\n[ERROR] {p.get('error_code')}: {p.get('message')}", flush=True)
                print()
                done_ev.set()
                return

    printer_task = asyncio.create_task(_printer())
    try:
        await harness.submit(conv_id, text)
        await harness.wait_idle(conv_id)
        try:
            await asyncio.wait_for(done_ev.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            pass
    finally:
        printer_task.cancel()
        await asyncio.gather(printer_task, return_exceptions=True)

    await _handle_pending_waits(harness, conv_id)


async def main_async(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Falco v2 (Prine) Interactive CLI")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.yaml (v3)")
    parser.add_argument("--profile", type=str, default="default", help="Config profile override")
    parser.add_argument("--conversation", type=str, default=None, help="Resume existing conversation ID")
    args = parser.parse_args(argv)

    # Load .env if python-dotenv is installed
    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]

        load_dotenv()
    except ImportError:
        pass

    settings = FalcoSettings.load(args.config, profile=args.profile)
    harness = await assemble_harness(settings)

    try:
        if args.conversation:
            conv = await harness.store.get_conversation(args.conversation)
            if conv is None:
                conv = await harness.create_conversation(conversation_id=args.conversation)
        else:
            conv = await harness.create_conversation(title="CLI Session")
        conv_id = conv.conversation_id

        print(
            f"Falco v2 Ready | model={settings.model.id} | profile={settings.profile} | "
            f"sandbox={harness.extra_context.get('sandbox_mode')} | conv={conv_id}"
        )
        print("输入 /help 查看命令，Ctrl+C 或 /exit 退出。\n")

        while True:
            try:
                raw = (await asyncio.to_thread(input, f"[{conv_id[:12]}]> ")).strip()
            except (EOFError, KeyboardInterrupt):
                print("\nBye.")
                break
            if not raw:
                continue

            if raw in ("/exit", "/quit"):
                break
            if raw == "/help":
                _print_help()
                continue
            if raw == "/sessions":
                convs = await harness.list_conversations()
                for c in convs:
                    mark = "*" if c.conversation_id == conv_id else " "
                    print(f"{mark} {c.conversation_id} [{c.status}] {c.title}")
                continue
            if raw.startswith("/new"):
                title = raw[4:].strip() or "CLI Session"
                c = await harness.create_conversation(title=title)
                conv_id = c.conversation_id
                print(f"Switched to new conversation: {conv_id}")
                continue
            if raw.startswith("/switch"):
                target = raw[7:].strip()
                c = await harness.store.get_conversation(target)
                if c is None:
                    print(f"Conversation not found: {target}")
                else:
                    conv_id = c.conversation_id
                    print(f"Switched to: {conv_id}")
                continue
            if raw.startswith("/trace"):
                parts = raw.split()
                lim = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 20
                await _print_trace(harness, conv_id, limit=lim)
                continue
            if raw == "/compact":
                entry = await harness.compact(conv_id)
                print(
                    f"Compacted: saved {entry.payload.get('saved_tokens')} tokens"
                    if entry
                    else "Nothing to compact."
                )
                continue
            if raw == "/abort":
                await harness.abort(conv_id)
                print("Aborted current execution.")
                continue
            if raw == "/mcp":
                mcp_ext = harness.extra_context.get("mcp_extension")
                print(json.dumps(mcp_ext.get_catalog() if mcp_ext else {"enabled": False}, ensure_ascii=False, indent=2))
                continue
            if raw == "/reload-mcp":
                mcp_ext = harness.extra_context.get("mcp_extension")
                if mcp_ext:
                    await harness.reload_extension(mcp_ext)
                    print("MCP reloaded.")
                else:
                    print("MCP extension not active.")
                continue
            if raw.startswith("/memory"):
                q = raw[7:].strip()
                mem_ext = harness.extra_context.get("memory_extension")
                if mem_ext and q:
                    hits = await mem_ext.search(q)
                    print(json.dumps(hits, ensure_ascii=False, indent=2))
                else:
                    print("Usage: /memory <query> (requires memory.enabled=true)")
                continue
            if raw.startswith("/rollback"):
                sid = raw[9:].strip()
                ws_env = harness.extra_context.get("workspace_env")
                if ws_env and sid:
                    res = await ws_env.rollback_file(conv_id, sid)
                    print(f"Rollback {res.action}: {res.path}")
                else:
                    print("Usage: /rollback <snapshot_id>")
                continue

            await _run_turn_streaming(harness, conv_id, raw)
    finally:
        await harness.close()
    return 0


def main() -> int:
    return asyncio.run(main_async(sys.argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
