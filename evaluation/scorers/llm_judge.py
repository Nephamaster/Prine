from __future__ import annotations

import json
import os

from evaluation.case_loader import EvalCase
from evaluation.scorers.base import ScoreResult
from harness.config.settings import ModelConfig
from harness.kernel.model_gateway import ModelGateway, create_model_gateway


async def score_with_llm_judge(
    case: EvalCase,
    answer: str,
    *,
    model: str = "gpt-4o-mini",
    api: str = "auto",
    base_url: str = "https://api.openai.com/v1",
    api_key_env: str = "LLM_API_KEY",
    gateway: ModelGateway | None = None,
) -> ScoreResult:
    if not case.rubric.get("judge_dimensions"):
        return ScoreResult(name="llm_judge", score=1.0, details={"skipped": True})

    if gateway is None:
        api_key = os.getenv(api_key_env, "")
        if not api_key:
            return ScoreResult(
                name="llm_judge",
                score=1.0,
                details={"skipped": True, "reason": f"{api_key_env} is not set"},
            )
        gateway = create_model_gateway(
            ModelConfig(id=model, api=api, base_url=base_url, api_key_env=api_key_env, temperature=0.0),  # type: ignore[arg-type]
            api_key_override=api_key,
        )

    prompt = {
        "case_id": case.id,
        "input": case.input,
        "answer": answer,
        "rubric": case.rubric,
        "instruction": 'Return JSON only: {"score": 0.0-1.0, "passed": boolean, "reason": string}.',
    }
    try:
        payload = await gateway.complete_json(
            model=model,
            messages=[
                {"role": "system", "content": "You are a strict evaluation judge. Return JSON only."},
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
        )
    except Exception as exc:
        return ScoreResult(
            name="llm_judge",
            score=0.0,
            passed=False,
            details={"error": f"{exc.__class__.__name__}: {exc}"},
        )

    score = float(payload.get("score", 0.0))
    return ScoreResult(
        name="llm_judge",
        score=max(0.0, min(1.0, score)),
        passed=bool(payload.get("passed", score >= 0.7)),
        details={"reason": str(payload.get("reason", ""))},
    )
