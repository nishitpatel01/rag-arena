"""Level 2: BigQuery Hybrid (VECTOR_SEARCH + SEARCH() RRF k=60) + Discovery Engine Ranking API.

Thin ``ArenaSettings`` adapter over ``rag_composer.engines.bigquery_hybrid``. Every failure — including
a Ranking API error — surfaces as ``stage_failed`` and propagates to ``engine_error`` (spec P2).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Sequence

from app.core.acl import CallerAccessContext
from app.core.config import ArenaSettings
from app.core.gcp_clients import get_access_token, get_bigquery_client, get_genai_client
from app.core.models import DocumentChunk, EngineResult, TokenUsage
from app.core.models_catalog import ModelSpec
from app.core.ranking import RankingClient, make_record
from app.core.telemetry import StageEmitter
from app.engines.base import BaseRAGEngine
from app.engines.level1_naive import (
    _arena_acl_refusal_result,
    _check_live_and_uploads,
    _resolve_arena_settings_and_model,
    _resolve_arena_synthesis,
    _sdk_project_id,
)
from app.engines.synthesis import SYNTHESIS_INSTRUCTION
from rag_composer.engines.bigquery_hybrid import (
    ACRONYM_EXPANSIONS,
    LEXICAL_K,
    RANKING_SERVICE,
    RRF_K,
    VECTOR_K,
    BigQueryHybridConfig,
    BigQueryHybridEngine as _SdkBigQueryHybridEngine,
    HybridCandidate,
    PreparedQuery,
    RerankedCandidate,
    _index_stats,
    _index_usage,
    apply_rank_scores,
    build_rank_records,
    prepare_query as _sdk_prepare_query,
    rank_title,
    row_to_candidate,
    run_hybrid_query_job,
)
from rag_composer.engines.synthesis import ModelSpecLike, Synthesizer

_EMBEDDING_PREVIEW_DIMS = 4
_MAX_CONTEXT_CHUNK_CHARS = 6000
_MAX_CANDIDATES_IN_PAYLOAD = 50


def prepare_query(
    query: str,
    *,
    acronym_expansions: Sequence[tuple[str, str]] = ACRONYM_EXPANSIONS,
) -> PreparedQuery:
    """Expand upper-case procurement acronyms (case-sensitive, whole token; ``CLIN-0004-AB`` counts as CLIN)."""
    return _sdk_prepare_query(query, acronym_expansions=acronym_expansions)


def expand_procurement_acronyms(query: str) -> str:
    """Prepared query text preserving legacy callers."""
    return prepare_query(query).prepared


def build_ranking_client(settings: ArenaSettings) -> RankingClient:
    """REST Ranking API client for the configured project/model (pooled HTTP/2 + ADC bearer token per call)."""
    budget = float(settings.ranking_timeout_seconds)
    return RankingClient(
        project_id=settings.gcp_project_id,
        model=settings.reranker_model,
        attempt_timeout_seconds=budget,
        budget_seconds=budget,
        token_provider=lambda: get_access_token(settings),
    )


def rank_chunks_live(query: str, chunks: list[DocumentChunk], top_n: int, settings: ArenaSettings) -> list[DocumentChunk]:
    """Rerank chunks with the Ranking API; errors propagate without fallback."""
    if not settings.is_live:
        raise RuntimeError("Ranking API rerank requires DEMO_MODE=live|record")
    if not chunks:
        raise ValueError("rank_chunks_live needs at least one chunk")
    records = [make_record(c.chunk_id, rank_title(c), c.content) for c in chunks[:50]]
    response = build_ranking_client(settings).rank(query, records, top_n=len(records))
    by_id = {c.chunk_id: c for c in chunks}
    return [replace(by_id[rid], score=round(score, 4)) for rid, score in response.scores[:top_n]]


def _validate_ranking_client(ranking_client: RankingClient | None) -> None:
    if ranking_client is not None and not isinstance(ranking_client, RankingClient):
        raise TypeError("ranking_client must be a RankingClient or None")


def _hybrid_config_kwargs(
    resolved: ArenaSettings,
    *,
    tier_profile: str,
    embedding_column: str,
    embedding_model: str,
    synthesis_instruction: str,
) -> dict[str, Any]:
    return {
        "project_id": _sdk_project_id(resolved),
        "dataset_id": resolved.bq_dataset,
        "table_id": resolved.bq_table,
        "location": resolved.gcp_location or None,
        "genai_location": resolved.vertex_genai_location,
        "default_model": resolved.gemini_fast_model,
        "embedding_model": embedding_model,
        "thinking_level": resolved.gemini_thinking_level,
        "query_timeout_seconds": resolved.query_timeout_seconds,
        "tier_profile": tier_profile,
        "embedding_column": embedding_column,
        "top_k": resolved.rerank_top_n,
        "max_citations": resolved.rerank_top_n,
        "candidate_k": resolved.hybrid_candidate_k,
        "vector_k": VECTOR_K,
        "lexical_k": LEXICAL_K,
        "rrf_k": RRF_K,
        "rerank_top_n": resolved.rerank_top_n,
        "rerank_model": resolved.reranker_model,
        "ranking_timeout_seconds": resolved.ranking_timeout_seconds,
        "use_reranker": True,
        "acronym_expansions": ACRONYM_EXPANSIONS,
        "fail_on_empty_unrestricted": True,
        "synthesis_instruction": synthesis_instruction,
    }


class Level2HybridEngine(_SdkBigQueryHybridEngine, BaseRAGEngine):
    """Level 2: hybrid VECTOR_SEARCH + SEARCH() RRF over contextual-lineage page chunks + Ranking API rerank."""

    engine_id: str = "level2_hybrid"
    engine_label: str = "Level 4: BigQuery Hybrid + Reranker"
    tier_profile: str = "hybrid"
    stages: tuple[str, ...] = ("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate")

    def __init__(
        self,
        settings: ArenaSettings | BigQueryHybridConfig | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        ranking_client: RankingClient | None = None,
        **sdk_kwargs: Any,
    ) -> None:
        if isinstance(settings, BigQueryHybridConfig) and isinstance(getattr(self, "settings", None), ArenaSettings):
            # Cooperative diamond-MRO pass-through when an SDK subclass forwards its typed config.
            super().__init__(settings, ranking_client=ranking_client, **sdk_kwargs)
            return
        if sdk_kwargs:
            raise TypeError(f"{type(self).__name__}.__init__() got unexpected keyword arguments: {sorted(sdk_kwargs)}")
        resolved, model = _resolve_arena_settings_and_model(settings, synthesis_model)  # type: ignore[arg-type]
        _validate_ranking_client(ranking_client)
        sdk_config = BigQueryHybridConfig(
            **_hybrid_config_kwargs(
                resolved,
                tier_profile=self.tier_profile,
                embedding_column="embedding",
                embedding_model=resolved.text_embedding_model,
                synthesis_instruction=SYNTHESIS_INSTRUCTION,
            )
        )
        self.settings: ArenaSettings = resolved
        self.synthesis_model: ModelSpec = model
        _SdkBigQueryHybridEngine.__init__(self, sdk_config, model_spec=model, ranking_client=ranking_client)

    def _get_bigquery_client(self) -> Any:
        return get_bigquery_client(self.settings)

    def _get_genai_client(self) -> Any:
        return get_genai_client(self.settings)

    def _get_ranking_client(self) -> RankingClient:
        return self._ranking_client or build_ranking_client(self.settings)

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

    async def _retrieve_hybrid(
        self,
        vector: list[float],
        original_query: str,
        solicitation_filter: str | None,
        bq_client: Any,
        emitter: StageEmitter,
        *,
        caller_access: CallerAccessContext | None = None,
    ) -> list[HybridCandidate]:
        try:
            return await super()._retrieve_hybrid(
                vector, original_query, solicitation_filter, bq_client, emitter, caller_access=caller_access
            )
        except RuntimeError as exc:
            if not (caller_access and caller_access.is_restricted) and "returned 0 rows" in str(exc):
                raise RuntimeError(
                    "hybrid retrieval returned 0 rows for tier 'hybrid' — run the Level 4 ingestion job"
                ) from exc
            raise

    async def _query_prep(self, query: str, emitter: StageEmitter) -> PreparedQuery:
        return await self._query_prep_hybrid(query, emitter)

    async def _retrieve(
        self,
        vector: list[float],
        original_query: str,
        solicitation_filter: str | None,
        bq_client: Any,
        emitter: StageEmitter,
        *,
        caller_access: CallerAccessContext | None = None,
    ) -> list[HybridCandidate]:
        return await self._retrieve_hybrid(
            vector, original_query, solicitation_filter, bq_client, emitter, caller_access=caller_access
        )

    async def _synthesize(
        self,
        query: str,
        chunks: list[DocumentChunk],
        emitter: StageEmitter,
        embedding_tokens: int,
        *,
        synthesizer: Synthesizer | None = None,
        spec: ModelSpecLike | None = None,
    ) -> tuple[str, TokenUsage]:
        synth, resolved_spec = self._resolve_synthesis(synthesizer=synthesizer, model_spec=spec)
        return await self._synthesize_hybrid(
            query, chunks, emitter, embedding_tokens, synthesizer=synth, spec=resolved_spec
        )

    async def run_query(
        self,
        query: str,
        *,
        question_id: str | None = None,
        solicitation_filter: str | None = None,
        emitter: StageEmitter,
        caller_access: CallerAccessContext | None = None,
    ) -> EngineResult:
        """Execute Level 2 live: prep -> embed -> hybrid RRF -> Ranking API -> synthesize, emitting each stage."""
        _check_live_and_uploads(self, self.settings, query, solicitation_filter)
        return await super().run_query(
            query,
            question_id=question_id,
            solicitation_filter=solicitation_filter,
            emitter=emitter,
            caller_access=caller_access,
        )


__all__ = [
    "ACRONYM_EXPANSIONS",
    "HybridCandidate",
    "Level2HybridEngine",
    "PreparedQuery",
    "RerankedCandidate",
    "apply_rank_scores",
    "build_rank_records",
    "build_ranking_client",
    "expand_procurement_acronyms",
    "prepare_query",
    "rank_chunks_live",
    "row_to_candidate",
    "run_hybrid_query_job",
]
