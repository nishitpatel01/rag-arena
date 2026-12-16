"""Level 1: Managed Vertex AI Search adapter over ``rag_composer.engines.vertex_search``.

Delegates REST v1 ``servingConfigs/default_search:search`` execution, extractive-segment parsing,
managed summary synthesis, workspace-isolation verification, and restricted-ACL handling to
``rag_composer.engines.vertex_search.VertexAISearchEngine``, while preserving ``ArenaSettings``
validation, ``DEMO_MODE=live|record`` gating, procurement acronym expansion telemetry, pooled
``DiscoveryEngineClient`` construction, ``app.engines.synthesis.build_synthesizer`` routing, and
``ComposableRAGEngine`` helper signatures.
"""

from __future__ import annotations

from typing import Any

from app.core.acl import VALID_ACL_GROUPS, CallerAccessContext
from app.core.config import ArenaSettings, get_settings
from app.core.gcp_clients import get_access_token
from app.core.models import DocumentChunk, EngineResult, TokenUsage
from app.core.models_catalog import PROVIDER_VERTEX_AI_SEARCH, ModelSpec, spec_for_settings_model
from app.core.telemetry import StageEmitter
from app.core.vertex_search import DiscoveryEngineClient, VaisResources
from app.engines.base import BaseRAGEngine
from app.engines.common_stages import synthesize_stage
from app.engines.level2_hybrid import ACRONYM_EXPANSIONS, PreparedQuery, prepare_query
from app.engines.synthesis import build_synthesizer
from app.engines.vais_search import (
    BBOX_SOURCE,
    LAYOUT_SOURCE,
    SearchHit,
    SearchOutcome,
    segment_chunks,
)
from app.ingestion.uploads import check_workspace_id
from rag_composer.core.config import VertexSearchConfig
from rag_composer.engines.synthesis import ModelSpecLike, Synthesizer
from rag_composer.engines.vertex_search import (
    MODEL_INSTRUCTION,
    SEARCH_SERVICE,
    SUMMARY_MODEL_ID,
    VertexAISearchConfig,
    VertexAISearchEngine as _SdkVertexAISearchEngine,
    segments_context,
    workspace_filter_expr as _sdk_workspace_filter_expr,
)

_ENGINE_LABEL = "Level 1: Managed Vertex AI Search"


def is_upload_scope(solicitation_filter: str | None) -> bool:
    """``False`` for None/empty, ``True`` for a valid ``upl_<12hex>``, ``ValueError`` for anything else."""
    if not solicitation_filter:
        return False
    if solicitation_filter.startswith("upl_"):
        check_workspace_id(solicitation_filter)
        return True
    raise ValueError("managed_vertex does not support corpus solicitation_filter (no filterable metadata in corpus store)")


def workspace_filter_expr(workspace_id: str) -> str:
    """Build a validated ``workspace_id: ANY("upl_<12hex>")`` Discovery Engine filter clause."""
    return _sdk_workspace_filter_expr(check_workspace_id(workspace_id))


def _check_resources(settings: ArenaSettings, *, upload_scope: bool = False) -> VaisResources:
    if upload_scope:
        if not settings.vais_uploads_engine_id or not settings.vais_uploads_data_store_id:
            raise RuntimeError(
                "managed_vertex upload search needs VAIS_UPLOADS_DATA_STORE_ID and VAIS_UPLOADS_ENGINE_ID "
                "(run scripts/provision_vertex_search.py and add the printed short ids to the git-ignored .env)"
            )
        return VaisResources(
            settings.gcp_project_id,
            settings.vais_location,
            settings.vais_uploads_data_store_id,
            settings.vais_uploads_engine_id,
        )
    if not settings.vais_engine_id or not settings.vais_data_store_id:
        raise RuntimeError(
            "managed_vertex needs VAIS_DATA_STORE_ID and VAIS_ENGINE_ID (run scripts/provision_vertex_search.py and add "
            "the printed short ids to the git-ignored .env)"
        )
    return VaisResources(
        settings.gcp_project_id,
        settings.vais_location,
        settings.vais_data_store_id,
        settings.vais_engine_id,
    )


