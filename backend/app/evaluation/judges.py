"""LLM-as-a-judge providers (spec §6.5), delegated to ``rag_composer.evaluation.judges``."""

from __future__ import annotations

import time
from typing import Any, Callable

import httpx  # noqa: F401 - tests patch ``app.evaluation.judges.httpx.post``

from app.core.anthropic_vertex import (
    ANTHROPIC_VERTEX_VERSION,
    BACKOFF_BASE_SECONDS,
    MAX_ATTEMPTS,
    RETRYABLE_STATUS,
    AnthropicVertexClient,
    redact_project,
)
from app.core.config import ArenaSettings
from app.core.gcp_clients import get_access_token, get_genai_client
from app.core.models_catalog import VERTEX_GENAI_EVAL_LABEL, VERTEX_GENAI_EVAL_MODEL_ID
from app.evaluation.vertex_eval import (
    JudgeHTTPError,
    JudgeResponseError,
    JudgeResult,
    JudgeVerdict,
    MAX_RATIONALE_CHARS,
    PROVIDER_VERTEX_GENAI_EVAL,
    VertexGenAIEvalJudge,
)
from rag_composer.evaluation.judges import (
    JUDGE_KEYS,
    METRIC_KEYS,
    PROVIDER_ANTHROPIC_VERTEX,
    PROVIDER_VERTEX_GEMINI,
    ClaudeVertexJudge,
    GeminiJudge as _BaseGeminiJudge,
    Judge,
    judge_display_name as _base_judge_display_name,
    judge_service_label_for,
    parse_judge_json,
)


def judge_display_name(model: str) -> str:
    """Human label for a judge model id, honoring RAG Arena's ``VERTEX_GENAI_EVAL_LABEL``."""
    if model.strip() == VERTEX_GENAI_EVAL_MODEL_ID:
        return VERTEX_GENAI_EVAL_LABEL
    return _base_judge_display_name(model)


def judge_service_label(settings: ArenaSettings) -> str:
    """Stage ``service`` label for the evaluate stage, built from settings."""
    return f"Vertex AI · {judge_display_name(settings.judge_model)} (judge)"


def _redact(message: str, settings: ArenaSettings) -> str:
    return redact_project(message, settings.gcp_project_id)


class AnthropicVertexJudge(ClaudeVertexJudge):
    """``ArenaSettings`` adapter over ``rag_composer.ClaudeVertexJudge``."""

    provider = PROVIDER_ANTHROPIC_VERTEX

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
        if model is None and settings.judge_provider != self.provider:
            raise ValueError(f"AnthropicVertexJudge requires JUDGE_PROVIDER={self.provider}")
        self._settings = settings
        resolved_model = model or settings.judge_model
        resolved_location = location or settings.judge_location
        client = AnthropicVertexClient(
            project_id=settings.gcp_project_id,
            model=resolved_model,
            location=resolved_location,
            attempt_timeout_seconds=float(settings.judge_timeout_seconds),
            budget_seconds=float(settings.query_timeout_seconds),
            token_provider=token_provider or (lambda: get_access_token(settings)),
            sleep=sleep,
            clock=clock,
            error_cls=JudgeHTTPError,  # type: ignore[arg-type]
        )
        super().__init__(
            project_id=settings.gcp_project_id,
            model=resolved_model,
            location=resolved_location,
            max_tokens=settings.judge_max_tokens,
            attempt_timeout_seconds=float(settings.judge_timeout_seconds),
            budget_seconds=float(settings.query_timeout_seconds),
            client=client,
        )


class GeminiJudge(_BaseGeminiJudge):
    """``ArenaSettings`` adapter over ``rag_composer.GeminiJudge`` (lazy ``get_genai_client`` lookup)."""

    provider = PROVIDER_VERTEX_GEMINI

    def __init__(self, settings: ArenaSettings, *, model: str | None = None, location: str | None = None) -> None:
        if not isinstance(settings, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance")
        if model is None and settings.judge_provider != "gemini":
            raise ValueError("GeminiJudge requires JUDGE_PROVIDER=gemini")
        self._settings = settings
        resolved_model = model or settings.judge_model
        resolved_location = location or settings.vertex_genai_location
        super().__init__(
            project_id=settings.gcp_project_id,
            model=resolved_model,
            location=resolved_location,
            max_tokens=settings.judge_max_tokens,
        )

    def _get_genai_client(self) -> Any:
        # Resolve dynamically via ``get_genai_client`` so tests patching ``app.evaluation.judges.get_genai_client`` work.
        return get_genai_client(self._settings, location=self.location)


def build_judge(settings: ArenaSettings, spec: Any | None = None) -> Judge:
    """Return the judge for the selected catalog ``spec`` (a ``ModelSpec``), else the ``JUDGE_*`` settings judge."""
    if not isinstance(settings, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance")
    if spec is not None:
        provider, model, location = getattr(spec, "provider", ""), getattr(spec, "id", ""), getattr(spec, "location", "")
        if provider == PROVIDER_ANTHROPIC_VERTEX:
            return AnthropicVertexJudge(settings, model=model, location=location)
        if provider == PROVIDER_VERTEX_GEMINI:
            return GeminiJudge(settings, model=model, location=location)
        if provider == PROVIDER_VERTEX_GENAI_EVAL or model == VERTEX_GENAI_EVAL_MODEL_ID:
            return VertexGenAIEvalJudge(settings, model=model or VERTEX_GENAI_EVAL_MODEL_ID, location=location or None)
        raise ValueError(f"Unsupported judge provider {provider!r} for model {model!r}")
    if settings.judge_model == VERTEX_GENAI_EVAL_MODEL_ID or settings.judge_provider == PROVIDER_VERTEX_GENAI_EVAL:
        return VertexGenAIEvalJudge(settings)
    if settings.judge_provider == AnthropicVertexJudge.provider:
        return AnthropicVertexJudge(settings)
    if settings.judge_provider == "gemini":
        return GeminiJudge(settings)
    raise ValueError(f"Unsupported JUDGE_PROVIDER {settings.judge_provider!r}")


__all__ = [
    "ANTHROPIC_VERTEX_VERSION",
    "AnthropicVertexJudge",
    "BACKOFF_BASE_SECONDS",
    "ClaudeVertexJudge",
    "GeminiJudge",
    "JUDGE_KEYS",
    "Judge",
    "JudgeHTTPError",
    "JudgeResponseError",
    "JudgeResult",
    "JudgeVerdict",
    "MAX_ATTEMPTS",
    "MAX_RATIONALE_CHARS",
    "METRIC_KEYS",
    "PROVIDER_ANTHROPIC_VERTEX",
    "PROVIDER_VERTEX_GEMINI",
    "PROVIDER_VERTEX_GENAI_EVAL",
    "RETRYABLE_STATUS",
    "VertexGenAIEvalJudge",
    "build_judge",
    "judge_display_name",
    "judge_service_label",
    "judge_service_label_for",
    "parse_judge_json",
]
