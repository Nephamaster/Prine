from __future__ import annotations

import json
import os
from typing import Any

from ...config.settings import PrineSettings
from ...kernel.model_gateway import ModelGateway, create_model_gateway
from .store import MemoryStore


class MemoryDistiller:
    """
    Off-lock single lightweight LLM distillation:
      - Exactly 1 LLM call (`complete_json`) per completed turn (never holds SQLite lock during LLM call).
      - Supports independent `memory.model` / `base_url` / `api_key_env`, falling back to main gateway.
      - Evolves Evergreen slots via ADD / UPDATE / SUPERSEDE and extracts Reflections.
    """

    def __init__(
        self,
        settings: PrineSettings,
        memory_store: MemoryStore,
        fallback_gateway: ModelGateway,
        *,
        dedicated_gateway: ModelGateway | None = None,
    ) -> None:
        self.settings = settings
        self.memory_store = memory_store
        self._fallback_gateway = fallback_gateway
        self._dedicated_gateway = dedicated_gateway
        self.llm_call_count = 0

    def _resolve_gateway_and_model(self) -> tuple[ModelGateway, str]:
        mem_cfg = self.settings.memory
        model_id = mem_cfg.model.strip() or self.settings.model.id
        if self._dedicated_gateway is not None:
            return self._dedicated_gateway, model_id
        if mem_cfg.base_url.strip() or mem_cfg.api.strip():
            api_key = os.environ.get(mem_cfg.api_key_env or self.settings.model.api_key_env, "")
            self._dedicated_gateway = create_model_gateway(
                self.settings.model,
                api_override=mem_cfg.api.strip() or None,
                base_url_override=mem_cfg.base_url.strip() or None,
                api_key_override=api_key,
                model_id_override=model_id,
            )
            return self._dedicated_gateway, model_id
        return self._fallback_gateway, model_id

    async def distill_turn(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        user_text: str,
        assistant_text: str,
        tool_summaries: list[str] | None = None,
    ) -> dict[str, Any]:
        # 1. Read existing active evergreen slots BEFORE calling LLM (lock released immediately)
        existing_slots = await self.memory_store.list_evergreen_slots(status="active")
        existing_brief = [
            {"slot_key": s["slot_key"], "note": s["note"], "importance": s["importance"]}
            for s in existing_slots[:25]
        ]

        gateway, model_id = self._resolve_gateway_and_model()
        prompt_payload = {
            "user": user_text[:2000],
            "assistant": assistant_text[:2000],
            "tools": (tool_summaries or [])[:8],
            "existing_evergreen_slots": existing_brief,
        }
        system_prompt = (
            "You are a memory distillation engine. In ONE JSON response, extract:\n"
            "1. daily_episode: {category, importance (1-10), confidence (0-1), summary, tags: []}\n"
            "2. evergreen_ops: list of durable user preferences/facts to ADD, UPDATE, or SUPERSEDE "
            "existing_evergreen_slots (each: {action: 'ADD'|'UPDATE'|'SUPERSEDE', slot_key, note, importance, confidence, tags})\n"
            "3. reflections: list of reusable agent operational lessons if an error or correction occurred "
            "(each: {lesson, trigger_pattern, recommendation, importance, confidence, tags})\n"
            "Return strict JSON only."
        )

        # 2. Single off-lock LLM call!
        self.llm_call_count += 1
        raw = await gateway.complete_json(
            model=model_id,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)},
            ],
        )

        # 3. Short SQLite write transactions
        ep_data = raw.get("daily_episode") if isinstance(raw.get("daily_episode"), dict) else {}
        summary = str(ep_data.get("summary") or f"User: {user_text[:120]}").strip()
        ep_id, created = await self.memory_store.insert_daily_episode(
            conversation_id=conversation_id,
            turn_id=turn_id,
            category=str(ep_data.get("category") or "info"),
            importance=int(ep_data.get("importance", 5) or 5),
            confidence=float(ep_data.get("confidence", 0.8) or 0.8),
            summary=summary,
            structured={
                "tags": ep_data.get("tags") or [],
                "facts": ep_data.get("facts") or [],
                "decisions": ep_data.get("decisions") or [],
            },
        )

        evergreen_results: list[dict[str, Any]] = []
        if created:
            for op in raw.get("evergreen_ops") or []:
                if not isinstance(op, dict) or not op.get("note"):
                    continue
                res = await self.memory_store.apply_evergreen_op(
                    action=str(op.get("action") or "ADD"),
                    slot_key=str(op.get("slot_key") or "general.preference"),
                    note=str(op["note"]).strip(),
                    importance=int(op.get("importance", 7) or 7),
                    confidence=float(op.get("confidence", 0.85) or 0.85),
                    tags=[str(t) for t in (op.get("tags") or [])],
                    source_conv_id=conversation_id,
                    source_turn_id=turn_id,
                )
                evergreen_results.append(res)

            reflection_ids: list[str] = []
            for rf in raw.get("reflections") or []:
                if not isinstance(rf, dict) or not rf.get("lesson"):
                    continue
                rid = await self.memory_store.add_reflection(
                    lesson=str(rf["lesson"]).strip(),
                    trigger_pattern=str(rf.get("trigger_pattern") or ""),
                    recommendation=str(rf.get("recommendation") or ""),
                    confidence=float(rf.get("confidence", 0.7) or 0.7),
                    importance=int(rf.get("importance", 6) or 6),
                    tags=[str(t) for t in (rf.get("tags") or [])],
                    source_conv_id=conversation_id,
                    source_turn_id=turn_id,
                    min_confidence=self.settings.memory.reflection_min_confidence,
                    max_active=self.settings.memory.reflection_max_active,
                )
                if rid:
                    reflection_ids.append(rid)
        else:
            reflection_ids = []

        return {
            "episode_id": ep_id,
            "created": created,
            "evergreen_ops": evergreen_results,
            "reflection_ids": reflection_ids,
        }
