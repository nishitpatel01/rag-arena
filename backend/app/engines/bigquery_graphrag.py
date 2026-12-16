"""Level 9: BigQuery GraphRAG (Property Graph · ISO GQL) — thin adapter over ``rag_composer.engines.bigquery_graphrag``."""

from __future__ import annotations

from typing import Any

from app.core.acl import CallerAccessContext
from app.core.config import DEFAULT_BQ_GRAPH_NAME, ArenaSettings
from app.core.gcp_clients import get_bigquery_client, get_genai_client
from app.core.models import DocumentChunk, EngineResult, TokenUsage
from app.core.models_catalog import ModelSpec
from app.core.ranking import RankingClient
from app.core.telemetry import StageEmitter
from app.engines.level1_naive import _check_live_and_uploads, _resolve_arena_settings_and_model
from app.engines.level2_hybrid import HybridCandidate, _validate_ranking_client
from app.engines.level3_multimodal import L3PreparedQuery, Level3MultimodalEngine, _multimodal_config_kwargs
from rag_composer.engines.bigquery_graphrag import (
    GRAPH_SERVICE,
    LAYOUT_SOURCE,
    BigQueryGraphRagConfig,
    BigQueryGraphRagEngine as _SdkBigQueryGraphRagEngine,
    GraphHopEdge,
    extract_graph_seeds,
    merge_graph_candidates,
    row_to_graph_candidate,
    run_graph_expand_job,
)

_MAX_SEED_DOCS = 24
_MAX_SEED_SECTIONS = 24
_MAX_GRAPH_CHUNKS = 12


class BigQueryGraphRAGEngine(_SdkBigQueryGraphRagEngine, Level3MultimodalEngine):
    """Level 9: Standing $0/mo BigQuery Property Graph (ISO GQL) + Multimodal Hybrid RRF + Rerank."""

    engine_id: str = "bigquery_graphrag"
    engine_label: str = "Level 9: BigQuery GraphRAG (Property Graph · GQL)"
    tier_profile: str = "multimodal"
    stages: tuple[str, ...] = (
        "query_prep",
        "embed_query",
        "retrieve",
        "graph_expand",
        "rerank",
        "synthesize",
        "evaluate",
    )

    def __init__(
        self,
        settings: ArenaSettings | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        ranking_client: RankingClient | None = None,
    ) -> None:
        resolved, model = _resolve_arena_settings_and_model(settings, synthesis_model)
        _validate_ranking_client(ranking_client)
        graph_name = (resolved.bq_graph_name or DEFAULT_BQ_GRAPH_NAME).strip()
        sdk_config = BigQueryGraphRagConfig(
            **_multimodal_config_kwargs(resolved, tier_profile=self.tier_profile),
            graph_name=graph_name,
            max_graph_chunks=_MAX_GRAPH_CHUNKS,
            max_seed_docs=_MAX_SEED_DOCS,
            max_seed_sections=_MAX_SEED_SECTIONS,
        )
        self.settings: ArenaSettings = resolved
        self.synthesis_model: ModelSpec = model
        _SdkBigQueryGraphRagEngine.__init__(self, sdk_config, model_spec=model, ranking_client=ranking_client)

    def _get_bigquery_client(self) -> Any:
        return get_bigquery_client(self.settings)

    def _get_genai_client(self) -> Any:
        return get_genai_client(self.settings)

    async def _retrieve_seeds(
        self,
        prepared: L3PreparedQuery,
        vector: list[float],
        solicitation_filter: str | None,
        bq_client: Any,
        emitter: StageEmitter,
        *,
        caller_access: CallerAccessContext | None = None,
    ) -> list[HybridCandidate]:
        return await self._retrieve_multimodal(
            vector, prepared.base.original, solicitation_filter, bq_client, emitter, caller_access=caller_access
        )

    async def _graph_expand(
        self,
        candidates: list[HybridCandidate],
        query: str,
        solicitation_filter: str | None,
        bq_client: Any,
        emitter: StageEmitter,
        *,
        caller_access: CallerAccessContext | None = None,
        max_total: int | None = None,
    ) -> tuple[list[HybridCandidate], list[GraphHopEdge], int]:
        cleaned = solicitation_filter.strip() if isinstance(solicitation_filter, str) else ""
        if cleaned.startswith(("upl_", "upload_")):
            await emitter.skipped(
                "graph_expand",
                reason="Upload workspaces use dynamic multimodal hybrid retrieval (no pre-built corpus property graph)",
            )
            return candidates, [], 0
        return await super()._graph_expand(
            candidates,
            query,
            solicitation_filter,
            bq_client,
            emitter,
            caller_access=caller_access,
            max_total=max_total,
        )

    async def _synthesize_graph(
        self,
        query: str,
        top: list[DocumentChunk],
        embedding_tokens: int,
        edges: list[GraphHopEdge],
        added_count: int,
        emitter: StageEmitter,
    ) -> tuple[str, TokenUsage]:
        synth, spec = self._resolve_synthesis()
        return await self._synthesize_multimodal(
            query,
            top,
            emitter,
            embedding_tokens,
            synthesizer=synth,
            spec=spec,
            extra_payload={
                "context_order": "authority_amendment_first",
                "graph_edges_traversed": len(edges),
                "graph_chunks_added": added_count,
            },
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
        """Execute Level 9 live: query_prep -> embed -> BQ multimodal RRF -> GQL graph_expand -> rerank -> synthesize."""
        _check_live_and_uploads(self, self.settings, query, solicitation_filter, reject_legacy_upload=False)
        return await super().run_query(
            query,
            question_id=question_id,
            solicitation_filter=solicitation_filter,
            emitter=emitter,
            caller_access=caller_access,
        )


__all__ = [
    "BigQueryGraphRAGEngine",
    "GRAPH_SERVICE",
    "GraphHopEdge",
    "LAYOUT_SOURCE",
    "extract_graph_seeds",
    "merge_graph_candidates",
    "row_to_graph_candidate",
    "run_graph_expand_job",
]
