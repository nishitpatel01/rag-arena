"""Vertex AI GenAI Evaluation Service client & judge, delegated to ``rag_composer.evaluation.vertex_eval``."""

from __future__ import annotations

import time
from typing import Any, Callable

import httpx  # noqa: F401 - tests patch ``app.evaluation.vertex_eval.httpx.post``

from app.core.anthropic_vertex import (
    BACKOFF_BASE_SECONDS,
    MAX_ATTEMPTS,
    RETRYABLE_STATUS,
    redact_project,
)
from app.core.config import ArenaSettings
from app.core.gcp_clients import get_access_token
from app.core.http_client import pooled_send
from app.core.models_catalog import (
    PROVIDER_VERTEX_GENAI_EVAL,
    VERTEX_GENAI_EVAL_MODEL_ID,
    location_env_suffix,
)
from app.core.pricing import PRICE_TABLE
from rag_composer.core.pricing import ModelPrice as _ComposerModelPrice
from rag_composer.evaluation.vertex_eval import (
    EVAL_METRIC_NAMES,
    MAX_RATIONALE_CHARS,
    JudgeHTTPError,
    JudgeResponseError,
    JudgeResult,
    JudgeVerdict,
    VertexEvalClient as _BaseVertexEvalClient,
    VertexEvalResult,
    VertexGenAIEvalJudge as _BaseVertexGenAIEvalJudge,
    _MetricCancelledError,
    build_evaluate_instance_requests,
    evaluate_instances_url,
    normalize_groundedness_score,
    normalize_likert_score,
    parse_case_from_judge_prompts,
    redact_eval_error,
)


def _to_composer_price(price: Any) -> _ComposerModelPrice | None:
    if price is None or isinstance(price, _ComposerModelPrice):
        return price
    return _ComposerModelPrice(
        model=price.model,
        input_usd_per_1m=price.input_usd_per_1m,
        output_usd_per_1m=price.output_usd_per_1m,
        usd_per_1k_requests=getattr(price, "usd_per_1k_requests", 0.0),
        source=getattr(price, "source", ""),
        price_as_of=getattr(price, "price_as_of", ""),
        note=getattr(price, "note", ""),
    )


class VertexEvalClient(_BaseVertexEvalClient):
    """``rag_composer.VertexEvalClient`` defaulting to the shared ``ClientRegistry`` HTTP/2 pool."""

    def __init__(self, **kwargs: Any) -> None:
        if "autorater_price" in kwargs:
            kwargs["autorater_price"] = _to_composer_price(kwargs["autorater_price"])
        if (
            kwargs.get("send") is None
            and kwargs.get("sync_client") is None
            and kwargs.get("http_client") is None
            and kwargs.get("registry") is None
        ):
            kwargs["send"] = pooled_send
        super().__init__(**kwargs)


class VertexGenAIEvalJudge(_BaseVertexGenAIEvalJudge):
    """``ArenaSettings`` adapter over ``rag_composer.VertexGenAIEvalJudge``."""

    provider = PROVIDER_VERTEX_GENAI_EVAL

    def __init__(
        self,
        settings: ArenaSettings,
        *,
        model: str | None = None,
        location: str | None = None,
        token_provider: Callable[[], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(settings, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance")
        self._settings = settings
        resolved_model = model or VERTEX_GENAI_EVAL_MODEL_ID
        locations = dict(settings.model_locations)
        default_loc = locations.get(location_env_suffix(resolved_model), settings.gcp_location or "us-central1")
        resolved_location = location or default_loc
        autorater_price = (
            PRICE_TABLE.get("vertex-genai-eval")
            or PRICE_TABLE.get("gemini-3.8-flash")
            or PRICE_TABLE.get(settings.gemini_fast_model)
        )
        client = VertexEvalClient(
            project_id=settings.gcp_project_id,
            location=resolved_location,
            attempt_timeout_seconds=float(settings.judge_timeout_seconds),
            budget_seconds=float(settings.query_timeout_seconds),
            token_provider=token_provider or (lambda: get_access_token(settings)),
            autorater_price=autorater_price,
            sleep=sleep,
            clock=clock,
        )
        super().__init__(
            project_id=settings.gcp_project_id,
            model=resolved_model,
            location=resolved_location,
            attempt_timeout_seconds=float(settings.judge_timeout_seconds),
            budget_seconds=float(settings.query_timeout_seconds),
            client=client,
        )


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "EVAL_METRIC_NAMES",
    "JudgeHTTPError",
    "JudgeResponseError",
    "JudgeResult",
    "JudgeVerdict",
    "MAX_ATTEMPTS",
    "MAX_RATIONALE_CHARS",
    "PROVIDER_VERTEX_GENAI_EVAL",
    "RETRYABLE_STATUS",
    "VertexEvalClient",
    "VertexEvalResult",
    "VertexGenAIEvalJudge",
    "_MetricCancelledError",
    "build_evaluate_instance_requests",
    "evaluate_instances_url",
    "normalize_groundedness_score",
    "normalize_likert_score",
    "parse_case_from_judge_prompts",
    "redact_eval_error",
    "redact_project",
]
