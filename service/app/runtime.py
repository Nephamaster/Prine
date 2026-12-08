from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

from harness.app import assemble_harness
from harness.config.settings import PrineSettings
from harness.kernel.harness import BusyConversationError, PrineHarness
from harness.kernel.model_gateway import ModelGateway
from harness.kernel.types import WaitResolution


def format_sse_frame(event_type: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event_type}\ndata: {payload}\n\n"


class PrineServiceController:
    """Framework-agnostic async service controller backing FastAPI REST + SSE endpoints."""

    def __init__(self, harness: PrineHarness) -> None:
        self.harness = harness

    async def health(self) -> dict[str, Any]:
        db_ok = await self.harness.store.health_check()
        model_info = self.harness.get_model_settings()
        return {
            "status": "ok" if db_ok else "degraded",
            "service": "prine-v2",
            "sqlite_ok": db_ok,
            "profile": self.harness.settings.profile,
            "model": model_info["id"],
            "model_api": model_info["resolved_api"],
            "sandbox_mode": self.harness.extra_context.get(
                "sandbox_mode", self.harness.settings.governance.sandbox.driver
            ),
            "extensions": self.harness.registry.installed_extensions,
            "compaction_thresholds": {
                "background_tokens": self.harness.settings.runtime.compaction.background_tokens,
                "blocking_tokens": self.harness.settings.runtime.compaction.blocking_tokens,
            },
        }

    async def get_model_settings(self) -> dict[str, Any]:
        return self.harness.get_model_settings()

    async def update_model_settings(self, **kwargs: Any) -> dict[str, Any]:
        return await self.harness.update_model_settings(**kwargs)

    async def list_conversations(self, *, include_children: bool = False) -> dict[str, Any]:
        convs = await self.harness.list_conversations(include_children=include_children)
        return {"conversations": [c.to_dict() for c in convs]}

    async def create_conversation(
        self, *, title: str = "", conversation_id: str | None = None
    ) -> dict[str, Any]:
        conv = await self.harness.create_conversation(
            title=title, conversation_id=conversation_id
        )
        return (await self.harness.get_conversation(conv.conversation_id)) or conv.to_dict()

    async def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        data = await self.harness.get_conversation(conversation_id)
        if data is None:
            raise KeyError(f"Conversation not found: {conversation_id}")
        return data

    async def delete_conversation(self, conversation_id: str) -> dict[str, Any]:
        deleted = await self.harness.delete_conversation(conversation_id)
        if not deleted:
            raise KeyError(f"Conversation not found: {conversation_id}")
        return {"deleted": True, "conversation_id": conversation_id}

    async def get_trajectory(
        self,
        conversation_id: str,
        *,
        before_seq: int | None = None,
        limit: int = 50,
        include_system: bool = True,
    ) -> dict[str, Any]:
        conv = await self.harness.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")
        return await self.harness.get_trajectory(
            conversation_id,
            before_seq=before_seq,
            limit=limit,
            include_system=include_system,
        )

    async def submit(
        self,
        conversation_id: str,
        *,
        content: str,
        request_id: str | None = None,
        when_busy: Literal["steer", "follow_up", "reject"] = "follow_up",
        response_style: str | None = None,
    ) -> dict[str, Any]:
        sub = await self.harness.submit(
            conversation_id,
            content,
            request_id=request_id,
            when_busy=when_busy,
            response_style=response_style,
        )
        return sub.to_dict()

    async def resolve_wait(
        self,
        conversation_id: str,
        wait_id: str,
        *,
        decision: Literal["approve", "deny", "answer", "cancel"],
        session_grant: bool = False,
        answer: str | None = None,
        comment: str | None = None,
    ) -> dict[str, Any]:
        wait = await self.harness.store.get_wait(wait_id)
        if wait is None or wait.conversation_id != conversation_id:
            raise KeyError(f"Wait '{wait_id}' not found in conversation '{conversation_id}'")
        resolved = await self.harness.resolve_wait(
            wait_id,
            WaitResolution(
                decision=decision,
                session_grant=session_grant,
                answer=answer,
                comment=comment,
            ),
        )
        return resolved.to_dict()

    async def compact(
        self, conversation_id: str, *, keep_recent_entries: int | None = None
    ) -> dict[str, Any]:
        conv = await self.harness.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")
        entry = await self.harness.compact(
            conversation_id, keep_recent_entries=keep_recent_entries
        )
        return {
            "compacted": entry is not None,
            "entry": entry.to_dict() if entry else None,
        }

    async def abort(self, conversation_id: str) -> dict[str, Any]:
        conv = await self.harness.store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation not found: {conversation_id}")
        await self.harness.abort(conversation_id)
        return {"aborted": True, "conversation_id": conversation_id}

    async def read_blob(
        self, ref_id: str, *, offset: int = 0, limit: int = 6000
    ) -> dict[str, Any]:
        sl = await self.harness.read_blob(ref_id, offset=offset, limit=limit)
        return {
            "ref_id": sl.ref_id,
            "sha256": sl.sha256,
            "content": sl.content,
            "offset": sl.offset,
            "limit": sl.limit,
            "total_chars": sl.total_chars,
            "has_more": sl.has_more,
        }

    async def list_mounts(self, conversation_id: str) -> dict[str, Any]:
        mounts = await self.harness.list_mounts(conversation_id)
        return {"conversation_id": conversation_id, "mounts": mounts}

    async def add_user_mount(
        self,
        conversation_id: str,
        *,
        host_path: str,
        alias: str,
        mode: Literal["ro", "rw"] = "ro",
    ) -> dict[str, Any]:
        mount = await self.harness.add_user_mount(
            conversation_id, host_path=host_path, alias=alias, mode=mode
        )
        return {"conversation_id": conversation_id, "mount": mount}

    async def remove_user_mount(self, conversation_id: str, alias: str) -> dict[str, Any]:
        removed = await self.harness.remove_user_mount(conversation_id, alias)
        return {"conversation_id": conversation_id, "alias": alias, "removed": removed}

    async def mcp_catalog(self) -> dict[str, Any]:
        mcp_ext = self.harness.extra_context.get("mcp_extension")
        if mcp_ext is None:
            return {"enabled": False, "servers": [], "tools": []}
        return mcp_ext.get_catalog()

    async def mcp_reload(self) -> dict[str, Any]:
        mcp_ext = self.harness.extra_context.get("mcp_extension")
        if mcp_ext is None:
            return {"reloaded": False, "reason": "mcp_extension_not_installed"}
        await self.harness.reload_extension(mcp_ext)
        return {"reloaded": True, "catalog": mcp_ext.get_catalog()}

    async def stream_conversation_events(
        self,
        conversation_id: str,
        *,
        tail_limit: int = 50,
        heartbeat_s: float = 15.0,
    ) -> AsyncIterator[str]:
        """Commit-driven SSE generator: emits initial tail snapshot, then live deltas/events."""
        conv = await self.get_conversation(conversation_id)
        traj = await self.get_trajectory(conversation_id, limit=tail_limit, include_system=True)
        yield format_sse_frame(
            "snapshot",
            {
                "conversation": conv,
                "trajectory": traj,
                "compaction_thresholds": {
                    "background_tokens": self.harness.settings.runtime.compaction.background_tokens,
                    "blocking_tokens": self.harness.settings.runtime.compaction.blocking_tokens,
                },
            },
        )

        event_iter = self.harness.watch_events(conversation_id).__aiter__()
        while True:
            try:
                ev = await asyncio.wait_for(event_iter.__anext__(), timeout=heartbeat_s)
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
                continue
            except StopAsyncIteration:
                break

            if ev.event_type == "snapshot_required":
                fresh_conv = await self.get_conversation(conversation_id)
                fresh_traj = await self.get_trajectory(
                    conversation_id, limit=tail_limit, include_system=True
                )
                yield format_sse_frame(
                    "snapshot",
                    {
                        "conversation": fresh_conv,
                        "trajectory": fresh_traj,
                        "reason": "subscriber_lag_refresh",
                    },
                )
                continue

            yield format_sse_frame(ev.event_type, ev.to_dict())


class ServiceRuntimeManager:
    """Singleton lifespan manager for FastAPI server."""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        profile: str | None = None,
        gateway: ModelGateway | None = None,
    ) -> None:
        self._config_path = config_path
        self._profile = profile or os.environ.get("PRINE_PROFILE", "default")
        self._gateway = gateway
        self.harness: PrineHarness | None = None
        self.controller: PrineServiceController | None = None

    async def startup(self) -> PrineServiceController:
        if self.controller is not None:
            return self.controller
        try:
            from dotenv import load_dotenv  # type: ignore[import-not-found]

            load_dotenv()
        except ImportError:
            pass
        settings = PrineSettings.load(self._config_path, profile=self._profile)
        self.harness = await assemble_harness(settings, gateway=self._gateway)
        self.controller = PrineServiceController(self.harness)
        return self.controller

    async def shutdown(self) -> None:
        if self.harness is not None:
            await self.harness.close()
            self.harness = None
            self.controller = None


__all__ = [
    "BusyConversationError",
    "PrineServiceController",
    "ServiceRuntimeManager",
    "format_sse_frame",
]
