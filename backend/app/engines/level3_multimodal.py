"""Level 3: Layout-Aware Multimodal RAG — thin ``ArenaSettings`` adapter over ``rag_composer.engines.bigquery_multimodal``."""

from __future__ import annotations

from typing import Any, Sequence

from app.core.acl import CallerAccessContext
from app.core.config import ArenaSettings
from app.core.gcp_clients import get_bigquery_client, get_genai_client
from app.core.models import DocumentChunk, EngineResult, TokenUsage
from app.core.models_catalog import ModelSpec
from app.core.ranking import RankingClient
from app.core.telemetry import StageEmitter
from app.engines.level1_naive import _check_live_and_uploads, _resolve_arena_settings_and_model
from app.engines.level2_hybrid import (
    ACRONYM_EXPANSIONS,
    HybridCandidate,
    Level2HybridEngine,
    _hybrid_config_kwargs,
    _validate_ranking_client,
)
from app.engines.synthesis import SYNTHESIS_INSTRUCTION
from rag_composer.engines.bigquery_multimodal import (
    ELEMENT_INTENT_KEYWORDS,
    EMBEDDING_COLUMN,
    BigQueryMultimodalConfig,
    BigQueryMultimodalEngine as _SdkBigQueryMultimodalEngine,
    L3PreparedQuery,
    MultimodalSearch,
    authority_header,
    authority_order,
    build_authority_context,
    candidate_summary,
    dedupe_heading_stubs,
    detect_element_intent,
    format_chunk_with_authority_header,
    prepare_multimodal_query as _sdk_prepare_multimodal_query,
    row_to_l3_candidate,
)
from rag_composer.engines.synthesis import ModelSpecLike, Synthesizer

_MAX_CONTEXT_CHUNK_CHARS = 6000
_MAX_CANDIDATES_IN_PAYLOAD = 50
_EMBEDDING_PREVIEW_DIMS = 4
_ELEMENT_TAGS = {"table": "[TABLE]", "diagram": "[DIAGRAM transcription]"}

# Preserve RAG Arena's procurement-specific multimodal authority instruction verbatim.
L3_INSTRUCTION = (
    SYNTHESIS_INSTRUCTION
    + " Each chunk starts with an authority header. When an [AMENDMENT …] chunk SUPERSEDES a section, the amendment's"
    " terms govern over the base document for that section — state the superseded value and the governing value."
    " [TABLE] chunks are Markdown tables (read values by row and column header). [DIAGRAM transcription] chunks list"
    " the components and connections a vision model transcribed from the diagram image."
)


def prepare_l3_query(
    query: str,
    *,
    acronym_expansions: Sequence[tuple[str, str]] = ACRONYM_EXPANSIONS,
    intent_keywords: Sequence[tuple[str, Sequence[str]]] = ELEMENT_INTENT_KEYWORDS,
) -> L3PreparedQuery:
    """Prepare a query with procurement acronym expansion and deterministic element-intent detection."""
    return _sdk_prepare_multimodal_query(
        query,
        acronym_expansions=acronym_expansions,
        intent_keywords=intent_keywords,
    )


def _multimodal_config_kwargs(resolved: ArenaSettings, *, tier_profile: str) -> dict[str, Any]:
    return {
        **_hybrid_config_kwargs(
            resolved,
            tier_profile=tier_profile,
            embedding_column=EMBEDDING_COLUMN,
            embedding_model=resolved.multimodal_embedding_model,
            synthesis_instruction=L3_INSTRUCTION,
        ),
        "dedupe_headings": True,
        "element_intent_keywords": ELEMENT_INTENT_KEYWORDS,
    }