def build_search_client(settings: ArenaSettings) -> DiscoveryEngineClient:
    """Bounded-retry REST client inside the query budget (attempt <= VAIS_TIMEOUT_SECONDS)."""
    return DiscoveryEngineClient(
        project_id=settings.gcp_project_id,
        location=settings.vais_location,
        token_provider=lambda: get_access_token(settings),
        attempt_timeout_seconds=float(settings.vais_timeout_seconds),
        budget_seconds=float(min(settings.vais_timeout_seconds * 2, settings.query_timeout_seconds)),
    )


def _to_sdk_config(settings: ArenaSettings, synthesis_model: ModelSpec) -> VertexAISearchConfig:
    shared = dict(
        location=settings.vais_location,
        page_size=settings.vais_page_size,
        max_segments=settings.vais_max_segments,
        summary_result_count=settings.vais_summary_result_count,
        summary_model_version=settings.vais_summary_model_version,
        timeout_seconds=settings.vais_timeout_seconds,
    )
    return VertexAISearchConfig(
        project_id=settings.gcp_project_id.strip() or "unconfigured-project",
        search=VertexSearchConfig(data_store_id=settings.vais_data_store_id, engine_id=settings.vais_engine_id, **shared),
        uploads=VertexSearchConfig(
            data_store_id=settings.vais_uploads_data_store_id,
            engine_id=settings.vais_uploads_engine_id,
            **shared,
        ),
        corpus_bucket=settings.gcs_corpus_bucket,
        upload_bucket=settings.upload_bucket,
        default_model=settings.gemini_fast_model,
        genai_location=settings.vertex_genai_location,
        thinking_level=settings.gemini_thinking_level,
        query_timeout_seconds=settings.query_timeout_seconds,
        use_summary=synthesis_model.provider == PROVIDER_VERTEX_AI_SEARCH,
        allowed_acl_groups=VALID_ACL_GROUPS,
        require_upload_scope=True,
        engine_label=_ENGINE_LABEL,
    )


