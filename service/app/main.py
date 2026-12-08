from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from .runtime import BusyConversationError, PrineServiceController, ServiceRuntimeManager
from .schemas import (
    AddMountRequest,
    CompactRequest,
    CreateConversationRequest,
    ResolveWaitRequest,
    SubmitRequest,
    UpdateModelSettingsRequest,
)


def create_app(
    *,
    config_path: Path | None = None,
    profile: str | None = None,
    controller: PrineServiceController | None = None,
) -> Any:
    """Build FastAPI application wired to PrineServiceController."""
    try:
        from fastapi import FastAPI, HTTPException, Query  # type: ignore[import-not-found]
        from fastapi.middleware.cors import CORSMiddleware  # type: ignore[import-not-found]
        from fastapi.responses import StreamingResponse  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "FastAPI is required to run the HTTP server. Install dependencies via `pip install -r requirements.txt`."
        ) from exc

    manager = ServiceRuntimeManager(config_path=config_path, profile=profile)
    state: dict[str, PrineServiceController | None] = {"controller": controller}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if state["controller"] is None:
            state["controller"] = await manager.startup()
        try:
            yield
        finally:
            if controller is None:
                await manager.shutdown()

    app = FastAPI(title="Prine v2 Runtime API", version="2.0.0", lifespan=lifespan)

    # Configure CORS from settings when available
    try:
        from harness.config.settings import PrineSettings

        cfg = (
            controller.harness.settings
            if controller is not None
            else PrineSettings.load(config_path, profile=profile or "default")
        )
        origins = list(cfg.service.cors_origins)
        origin_regex = "|".join(cfg.service.cors_origin_regexes) if cfg.service.cors_origin_regexes else None
    except Exception:
        origins = ["http://127.0.0.1:1357", "http://localhost:1357"]
        origin_regex = r"^http://10\.108\.18\.\d+:1357$"

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_origin_regex=origin_regex,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _ctrl() -> PrineServiceController:
        c = state["controller"]
        if c is None:
            raise HTTPException(status_code=503, detail="Prine runtime not initialized")
        return c

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        return await _ctrl().health()

    @app.get("/api/v1/settings/model")
    async def get_model_settings() -> dict[str, Any]:
        return await _ctrl().get_model_settings()

    @app.put("/api/v1/settings/model")
    async def update_model_settings(req: UpdateModelSettingsRequest) -> dict[str, Any]:
        try:
            return await _ctrl().update_model_settings(
                id=req.id,
                api=req.api,
                base_url=req.base_url,
                api_key_env=req.api_key_env,
                api_key=req.api_key,
                clear_api_key_override=req.clear_api_key_override,
                context_window_tokens=req.context_window_tokens,
                max_output_tokens=req.max_output_tokens,
                clear_max_output_tokens=req.clear_max_output_tokens,
                temperature=req.temperature,
                clear_temperature=req.clear_temperature,
                reasoning_effort=req.reasoning_effort,
                clear_reasoning_effort=req.clear_reasoning_effort,
                reasoning_summary=req.reasoning_summary,
                clear_reasoning_summary=req.clear_reasoning_summary,
                request_timeout_s=req.request_timeout_s,
                persist_to_config=req.persist_to_config,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/conversations")
    async def list_conversations(include_children: bool = False) -> dict[str, Any]:
        return await _ctrl().list_conversations(include_children=include_children)

    @app.post("/api/v1/conversations")
    async def create_conversation(req: CreateConversationRequest) -> dict[str, Any]:
        return await _ctrl().create_conversation(
            title=req.title, conversation_id=req.conversation_id
        )

    @app.get("/api/v1/conversations/{conversation_id}")
    async def get_conversation(conversation_id: str) -> dict[str, Any]:
        try:
            return await _ctrl().get_conversation(conversation_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/v1/conversations/{conversation_id}")
    async def delete_conversation(conversation_id: str) -> dict[str, Any]:
        try:
            return await _ctrl().delete_conversation(conversation_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/conversations/{conversation_id}/trajectory")
    async def get_trajectory(
        conversation_id: str,
        before_seq: int | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
        include_system: bool = Query(default=True),
    ) -> dict[str, Any]:
        try:
            return await _ctrl().get_trajectory(
                conversation_id,
                before_seq=before_seq,
                limit=limit,
                include_system=include_system,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/conversations/{conversation_id}/submissions")
    async def submit(conversation_id: str, req: SubmitRequest) -> dict[str, Any]:
        try:
            return await _ctrl().submit(
                conversation_id,
                content=req.content,
                request_id=req.request_id,
                when_busy=req.when_busy,
                response_style=req.response_style,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BusyConversationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/conversations/{conversation_id}/events")
    async def stream_events(conversation_id: str, tail_limit: int = 50):
        try:
            await _ctrl().get_conversation(conversation_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        return StreamingResponse(
            _ctrl().stream_conversation_events(conversation_id, tail_limit=tail_limit),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/v1/conversations/{conversation_id}/waits/{wait_id}")
    async def resolve_wait(
        conversation_id: str, wait_id: str, req: ResolveWaitRequest
    ) -> dict[str, Any]:
        try:
            return await _ctrl().resolve_wait(
                conversation_id,
                wait_id,
                decision=req.decision,
                session_grant=req.session_grant,
                answer=req.answer,
                comment=req.comment,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/conversations/{conversation_id}/compact")
    async def compact(conversation_id: str, req: CompactRequest | None = None) -> dict[str, Any]:
        try:
            keep = req.keep_recent_entries if req else None
            return await _ctrl().compact(conversation_id, keep_recent_entries=keep)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/conversations/{conversation_id}/abort")
    async def abort(conversation_id: str) -> dict[str, Any]:
        try:
            return await _ctrl().abort(conversation_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/conversations/{conversation_id}/mounts")
    async def list_mounts(conversation_id: str) -> dict[str, Any]:
        try:
            return await _ctrl().list_mounts(conversation_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/conversations/{conversation_id}/mounts")
    async def add_mount(conversation_id: str, req: AddMountRequest) -> dict[str, Any]:
        from harness.environment.base import WorkspaceAccessError

        try:
            return await _ctrl().add_user_mount(
                conversation_id,
                host_path=req.host_path,
                alias=req.alias,
                mode=req.mode,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (WorkspaceAccessError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/v1/conversations/{conversation_id}/mounts/{alias}")
    async def remove_mount(conversation_id: str, alias: str) -> dict[str, Any]:
        try:
            return await _ctrl().remove_user_mount(conversation_id, alias)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/blobs/{ref_id}")
    async def read_blob(
        ref_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=6000, ge=1, le=50000),
    ) -> dict[str, Any]:
        try:
            return await _ctrl().read_blob(ref_id, offset=offset, limit=limit)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/mcp/catalog")
    async def mcp_catalog() -> dict[str, Any]:
        return await _ctrl().mcp_catalog()

    @app.post("/api/v1/mcp/reload")
    async def mcp_reload() -> dict[str, Any]:
        return await _ctrl().mcp_reload()

    return app


try:  # pragma: no cover - exposed for `uvicorn service.app.main:app`
    app = create_app()
except RuntimeError:
    app = None
