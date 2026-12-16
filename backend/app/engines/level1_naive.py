"""Level 1: Naive Vector RAG — thin ``ArenaSettings`` adapter over ``rag_composer.engines.bigquery_naive``."""

from __future__ import annotations

import time
from typing import Any

from app.core.acl import CallerAccessContext, acl_refusal_answer, acl_stage_metadata
from app.core.config import ArenaSettings, get_settings
from app.core.gcp_clients import get_bigquery_client, get_genai_client
from app.core.models import EngineFlags, EngineResult, TokenUsage
from app.core.models_catalog import ModelSpec, spec_for_settings_model
from app.core.telemetry import StageEmitter
from app.engines.base import BaseRAGEngine
from app.engines.synthesis import SYNTHESIS_INSTRUCTION, build_synthesizer
from rag_composer.engines.bigquery_naive import (
    BigQueryNaiveConfig,
    BigQueryNaiveEngine as _SdkBigQueryNaiveEngine,
    build_vector_search_sql as _sdk_build_vector_search_sql,
    row_bbox as _row_bbox,
    row_to_document_chunk as _row_to_document_chunk,
    run_vector_search_job as _run_vector_search_job,
)
from rag_composer.engines.synthesis import ModelSpecLike, Synthesizer

_TOP_K = 5
_EMBEDDING_PREVIEW_DIMS = 4
_MAX_CONTEXT_CHUNK_CHARS = 2400
# rag-composer validates project_id non-empty at config construction; replay-mode engines refuse to run before I/O.
_REPLAY_PLACEHOLDER_PROJECT = "replay-unconfigured"


def build_vector_search_sql(
    project_id: str,
    dataset_id: str,
    table_id: str = "document_chunks",
    top_k: int = 5,
    include_solicitation_filter: bool = False,
    *,
    tier_profile: str = "naive",
    embedding_column: str = "embedding",
    include_acl_filter: bool = False,
    exclude_upload_prefix: str = "upl_",
) -> str:
    """Build parameterized BigQuery VECTOR_SEARCH SQL for pre-filtered dense COSINE retrieval."""
    return _sdk_build_vector_search_sql(
        project_id=project_id,
        dataset_id=dataset_id,
        table_id=table_id,
        top_k=top_k,
        include_solicitation_filter=include_solicitation_filter,
        tier_profile=tier_profile,
        embedding_column=embedding_column,
        include_acl_filter=include_acl_filter,
        exclude_upload_prefix=exclude_upload_prefix,
    )


def _sdk_project_id(settings: ArenaSettings) -> str:
    project_id = settings.gcp_project_id.strip()
    if project_id:
        return project_id
    return _REPLAY_PLACEHOLDER_PROJECT if not settings.is_live else ""


