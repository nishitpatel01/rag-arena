"""Level 7: Vertex AI Vector Search 2.0 adapter over ``rag_composer.engines.vvs2``.

Delegates ScaNN ANN + CRC32 sparse token RRF search (preserving ``outputFields`` on both legs),
Ranking API reranking, candidate parsing, and restricted-ACL refusal handling to
``rag_composer.engines.vvs2.VectorSearchV2Engine``, while preserving ``ArenaSettings`` validation,
``DEMO_MODE=live|record`` and upload-scope rejection messages, procurement synthesis instruction,
pooled ``Vvs2Client`` / ``RankingClient`` factories, dynamic ``gcp_clients.get_genai_client`` lookup,
and ``ComposableRAGEngine`` helper signatures.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.core import gcp_clients
from app.core.acl import CallerAccessContext
from app.core.config import ArenaSettings, get_settings
from app.core.models import EngineResult
from app.core.models_catalog import ModelSpec, spec_for_settings_model
from app.core.ranking import RankingClient
from app.core.telemetry import StageEmitter
from app.core.vvs2_client import Vvs2Client, Vvs2Resources
from app.engines.base import BaseRAGEngine
from app.engines.level2_hybrid import ACRONYM_EXPANSIONS, build_ranking_client, prepare_query
from app.engines.synthesis import SYNTHESIS_INSTRUCTION, build_synthesizer
from rag_composer.core.config import RankingConfig, Vvs2Config
from rag_composer.engines.synthesis import ModelSpecLike, Synthesizer
from rag_composer.engines.vvs2 import (
    LAYOUT_SOURCE,
    RETRIEVE_SERVICE,
    HybridCandidate,
    RerankedCandidate,
    VectorSearchV2Engine as _SdkVectorSearchV2Engine,
    VectorSearchV2EngineConfig,
    _EMBEDDING_PREVIEW_DIMS,
    _MAX_CONTEXT_CHUNK_CHARS,
    _parse_bbox,
    parse_batch_search_candidates as _sdk_parse_batch_search_candidates,
    redacted_search_request,
)

_ENGINE_LABEL = "Level 7: Vertex AI Vector Search 2.0"


def _inner_hits(doc: dict[str, Any]) -> list[dict[str, Any]]:
    outer = doc.get("results")
    if not isinstance(outer, list):
        return []
    if outer and isinstance(outer[0], dict) and "results" in outer[0]:
        raw_inner = outer[0].get("results")
        return [item for item in raw_inner if isinstance(item, dict)] if isinstance(raw_inner, list) else []
    return [item for item in outer if isinstance(item, dict)]


def parse_batch_search_candidates(doc: dict[str, Any], *, tier_profile: str = LAYOUT_SOURCE) -> list[HybridCandidate]:
    """Parse ``BatchSearchDataObjectsResponse`` into ``HybridCandidate`` records (default ``doc_type='SOLICITATION'``)."""
    candidates = _sdk_parse_batch_search_candidates(doc, tier_profile=tier_profile)
    raw_hits = _inner_hits(doc)
    out: list[HybridCandidate] = []
    for raw, cand in zip(raw_hits, candidates):
        data = (raw.get("dataObject") or {}).get("data") or {}
        if not data.get("doc_type") and cand.chunk.doc_type == "DOCUMENT":
            cand = replace(cand, chunk=replace(cand.chunk, doc_type="SOLICITATION"))
        out.append(cand)
    return out


def _redacted_search_request(
    res: Vvs2Resources,
    query_vector: list[float],
    query_text: str,
    top_k: int,
    solicitation_filter: str | None,
    *,
    caller_groups: tuple[str, ...] | None = None,
    dense_only: bool = False,
) -> dict[str, Any]:
    return redacted_search_request(
        redacted_collection_name=res.redacted_collection_name,
        redacted_index_name=res.redacted_index_name,
        query_vector=query_vector,
        query_text=query_text,
        top_k=top_k,
        solicitation_filter=solicitation_filter,
        caller_groups=caller_groups,
        dense_only=dense_only,
    )


def _to_sdk_config(settings: ArenaSettings) -> VectorSearchV2EngineConfig:
    return VectorSearchV2EngineConfig(
        project_id=settings.gcp_project_id.strip() or "unconfigured-project",
        vvs2=Vvs2Config(
            collection_id=settings.vvs2_collection,
            index_id=settings.vvs2_index_id,
            location=settings.vvs2_location,
            top_k=settings.vvs2_top_k,
            timeout_seconds=settings.vvs2_timeout_seconds,
        ),
        ranking=RankingConfig(
            model=settings.reranker_model,
            candidate_k=settings.hybrid_candidate_k,
            top_n=settings.rerank_top_n,
            timeout_seconds=settings.ranking_timeout_seconds,
        ),
        rerank_enabled=True,
        dense_only=False,
        default_model=settings.gemini_fast_model,
        embedding_model=settings.text_embedding_model,
        genai_location=settings.vertex_genai_location,
        thinking_level=settings.gemini_thinking_level,
        query_timeout_seconds=settings.query_timeout_seconds,
        top_n=settings.rerank_top_n,
        reject_upload_scope=True,
        engine_label=_ENGINE_LABEL,
    )


class VertexVectorSearchV2Engine(_SdkVectorSearchV2Engine, BaseRAGEngine):
    """Level 7: Ephemeral High-QPS Vertex AI Vector Search 2.0 (ScaNN ANN + Sparse RRF + Ranking API)."""

    engine_id: str = "vertex_vector_v2"
    engine_label: str = _ENGINE_LABEL
    tier_profile: str = LAYOUT_SOURCE
    stages: tuple[str, ...] = ("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate")

    def __init__(
        self,
        settings: ArenaSettings | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        ranking_client: RankingClient | None = None,
        vvs2_client: Any | None = None,
    ) -> None:
        resolved = get_settings() if settings is None else settings
        if not isinstance(resolved, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance or None")
        if synthesis_model is not None and not isinstance(synthesis_model, ModelSpec):
            raise TypeError("synthesis_model must be a ModelSpec or None")
        if ranking_client is not None and not isinstance(ranking_client, RankingClient):
            raise TypeError("ranking_client must be a RankingClient or None")
        self.settings: ArenaSettings = resolved
        resolved_model = synthesis_model or spec_for_settings_model(resolved, resolved.gemini_fast_model)
        _SdkVectorSearchV2Engine.__init__(
            self,
            _to_sdk_config(resolved),
            synthesis_model=resolved_model,
            client=vvs2_client,
            ranking_client=ranking_client,
            token_provider=lambda: gcp_clients.get_access_token(resolved),
            query_prep=lambda q: prepare_query(q).prepared,
            instruction=SYNTHESIS_INSTRUCTION,
        )
        self.synthesis_model: ModelSpec = resolved_model
        self._vvs2_client = vvs2_client

    def _get_client(self) -> Any:
        if self._vvs2_client is not None:
            return self._vvs2_client
        return self._client if self._client is not None else Vvs2Client(self.settings)

    def _get_genai_client(self) -> Any:
        return self._genai_client if self._genai_client is not None else gcp_clients.get_genai_client(self.settings)

    def _get_ranking_client(self) -> Any:
        return self._ranking_client if self._ranking_client is not None else build_ranking_client(self.settings)

    def _resolve_synthesizer(self, spec: ModelSpecLike, override: Synthesizer | None) -> Synthesizer:
        if override is not None:
            return override
        if self._synthesizer is not None and self._synthesizer.spec.id == spec.id:
            return self._synthesizer
        arena_spec = spec if isinstance(spec, ModelSpec) else spec_for_settings_model(self.settings, spec.id)
        return build_synthesizer(arena_spec, self.settings)

    async def _query_prep(self, query: str, emitter: StageEmitter) -> tuple[str, str]:
        async with self.stage(
            emitter,
            "query_prep",
            label="Query preparation (acronym expansion)",
            service="Engine (local)",
            request={"query": query, "acronym_map": [{"term": t, "expansion": e} for t, e in ACRONYM_EXPANSIONS]},
        ) as ctx:
            prepared = prepare_query(query)
            ctx.payload = prepared.payload()
        return prepared.original, prepared.prepared

    async def _retrieve_candidates(
        self,
        vector: list[float],
        original_query: str,
        solicitation_filter: str | None,
        emitter: StageEmitter,
        *,
        candidate_k: int | None = None,
        caller_access: CallerAccessContext | None = None,
        dense_only: bool = False,
        filters: dict[str, Any] | None = None,
    ) -> list[HybridCandidate]:
        return await super()._retrieve_candidates(
            vector,
            original_query,
            solicitation_filter,
            emitter,
            candidate_k=int(candidate_k or self.settings.vvs2_top_k),
            caller_access=caller_access,
            dense_only=dense_only,
            filters=filters,
        )

    async def _rerank(
        self,
        query: str,
        candidates: list[HybridCandidate],
        emitter: StageEmitter,
        *,
        top_n: int | None = None,
    ) -> list[RerankedCandidate]:
        return await super()._rerank(query, candidates, emitter, top_n=int(top_n or self.settings.rerank_top_n))

    async def run_query(
        self,
        query: str,
        *,
        question_id: str | None,
        solicitation_filter: str | None,
        emitter: StageEmitter,
        caller_access: CallerAccessContext | None = None,
        **kwargs: Any,
    ) -> EngineResult:
        """Execute Level 7 live: query_prep -> embed_query -> VVS2 batchSearch RRF -> Ranking API -> synthesize."""
        self.validate_query_inputs(query, solicitation_filter)
        if not self.settings.is_live:
            raise RuntimeError(
                "VertexVectorSearchV2Engine only runs in DEMO_MODE=live|record; replay is served by ReplayRAGEngine"
            )
        stripped_filter = (solicitation_filter or "").strip()
        if stripped_filter and (stripped_filter.startswith("upl_") or stripped_filter.startswith("upload_")):
            raise ValueError(
                "Upload workspaces (upl_*) are not indexed in ephemeral Vector Search 2.0 benchmark collections; "
                "select the procurement benchmark corpus or run Levels 1–4 & 7–8 on uploads"
            )
        if not self.settings.vvs2_collection.strip():
            raise RuntimeError(
                "VVS2_COLLECTION is not configured — run scripts/ephemeral_vvs2.sh --up or use DEMO_MODE=replay"
            )
        return await super().run_query(
            query,
            question_id=question_id,
            solicitation_filter=solicitation_filter,
            emitter=emitter,
            caller_access=caller_access,
            **kwargs,
        )


__all__ = [
    "LAYOUT_SOURCE",
    "RETRIEVE_SERVICE",
    "VertexVectorSearchV2Engine",
    "parse_batch_search_candidates",
]