class ManagedVertexSearchEngine(_SdkVertexAISearchEngine, BaseRAGEngine):
    """Build vs. Buy baseline: Vertex AI Search retrieval + (managed summary | catalog model synthesis)."""

    engine_id: str = "managed_vertex"
    engine_label: str = _ENGINE_LABEL
    tier_profile: str = LAYOUT_SOURCE
    stages: tuple[str, ...] = ("query_prep", "retrieve", "synthesize", "evaluate")

    def __init__(
        self,
        settings: ArenaSettings | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        client: DiscoveryEngineClient | None = None,
    ) -> None:
        resolved = get_settings() if settings is None else settings
        if not isinstance(resolved, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance or None")
        if synthesis_model is not None and not isinstance(synthesis_model, ModelSpec):
            raise TypeError("synthesis_model must be a ModelSpec or None")
        self.settings: ArenaSettings = resolved
        resolved_model = synthesis_model or spec_for_settings_model(resolved, resolved.gemini_fast_model)
        _SdkVertexAISearchEngine.__init__(
            self,
            _to_sdk_config(resolved, resolved_model),
            synthesis_model=resolved_model,
            client=client,
            token_provider=lambda: get_access_token(resolved),
            query_prep=lambda q: prepare_query(q).prepared,
            instruction=MODEL_INSTRUCTION,
        )
        self.synthesis_model: ModelSpec = resolved_model

    def _get_client(self, search_cfg: VertexSearchConfig) -> Any:
        return self._client if self._client is not None else build_search_client(self.settings)

    def _resolve_target(self, *, upload_scope: bool) -> tuple[VertexSearchConfig, str, str]:
        res = _check_resources(self.settings, upload_scope=upload_scope)
        cfg = self.config.uploads if (upload_scope and self.config.uploads is not None) else self.config.search
        return cfg, res.serving_config_path, res.serving_config_label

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
            ctx.payload = {**prepared.payload(), "sent_to": "Vertex AI Search search.query"}
        return prepared.original, prepared.prepared

    def _search_body(
        self,
        prepared: str,
        search_cfg: VertexSearchConfig | None = None,
        *,
        solicitation_filter: str | None = None,
        caller_access: CallerAccessContext | None = None,
        summary_mode: bool | None = None,
        filter_expr: str | None = None,
    ) -> dict[str, Any]:
        if filter_expr is None and (solicitation_filter or caller_access):
            filter_expr = self._build_filter(
                solicitation_filter=solicitation_filter,
                caller_access=caller_access,
                extra_filter=None,
            )
        return super()._search_body(
            prepared,
            search_cfg or self.config.search,
            summary_mode=self.summary_mode if summary_mode is None else summary_mode,
            filter_expr=filter_expr,
        )

    def _context_hits(self, outcome: SearchOutcome, search_cfg: VertexSearchConfig | None = None) -> tuple[SearchHit, ...]:
        return super()._context_hits(outcome, search_cfg or self.config.search)

    def _cost(self, usage: TokenUsage) -> float:
        return self._total_cost(usage, self.synthesis_model, summary_mode=self.summary_mode)

    async def _retrieve(
        self,
        prepared: PreparedQuery | str,
        emitter: StageEmitter,
        *,
        upload_scope: bool | None = None,
        solicitation_filter: str | None = None,
        caller_access: CallerAccessContext | None = None,
        extra_filter: str | None = None,
        summary_mode: bool | None = None,
    ) -> Any:
        text = prepared.prepared if isinstance(prepared, PreparedQuery) else prepared
        resolved_upload = is_upload_scope(solicitation_filter) if upload_scope is None else upload_scope
        result = await super()._retrieve(
            text,
            emitter,
            upload_scope=resolved_upload,
            solicitation_filter=solicitation_filter,
            caller_access=caller_access,
            extra_filter=extra_filter,
            summary_mode=self.summary_mode if summary_mode is None else summary_mode,
        )
        return result[0] if upload_scope is None else result

    async def _synthesize_summary(
        self,
        outcome: SearchOutcome,
        emitter_or_cfg: Any,
        request_body: dict[str, Any] | None = None,
        spec: ModelSpecLike | None = None,
        emitter: StageEmitter | None = None,
    ) -> tuple[str, TokenUsage, list[DocumentChunk], str]:
        if emitter is None:
            return await super()._synthesize_summary(
                outcome, self.config.search, self._search_body("q"), self.synthesis_model, emitter_or_cfg
            )
        return await super()._synthesize_summary(outcome, emitter_or_cfg, request_body or {}, spec or self.synthesis_model, emitter)

    async def _synthesize_model(
        self, query: str, outcome: SearchOutcome, emitter: StageEmitter
    ) -> tuple[str, TokenUsage, list[DocumentChunk], str]:
        chunks = segment_chunks(self._context_hits(outcome))
        answer, usage = await synthesize_stage(
            self,
            self.synthesis_model,
            query,
            segments_context(chunks),
            len(chunks),
            emitter,
            0,
            instruction=MODEL_INSTRUCTION,
            extra_payload={
                "context_source": "Vertex AI Search extractive segments",
                "context_segments": len(chunks),
                "context_results": len(self._context_hits(outcome)),
            },
        )
        return answer, usage, chunks, "context_segments"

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
        """prep -> search (segments [+ summary]) -> summary | model synthesis; live/record only."""
        self.validate_query_inputs(query, solicitation_filter)
        if not self.settings.is_live:
            raise RuntimeError("ManagedVertexSearchEngine only runs in DEMO_MODE=live|record; replay is served by ReplayRAGEngine")
        is_upload_scope(solicitation_filter)
        return await super().run_query(
            query,
            question_id=question_id,
            solicitation_filter=solicitation_filter,
            emitter=emitter,
            caller_access=caller_access,
            **kwargs,
        )


__all__ = [
    "BBOX_SOURCE",
    "MODEL_INSTRUCTION",
    "ManagedVertexSearchEngine",
    "SUMMARY_MODEL_ID",
    "build_search_client",
    "is_upload_scope",
    "segments_context",
    "workspace_filter_expr",
]