class Level3MultimodalEngine(_SdkBigQueryMultimodalEngine, Level2HybridEngine):
    """Level 3: hybrid RRF over layout-aware multimodal chunks + Ranking API + authority-headed synthesis."""

    engine_id: str = "level3_multimodal"
    engine_label: str = "Level 8: Layout-Aware Multimodal RAG"
    tier_profile: str = "multimodal"
    stages: tuple[str, ...] = ("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate")

    def __init__(
        self,
        settings: ArenaSettings | BigQueryMultimodalConfig | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        ranking_client: RankingClient | None = None,
        **sdk_kwargs: Any,
    ) -> None:
        if isinstance(settings, BigQueryMultimodalConfig) and isinstance(getattr(self, "settings", None), ArenaSettings):
            # Cooperative diamond-MRO pass-through when an SDK subclass forwards its typed config.
            super().__init__(settings, ranking_client=ranking_client, **sdk_kwargs)
            return
        if sdk_kwargs:
            raise TypeError(f"{type(self).__name__}.__init__() got unexpected keyword arguments: {sorted(sdk_kwargs)}")
        resolved, model = _resolve_arena_settings_and_model(settings, synthesis_model)  # type: ignore[arg-type]
        _validate_ranking_client(ranking_client)
        sdk_config = BigQueryMultimodalConfig(**_multimodal_config_kwargs(resolved, tier_profile=self.tier_profile))
        self.settings: ArenaSettings = resolved
        self.synthesis_model: ModelSpec = model
        _SdkBigQueryMultimodalEngine.__init__(self, sdk_config, model_spec=model, ranking_client=ranking_client)

    def _get_bigquery_client(self) -> Any:
        return get_bigquery_client(self.settings)

    def _get_genai_client(self) -> Any:
        return get_genai_client(self.settings)

    async def _retrieve_multimodal(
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
            return await super()._retrieve_multimodal(
                vector, original_query, solicitation_filter, bq_client, emitter, caller_access=caller_access
            )
        except RuntimeError as exc:
            if not (caller_access and caller_access.is_restricted) and "returned 0 rows" in str(exc):
                raise RuntimeError(
                    "multimodal retrieval returned 0 rows for tier 'multimodal' — run the Level 7 ingestion job"
                ) from exc
            raise

    async def _query_prep_l3(self, query: str, emitter: StageEmitter) -> L3PreparedQuery:
        return await self._query_prep_multimodal(query, emitter)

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
        return await self._retrieve_multimodal(
            vector, original_query, solicitation_filter, bq_client, emitter, caller_access=caller_access
        )

    async def _synthesize_l3(
        self,
        query: str,
        chunks: list[DocumentChunk],
        emitter: StageEmitter,
        embedding_tokens: int,
        *,
        synthesizer: Synthesizer | None = None,
        spec: ModelSpecLike | None = None,
        extra_payload: dict[str, Any] | None = None,
    ) -> tuple[str, TokenUsage]:
        synth, resolved_spec = self._resolve_synthesis(synthesizer=synthesizer, model_spec=spec)
        return await self._synthesize_multimodal(
            query,
            chunks,
            emitter,
            embedding_tokens,
            synthesizer=synth,
            spec=resolved_spec,
            extra_payload=extra_payload,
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
        """Execute Level 3 live: prep -> multimodal embed -> RRF(embedding_multimodal) -> rerank -> authority synthesis."""
        _check_live_and_uploads(self, self.settings, query, solicitation_filter)
        return await super().run_query(
            query,
            question_id=question_id,
            solicitation_filter=solicitation_filter,
            emitter=emitter,
            caller_access=caller_access,
        )


__all__ = [
    "ELEMENT_INTENT_KEYWORDS",
    "EMBEDDING_COLUMN",
    "L3_INSTRUCTION",
    "Level3MultimodalEngine",
    "MultimodalSearch",
    "authority_header",
    "authority_order",
    "build_authority_context",
    "candidate_summary",
    "dedupe_heading_stubs",
    "detect_element_intent",
    "format_chunk_with_authority_header",
    "prepare_l3_query",
    "row_to_l3_candidate",
]
