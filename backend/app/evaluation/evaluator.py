"""RAG Triad evaluation (spec §6.5), delegating prompt/scoring mechanics to ``rag_composer.evaluation.evaluator``."""

from __future__ import annotations

import asyncio
from functools import lru_cache
import json
from pathlib import Path

from app.core.acl import CallerAccessContext, acl_recording_question_id
from app.core.config import ArenaSettings, get_settings
from app.core.models import EngineResult, EvalOutcome
from app.core.models_catalog import ModelSpec, RunModels
from app.core.pricing import judge_cost_usd
from app.core.telemetry import StageEmitter
from app.engines.replay_engine import recording_store_for, replay_evaluation, replay_pair
from app.evaluation.judges import (
    MAX_RATIONALE_CHARS,
    PROVIDER_ANTHROPIC_VERTEX,
    PROVIDER_VERTEX_GENAI_EVAL,
    Judge,
    JudgeResponseError,
    build_judge,
    judge_service_label,
    judge_service_label_for,
)
from app.evaluation.vertex_eval import EVAL_METRIC_NAMES
from rag_composer.evaluation.evaluator import (
    _evaluate_stage_payload as _evaluate_payload,
    build_judge_system_prompt,
    build_judge_user_prompt,
    evaluate_engine_result as _base_evaluate_engine_result,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BENCHMARK_PATH = _PROJECT_ROOT / "data" / "golden_benchmarks" / "procurement_benchmark.json"
_MAX_BENCHMARK_QUESTIONS = 200


class _ArenaPricingProxy:
    """Delegate ``judge_cost_usd`` lookups to RAG Arena's live ``app.core.pricing`` table."""

    @staticmethod
    def judge_cost_usd(model: str, *, input_tokens: int, output_tokens: int) -> float:
        return judge_cost_usd(model, input_tokens=input_tokens, output_tokens=output_tokens)


_ARENA_PRICING = _ArenaPricingProxy()


@lru_cache(maxsize=4)
def _load_reference_answers(benchmark_path: str) -> dict[str, str]:
    """Load ``question_id -> reference_answer`` from the golden benchmark; malformed files raise."""
    path = Path(benchmark_path)
    if not path.is_file():
        raise FileNotFoundError(f"Benchmark catalog not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    questions = data.get("questions")
    if not isinstance(questions, list):
        raise ValueError(f"Benchmark catalog {path} has no 'questions' list")
    out: dict[str, str] = {}
    for item in questions[:_MAX_BENCHMARK_QUESTIONS]:
        if not isinstance(item, dict) or not item.get("question_id"):
            raise ValueError(f"Benchmark catalog {path} contains a question without question_id")
        ref = item.get("reference_answer") or item.get("ground_truth_answer")
        if ref:
            out[str(item["question_id"]).strip()] = str(ref).strip()
    return out


def lookup_reference_answer(question_id: str | None, benchmark_path: Path = DEFAULT_BENCHMARK_PATH) -> str | None:
    """Return the golden reference answer for ``question_id`` (None for ad-hoc questions)."""
    if not isinstance(question_id, str) or not question_id.strip():
        return None
    return _load_reference_answers(str(benchmark_path)).get(question_id.strip())


def evaluate_engine_result(
    query: str,
    result: EngineResult,
    reference_answer: str | None = None,
    settings: ArenaSettings | None = None,
    judge: Judge | None = None,
) -> EvalOutcome:
    """Judge an ``EngineResult`` with the configured judge (live/record only); returns metrics + judge provenance."""
    resolved = get_settings() if settings is None else settings
    if not isinstance(resolved, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance or None")
    if not resolved.is_live:
        raise RuntimeError("evaluate_engine_result judges live runs only; replay uses the recorded evaluation")
    active = build_judge(resolved) if judge is None else judge
    return _base_evaluate_engine_result(
        query,
        result,
        reference_answer=reference_answer,
        judge=active,
        pricing=_ARENA_PRICING,  # type: ignore[arg-type]
        allow_same_model=True,
    )


def _evaluate_request(judge: Judge, settings: ArenaSettings, has_reference: bool) -> dict[str, object]:
    """The judge request summary exactly as sent."""
    request: dict[str, object] = {
        "model": judge.model,
        "provider": judge.provider,
        "judge_provider": judge.provider,
        "judge_model": judge.model,
        "judge_location": judge.location,
        "reference_answer_used": has_reference,
    }
    if judge.provider == PROVIDER_VERTEX_GENAI_EVAL:
        request["metrics"] = list(EVAL_METRIC_NAMES)
        request["api_method"] = "evaluateInstances"
        return request
    request["max_tokens"] = settings.judge_max_tokens
    if judge.provider != PROVIDER_ANTHROPIC_VERTEX:
        request.update({"temperature": 0.0, "thinking_level": "LOW"})
    return request


def _judge_for_run(settings: ArenaSettings, judge_spec: ModelSpec | None) -> tuple[Judge, str]:
    """``(judge, evaluate-stage service label)`` for the run's selected judge model, else the ``JUDGE_*`` judge."""
    if judge_spec is None:
        return build_judge(settings), judge_service_label(settings)
    return build_judge(settings, judge_spec), judge_service_label_for(judge_spec.label)


async def run_evaluation(
    query: str,
    result: EngineResult,
    *,
    question_id: str | None,
    settings: ArenaSettings,
    emitter: StageEmitter,
    models: RunModels | None = None,
    solicitation_filter: str | None = None,
    caller_access: CallerAccessContext | None = None,
) -> EvalOutcome:
    """Emit the ``evaluate`` stage around the run's judge (live/record) or replay the recorded pair's judge."""
    if not isinstance(settings, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance")
    if models is not None and not isinstance(models, RunModels):
        raise TypeError("models must be a RunModels or None")
    if settings.demo_mode == "replay":
        lookup_qid = acl_recording_question_id(question_id, caller_access) if question_id else None
        return await replay_evaluation(
            recording_store_for(settings),
            engine_id=result.engine_id,
            question_id=lookup_qid,
            emitter=emitter,
            replay_speed=settings.replay_speed,
            pair=replay_pair(settings, models),
        )
    if models is not None and result.usage.model and result.usage.model == models.judge.id:
        raise ValueError(f"judge model {models.judge.id} also synthesized this answer; an LLM must not grade itself")
    judge, service = _judge_for_run(settings, models.judge if models else None)
    is_upload = isinstance(solicitation_filter, str) and solicitation_filter.startswith("upl_")
    is_restricted = bool(caller_access and caller_access.is_restricted)
    reference = None if (is_upload or is_restricted) else lookup_reference_answer(question_id)
    handle = await emitter.started(
        "evaluate", label="LLM-as-a-judge", service=service, request=_evaluate_request(judge, settings, bool(reference))
    )
    try:
        outcome = await asyncio.to_thread(evaluate_engine_result, query, result, reference, settings, judge)
    except BaseException as exc:
        await emitter.failed(handle, error=exc)
        raise
    await emitter.completed(handle, payload=_evaluate_payload(outcome))
    return outcome


__all__ = [
    "DEFAULT_BENCHMARK_PATH",
    "JudgeResponseError",
    "MAX_RATIONALE_CHARS",
    "build_judge_system_prompt",
    "build_judge_user_prompt",
    "evaluate_engine_result",
    "lookup_reference_answer",
    "run_evaluation",
]
