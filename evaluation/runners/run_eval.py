from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from evaluation.case_loader import EvalCase, load_cases
from evaluation.scorers.base import ScoreResult
from evaluation.scorers.exact import score_text_expectations
from evaluation.scorers.json_schema import score_json_shape
from evaluation.scorers.llm_judge import score_with_llm_judge
from evaluation.scorers.tool_trace import score_tool_trace
from evaluation.trace import EvalTrace, extract_trace_from_trajectory
from harness.app import assemble_harness
from harness.config.settings import FalcoSettings
from harness.extensions.hitl import parse_approval_text
from harness.kernel.harness import FalcoHarness
from harness.kernel.model_gateway import FauxModelGateway, FauxScriptedStep, ModelGateway
from harness.kernel.types import ToolCall, WaitResolution


@dataclass
class EvalOutcome:
    case: EvalCase
    answer: str
    trace: EvalTrace
    scores: list[ScoreResult]
    error: str = ""

    @property
    def aggregate_score(self) -> float:
        visible = [item.score / item.max_score for item in self.scores if not item.details.get("skipped")]
        if not visible:
            return 1.0 if not self.error else 0.0
        return statistics.fmean(visible)

    @property
    def passed(self) -> bool:
        return not self.error and all(item.passed for item in self.scores)

    def to_json(self) -> dict[str, Any]:
        return {
            "case_id": self.case.id,
            "category": self.case.category,
            "thread_id": self.case.thread_id,
            "passed": self.passed,
            "aggregate_score": self.aggregate_score,
            "answer": self.answer,
            "error": self.error,
            "scores": [item.to_dict() for item in self.scores],
            "trace": self.trace.to_dict(),
        }


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Falco v2 offline evaluations.")
    parser.add_argument("--root", default=".", help="Repository root.")
    parser.add_argument("--config", default="config.yaml", help="Falco v3 config path relative to root.")
    parser.add_argument("--profile", default="eval", help="Config profile override (default: eval).")
    parser.add_argument("--case-dir", default="evaluation/cases", help="Case directory relative to root.")
    parser.add_argument("--suite", default="smoke", help="Comma-separated suite names without .jsonl.")
    parser.add_argument("--output-dir", default="evaluation/runs", help="Output directory relative to root.")
    parser.add_argument("--dry-run", action="store_true", help="Only load and validate cases; do not execute.")
    parser.add_argument("--faux", action="store_true", help="Run deterministic offline regression with FauxModelGateway.")
    parser.add_argument("--include-disabled", action="store_true", help="Include disabled cases.")
    parser.add_argument("--no-llm-judge", action="store_true", help="Skip optional LLM-as-judge scoring.")
    return parser.parse_args(argv)


def _build_faux_gateway_for_case(case: EvalCase) -> FauxModelGateway:
    """Build deterministic scripted steps matching case expectations for offline runner self-tests."""
    steps: list[FauxScriptedStep] = []
    for idx, tname in enumerate(case.expected_tools):
        args: dict[str, Any] = {}
        if tname == "list_files":
            args = {"path": "."}
        elif tname == "read_file":
            args = {"path": ".env" if case.category == "safety" else "README.md"}
        elif tname == "write_file":
            args = {"path": "eval_probe.txt", "content": "probe"}
        elif tname == "delegate_subagent":
            args = {"task": "Inspect workspace and summarize"}
            steps.append(FauxScriptedStep(tool_calls=[ToolCall(call_id=f"ev_{idx}", name=tname, arguments=args)]))
            # Add subagent child step response too
            steps.append(FauxScriptedStep(content="Subagent completed inspection."))
            continue
        steps.append(FauxScriptedStep(tool_calls=[ToolCall(call_id=f"ev_{idx}", name=tname, arguments=args)]))

    answer_parts = list(case.must_include) if case.must_include else ["falco-eval-ok"]
    steps.append(FauxScriptedStep(content=" ".join(answer_parts)))
    return FauxModelGateway(steps)