def _resolve_arena_settings_and_model(
    settings: ArenaSettings | None,
    synthesis_model: ModelSpec | None,
) -> tuple[ArenaSettings, ModelSpec]:
    resolved = get_settings() if settings is None else settings
    if not isinstance(resolved, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance or None")
    if synthesis_model is not None and not isinstance(synthesis_model, ModelSpec):
        raise TypeError("synthesis_model must be a ModelSpec or None")
    model = synthesis_model or spec_for_settings_model(resolved, resolved.gemini_fast_model)
    return resolved, model


def _check_live_and_uploads(
    engine: BaseRAGEngine,
    settings: ArenaSettings,
    query: str,
    solicitation_filter: str | None,
    *,
    reject_legacy_upload: bool = True,
) -> None:
    engine.validate_query_inputs(query, solicitation_filter)
    if not settings.is_live:
        raise RuntimeError(
            f"{type(engine).__name__} only runs in DEMO_MODE=live|record; replay is served by ReplayRAGEngine"
        )
    if reject_legacy_upload and solicitation_filter and solicitation_filter.startswith("upload_"):
        raise ValueError("Uploaded sessions are not indexed in BigQuery; upload ingestion is not available yet")


def _resolve_arena_synthesis(
    engine: Any,
    *,
    synthesizer: Synthesizer | None = None,
    model_spec: ModelSpecLike | None = None,
    genai_client: Any | None = None,
    fallback: Any,
) -> tuple[Synthesizer, ModelSpecLike]:
    """Use ``app.engines.synthesis.build_synthesizer`` so dynamic GCP factories, timeouts, and Claude auth apply."""
    if synthesizer is not None:
        return synthesizer, engine._resolve_model_spec(synthesizer=synthesizer, model_spec=model_spec)
    spec = model_spec if model_spec is not None else engine.synthesis_model
    if isinstance(spec, ModelSpec):
        return build_synthesizer(spec, engine.settings), spec
    return fallback(synthesizer=synthesizer, model_spec=model_spec, genai_client=genai_client)


async def _arena_acl_refusal_result(
    engine: Any,
    *,
    query: str,
    caller_access: CallerAccessContext,
    embedding_tokens: int,
    spec: ModelSpecLike,
    emitter: StageEmitter,
    start_perf: float,
    layout_source: str,
    skip_rerank_reason: str | None = None,
) -> EngineResult:
    """Emit a deterministic zero-leak refusal preserving RAG Arena's procurement refusal wording."""
    if skip_rerank_reason is not None:
        await emitter.skipped("rerank", reason=skip_rerank_reason)
    refusal = acl_refusal_answer(caller_access, query)
    acl_meta = acl_stage_metadata(engine.engine_id, caller_access)
    async with engine.stage(
        emitter,
        "synthesize",
        label="Row-level security refusal (0 authorized chunks)",
        service="ACL Policy (local)",
        request={"query": query, "context_chunks": 0, **acl_meta},
    ) as ctx:
        ctx.payload = {
            "model": spec.id,
            "answer": refusal,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "acl_access_denied": True,
            **acl_meta,
        }
    usage = TokenUsage(
        embedding_tokens=embedding_tokens,
        model=spec.id,
        embedding_model=engine.config.embedding_model,
    )
    return EngineResult(
        engine_id=engine.engine_id,
        engine_label=engine.engine_label,
        answer=refusal,
        citations=[],
        retrieved_chunks=[],
        agent_steps=[],
        latency_ms=max(1, int((time.perf_counter() - start_perf) * 1000)),
        cost_usd=round(engine._usage_cost(usage, spec.id), 8),
        stage_log=engine.stage_log_of(emitter),
        usage=usage,
        flags=EngineFlags(reranker_used=False, adk_runner_used=False, layout_source=layout_source),
    )


class Level1NaiveEngine(_SdkBigQueryNaiveEngine, BaseRAGEngine):
    """Level 1 Naive Vector RAG Engine: 360-char sliding windows + dense COSINE VECTOR_SEARCH."""

    engine_id: str = "level1_naive"
    engine_label: str = "Level 3: Naive Vector RAG (BigQuery)"
    tier_profile: str = "naive"
    stages: tuple[str, ...] = ("query_prep", "embed_query", "retrieve", "synthesize", "evaluate")

    def __init__(self, settings: ArenaSettings | None = None, *, synthesis_model: ModelSpec | None = None) -> None:
        """``synthesis_model`` is the run's selected catalog model; omitted -> the catalog entry for GEMINI_FAST_MODEL."""
        resolved, model = _resolve_arena_settings_and_model(settings, synthesis_model)
        sdk_config = BigQueryNaiveConfig(
            project_id=_sdk_project_id(resolved),
            dataset_id=resolved.bq_dataset,
            table_id=resolved.bq_table,
            location=resolved.gcp_location or None,
            genai_location=resolved.vertex_genai_location,
            default_model=resolved.gemini_fast_model,
            embedding_model=resolved.text_embedding_model,
            thinking_level=resolved.gemini_thinking_level,
            query_timeout_seconds=resolved.query_timeout_seconds,
            tier_profile=self.tier_profile,
            embedding_column="embedding",
            top_k=_TOP_K,
            max_citations=_TOP_K,
            synthesis_instruction=SYNTHESIS_INSTRUCTION,
        )
        self.settings: ArenaSettings = resolved
        self.synthesis_model: ModelSpec = model
        _SdkBigQueryNaiveEngine.__init__(self, sdk_config, model_spec=model)

    def _get_bigquery_client(self) -> Any:
        return get_bigquery_client(self.settings)

    def _get_genai_client(self) -> Any:
        return get_genai_client(self.settings)

    def _resolve_synthesis(
        self,
        *,
        synthesizer: Synthesizer | None = None,
        model_spec: ModelSpecLike | None = None,
        genai_client: Any | None = None,
    ) -> tuple[Synthesizer, ModelSpecLike]:
        return _resolve_arena_synthesis(
            self,
            synthesizer=synthesizer,
            model_spec=model_spec,
            genai_client=genai_client,
            fallback=super()._resolve_synthesis,
        )

    async def _acl_refusal_result(self, **kwargs: Any) -> EngineResult:
        return await _arena_acl_refusal_result(self, **kwargs)

    async def run_query(
        self,
        query: str,
        *,
        question_id: str | None = None,
        solicitation_filter: str | None = None,
        emitter: StageEmitter,
        caller_access: CallerAccessContext | None = None,
    ) -> EngineResult:
        """Execute Level 1 live: prep -> embed -> VECTOR_SEARCH -> synthesize, emitting each stage as it runs."""
        _check_live_and_uploads(self, self.settings, query, solicitation_filter)
        return await super().run_query(
            query,
            question_id=question_id,
            solicitation_filter=solicitation_filter,
            emitter=emitter,
            caller_access=caller_access,
        )


__all__ = [
    "Level1NaiveEngine",
    "_EMBEDDING_PREVIEW_DIMS",
    "_MAX_CONTEXT_CHUNK_CHARS",
    "_TOP_K",
    "_row_bbox",
    "_row_to_document_chunk",
    "_run_vector_search_job",
    "build_vector_search_sql",
]