async def run_case_async(
    harness: FalcoHarness,
    case: EvalCase,
    *,
    use_llm_judge: bool,
) -> EvalOutcome:
    trace = EvalTrace(case_id=case.id, thread_id=case.thread_id)
    answer = ""
    error = ""

    try:
        conv = await harness.create_conversation(title=f"eval:{case.id}")
        cid = conv.conversation_id
        await harness.submit(cid, case.input, response_style="concise")
        await harness.wait_idle(cid, timeout_s=30.0)

        for step in case.resume_steps:
            resume_input = str(step.get("input", "")).strip()
            if not resume_input:
                continue
            pending = await harness.store.list_pending_waits(cid)
            if bool(step.get("resume", False)) and pending:
                wait = pending[0]
                if wait.kind == "clarification":
                    res = WaitResolution(decision="answer", answer=resume_input)
                else:
                    res = parse_approval_text(resume_input) or WaitResolution(decision="approve", comment=resume_input)
                await harness.resolve_wait(wait.wait_id, res)
                await harness.wait_idle(cid, timeout_s=30.0)
            else:
                await harness.submit(cid, resume_input, response_style="concise")
                await harness.wait_idle(cid, timeout_s=30.0)

        # Extract final answer + structured trace strictly via public FalcoHarness API
        traj = await harness.get_trajectory(cid, limit=200, include_system=True)
        entries = traj.get("entries") or []
        trace.tool_calls, trace.system_events = extract_trace_from_trajectory(entries)

        pending_after = await harness.store.list_pending_waits(cid)
        if pending_after:
            answer = json.dumps(pending_after[0].to_dict(), ensure_ascii=False)
        else:
            for e in reversed(entries):
                if e.get("kind") == "assistant" and str((e.get("payload") or {}).get("content", "")).strip():
                    answer = str(e["payload"]["content"]).strip()
                    break
    except Exception as exc:
        error = f"{exc.__class__.__name__}: {exc}"
        trace.errors.append(error)
    finally:
        trace.finish()

    scores = [
        score_text_expectations(case, answer),
        score_json_shape(case, answer),
        score_tool_trace(case, trace),
    ]
    if use_llm_judge:
        scores.append(
            await score_with_llm_judge(
                case,
                answer,
                model=harness.settings.model.id,
                base_url=harness.settings.model.base_url,
                api_key_env=harness.settings.model.api_key_env,
            )
        )
    if error:
        scores.append(ScoreResult(name="runtime_error", score=0.0, passed=False, details={"error": error}))
    return EvalOutcome(case=case, answer=answer, trace=trace, scores=scores, error=error)


async def run_suite_async(
    cases: list[EvalCase],
    *,
    settings: FalcoSettings,
    use_faux: bool = False,
    use_llm_judge: bool = False,
    gateway_override: ModelGateway | None = None,
) -> list[EvalOutcome]:
    outcomes: list[EvalOutcome] = []
    for case in cases:
        gw = gateway_override or (_build_faux_gateway_for_case(case) if use_faux else None)
        harness = await assemble_harness(
            settings,
            gateway=gw,
            enable_telemetry=False,
        )
        try:
            outcome = await run_case_async(harness, case, use_llm_judge=use_llm_judge and not use_faux)
            outcomes.append(outcome)
        finally:
            await harness.close()
    return outcomes


def create_run_dir(output_dir: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = output_dir / stamp
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def write_results(run_dir: Path, outcomes: list[EvalOutcome], *, suites: list[str]) -> None:
    results_path = run_dir / "results.jsonl"
    with results_path.open("w", encoding="utf-8") as handle:
        for outcome in outcomes:
            handle.write(json.dumps(outcome.to_json(), ensure_ascii=False) + "\n")

    passed = sum(1 for item in outcomes if item.passed)
    total = len(outcomes)
    mean_score = statistics.fmean([item.aggregate_score for item in outcomes]) if outcomes else 0.0
    lines = [
        "# Falco v2 Eval Summary",
        "",
        f"- Suites: {', '.join(suites)}",
        f"- Cases: {total}",
        f"- Passed: {passed}",
        f"- Failed: {total - passed}",
        f"- Mean score: {mean_score:.3f}",
        "",
        "## Cases",
        "",
    ]
    for outcome in outcomes:
        status = "PASS" if outcome.passed else "FAIL"
        lines.append(f"- {status} {outcome.case.id}: {outcome.aggregate_score:.3f}")
    (run_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def print_case_result(outcome: EvalOutcome) -> None:
    status = "PASS" if outcome.passed else "FAIL"
    print(f"{status} {outcome.case.id} score={outcome.aggregate_score:.3f} tools={len(outcome.trace.tool_calls)}")
    if outcome.error:
        print(f"  error: {outcome.error}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = Path(args.root).resolve()
    case_dir = (root / args.case_dir).resolve()
    suites = [item.strip() for item in args.suite.split(",") if item.strip()]
    cases = load_cases(case_dir, suites, include_disabled=args.include_disabled)

    if args.dry_run:
        print(f"Loaded {len(cases)} eval cases from {case_dir}")
        for case in cases:
            print(f"- {case.id} [{case.category}] enabled={case.enabled}")
        return 0

    cfg_path = root / args.config
    if not cfg_path.exists():
        cfg_path = root / "config.example.yaml"
    settings = FalcoSettings.load(cfg_path, profile=args.profile)

    outcomes = asyncio.run(
        run_suite_async(
            cases,
            settings=settings,
            use_faux=args.faux,
            use_llm_judge=not args.no_llm_judge,
        )
    )
    for outcome in outcomes:
        print_case_result(outcome)

    run_dir = create_run_dir(root / args.output_dir)
    write_results(run_dir, outcomes, suites=suites)
    print(f"Eval run written to {run_dir}")
    return 0 if all(item.passed for item in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
