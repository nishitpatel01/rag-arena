"""Composable RAG pipeline executor — thin ``ArenaSettings`` adapter over ``rag_composer.engines.composable``.

Executes any validated ``PipelineSpec`` (``IndexProfile`` + ``QuerySlots``) across RAG Arena's 9 index profiles
(BigQuery naive/hybrid/multimodal/GraphRAG, Cloud SQL pgvector, AlloyDB ScaNN, Vector Search 2.0, Vertex AI
Search, and Vertex AI RAG Engine) plus single-pass and Google ADK reasoning modes. Delegates orchestration
primitives, ``RetrieverRegistry``, ``RankingClientReranker``, and bounded-concurrency ``ModelArmorGuardrail``
screening to ``rag_composer.engines.composable`` while preserving Arena's lazy-import guarantees, pooled HTTP/2
clients, exact procurement telemetry/refusal wording, managed inline-synthesis fast paths, and ``DEMO_MODE=replay``
routing (presets -> ``ReplayRAGEngine``, custom recipes -> fail-loud ``ReplayUnavailableError``).
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import time
from typing import TYPE_CHECKING, Any, Sequence

from app.core import gcp_clients
from app.core.acl import (
    ARCHITECTURE_ACL_CAPABILITIES,
    CallerAccessContext,
    acl_refusal_answer,
    acl_stage_metadata,
)
from app.core.config import ArenaSettings, get_settings
from app.core.model_armor import (
    ModelArmorClient,
    build_model_armor_client,
    ensure_model_armor_configured,
    model_armor_cost_usd,
)
from app.core.models import AgentStep, Citation, DocumentChunk, EngineFlags, EngineResult, TokenUsage
from app.core.models_catalog import (
    PROVIDER_VERTEX_AI_SEARCH,
    PROVIDER_VERTEX_RAG_ENGINE,
    ModelSpec,
    RunModels,
    spec_for_settings_model,
)
from app.core.pipeline_spec import (
    _CANONICAL_AGENT_TOOL_SET,
    _REQUIRED_AGENT_TOOLS,
    _TOOL_PROFILE_REQUIREMENTS,
    BQ_INDEX_PROFILES,
    SCANN_INDEX_PROFILES,
    PipelineSpec,
    active_query_stages,
    validate_pipeline_models,
)
from app.core.pricing import cost_from_usage, rank_billed_counts, rank_cost_usd, vais_query_cost_usd
from app.core.telemetry import BaseStageEmitter, NullStageEmitter, StageEmitter
from app.engines.base import BaseRAGEngine
from app.engines.replay_engine import ReplayRAGEngine, ReplayUnavailableError
from rag_composer.engines.composable import (
    AGENTIC_REASONING_MODES,
    DEFAULT_GUARDRAIL_CONCURRENCY,
    ComposableEngineConfig,
    ComposableRAGEngine as _SdkComposableRAGEngine,
    GuardrailVerdict,
    ModelArmorGuardrail,
    QueryTransformResult,
    RankingClientReranker,
    RerankResult,
    RetrievalResult,
    RetrieverRegistry,
)

if TYPE_CHECKING:
    from app.core.rag_engine_client import VertexRagClient
    from app.core.ranking import RankingClient
    from app.core.vertex_search import DiscoveryEngineClient
    from app.engines.agent_runtime import AgentOutcome
    from app.engines.level2_hybrid import HybridCandidate
    from app.engines.level3_multimodal import L3PreparedQuery, MultimodalSearch
    from app.engines.level4_agentic import ResolvedCitations
    from rag_composer.core.pipeline_spec import PipelineSpec as _SdkPipelineSpec

_MAX_CONTEXT_CHUNK_CHARS = 2400
_MAX_CANDIDATES_IN_PAYLOAD = 20
_EMBEDDING_PREVIEW_DIMS = 4
_MODEL_ARMOR_MAX_CONCURRENCY = DEFAULT_GUARDRAIL_CONCURRENCY
_BQ_ACL_LEVELS: dict[str, str] = {
    "naive": "level1_naive",
    "hybrid": "level2_hybrid",
    "multimodal": "level3_multimodal",
    "bigquery_graphrag": "bigquery_graphrag",
}
_QUERY_PREP_LABELS: dict[str, str] = {
    "none": "Query preparation",
    "acronym": "Query preparation (acronym expansion)",
    "acronym_plus_intent": "Query preparation (acronyms + element intent)",
}
_INLINE_MANAGED_PROVIDERS: frozenset[str] = frozenset({PROVIDER_VERTEX_AI_SEARCH, PROVIDER_VERTEX_RAG_ENGINE})


@dataclass
class _QueryCtx:
    """Async-local per-call context bridging ``RetrieverFn`` / ``RerankerBackend`` with Arena extras."""

    original: str
    genai_client: Any = None
    bq_client: Any = None
    in_adk_tool: bool = False
    candidate_ranks: dict[str, tuple[int | None, float | None]] = field(default_factory=dict)


_QUERY_CTX: ContextVar[_QueryCtx | None] = ContextVar("_composable_query_ctx", default=None)


def build_agent(*args: Any, **kwargs: Any) -> Any:
    """Lazy delegate to ``app.engines.agent_runtime.build_agent`` (preserves module-level patch target)."""
    from app.engines.agent_runtime import build_agent as _build_agent

    return _build_agent(*args, **kwargs)


class _AdkChunkBlockedError(RuntimeError):
    """Internal control signal raised when Model Armor blocks a tool-retrieved chunk inside an ADK run."""

    def __init__(self, chunk: DocumentChunk, matched_filters: tuple[str, ...], tokens: int, latency_ms: int) -> None:
        super().__init__(f"Model Armor blocked tool chunk {chunk.chunk_id}")
        self.chunk = chunk
        self.matched_filters = matched_filters
        self.tokens = tokens
        self.latency_ms = latency_ms


def run_lexical_query_job(
    bq_client: Any,
    sql: str,
    lexical_terms: tuple[str, ...],
    solicitation_filter: str | None,
    timeout_seconds: int,
    *,
    caller_groups: tuple[str, ...] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Execute a parameterized BigQuery SEARCH() + exact-term query in a worker thread."""
    from google.cloud import bigquery

    from app.engines.level2_hybrid import _index_usage

    params: list[Any] = [
        bigquery.ScalarQueryParameter("lexical_query", "STRING", " ".join(lexical_terms)),
        bigquery.ArrayQueryParameter("lexical_terms", "STRING", list(lexical_terms)),
    ]
    if solicitation_filter:
        params.append(bigquery.ScalarQueryParameter("solicitation_id", "STRING", solicitation_filter.strip()))
    if caller_groups:
        params.append(bigquery.ArrayQueryParameter("caller_groups", "STRING", list(caller_groups)))
    job = bq_client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params))
    rows = list(job.result(timeout=timeout_seconds))
    stats = {
        "job_id": str(getattr(job, "job_id", "") or ""),
        "bytes_processed": int(getattr(job, "total_bytes_processed", 0) or 0),
        "slot_millis": int(getattr(job, "slot_millis", 0) or 0),
        "cache_hit": bool(getattr(job, "cache_hit", False)),
        "index_usage": _index_usage(job),
    }
    return rows, stats


def _row_to_bq_candidate(row: Any, rank: int, tier_profile: str, mode: str) -> HybridCandidate:
    from app.engines.level1_naive import _row_bbox
    from app.engines.level2_hybrid import HybridCandidate, row_to_candidate

    if mode == "hybrid_rrf":
        base = row_to_candidate(row, rank, tier_profile=tier_profile)
        return replace(
            base,
            chunk=replace(
                base.chunk,
                layout_source=str(getattr(row, "layout_source", "") or ""),
                bbox_source=str(getattr(row, "bbox_source", "") or ""),
            ),
        )
    page_num = int(row.page_number)
    effective = getattr(row, "effective_date", None)
    raw_score = float(getattr(row, "similarity_score", 0.0) if mode == "vector_cosine" else getattr(row, "lexical_score", 0) or 0)
    chunk = DocumentChunk(
        chunk_id=str(row.chunk_id),
        tier_profile=tier_profile,
        solicitation_id=str(row.solicitation_id),
        doc_name=str(row.doc_name),
        doc_type=str(row.doc_type),
        element_type=str(row.element_type),
        section_id=str(row.section_id) if getattr(row, "section_id", None) else None,
        amendment_number=int(getattr(row, "amendment_number", 0) or 0),
        effective_date=str(effective) if effective else None,
        amends_section=str(row.amends_section) if getattr(row, "amends_section", None) else None,
        page_number=page_num,
        bbox=_row_bbox(row, page_num),
        content=str(row.content),
        score=round(raw_score, 4),
        layout_source=str(getattr(row, "layout_source", "") or ""),
        bbox_source=str(getattr(row, "bbox_source", "") or ""),
    )
    return HybridCandidate(
        chunk=chunk,
        rrf_rank=rank,
        rrf_score=round(raw_score, 6),
        vector_rank=rank if mode == "vector_cosine" else None,
        lexical_rank=rank if mode == "lexical_bm25" else None,
        vector_distance=round(1.0 - raw_score, 6) if mode == "vector_cosine" else None,
        lexical_score=int(raw_score) if mode == "lexical_bm25" else None,
    )


class _ArenaModelArmorGuardrail(ModelArmorGuardrail):
    """``ModelArmorGuardrail`` using Arena's pooled ``ModelArmorClient``, config error, and full verdicts."""

    def __init__(self, settings: ArenaSettings, client: ModelArmorClient | None = None) -> None:
        super().__init__(
            client=client,
            project_id=settings.gcp_project_id,
            template_id=settings.model_armor_template_id,
            location=settings.model_armor_location,
        )
        self._settings = settings

    def ensure_configured(self) -> None:
        if self._client is None:
            ensure_model_armor_configured(self._settings)

    def _resolve_client(self) -> Any:
        if self._client is None:
            self._client = build_model_armor_client(self._settings)
        return self._client

    @staticmethod
    def _from_outcome(outcome: Any) -> GuardrailVerdict:
        if isinstance(outcome, GuardrailVerdict):
            return outcome
        summary = outcome.summary_dict() if callable(getattr(outcome, "summary_dict", None)) else {}
        return GuardrailVerdict(
            matched=bool(outcome.matched),
            match_state=str(outcome.match_state),
            matched_filters=tuple(outcome.matched_filters),
            tokens_screened=int(outcome.tokens_screened),
            duration_ms=int(outcome.duration_ms),
            details=summary,
        )

    @staticmethod
    def _is_async_client(client: Any) -> bool:
        return getattr(client, "_async_send", None) is not None or getattr(client, "_async_client", None) is not None

    async def screen_prompt(self, text: str) -> GuardrailVerdict:
        client = self._resolve_client()
        outcome = (
            await client.sanitize_user_prompt_async(text)
            if self._is_async_client(client)
            else await asyncio.to_thread(client.sanitize_user_prompt, text)
        )
        return self._from_outcome(outcome)

    async def screen_response(self, text: str, *, user_prompt: str | None = None) -> GuardrailVerdict:
        client = self._resolve_client()
        outcome = (
            await client.sanitize_model_response_async(text, user_prompt=user_prompt)
            if self._is_async_client(client)
            else await asyncio.to_thread(client.sanitize_model_response, text, user_prompt=user_prompt)
        )
        return self._from_outcome(outcome)


class _ArenaReranker(RankingClientReranker):
    """``RankingClientReranker`` using Arena's pooled ``RankingClient`` and full-candidate rank telemetry."""

    def __init__(self, settings: ArenaSettings, client: RankingClient | None = None) -> None:
        super().__init__(
            client=client,
            project_id=settings.gcp_project_id,
            model=getattr(client, "model", None) or settings.reranker_model,
        )
        self._settings = settings

    def _resolve_client(self) -> Any:
        if self._client is None:
            from app.engines.level2_hybrid import build_ranking_client

            self._client = build_ranking_client(self._settings)
            self.model = str(getattr(self._client, "model", self.model))
        return self._client

    async def rerank(self, query: str, chunks: Sequence[DocumentChunk], *, top_n: int) -> RerankResult:
        if not chunks:
            return RerankResult(chunks=[], model=self.model, service=self.service)
        eff_n = min(max(1, int(top_n)), len(chunks))
        # Request scores for all input records (billed per record, not top_n) so UI telemetry keeps full rank deltas.
        res = await super().rerank(query, chunks, top_n=len(chunks))
        qctx = _QUERY_CTX.get()
        rank_meta = qctx.candidate_ranks if qctx is not None else {}
        by_id = {c.chunk_id: (idx, c) for idx, c in enumerate(chunks, start=1)}
        enriched = [
            {
                **row,
                "doc_name": (chunk := by_id[row["chunk_id"]][1]).doc_name,
                "page_number": chunk.page_number,
                "rrf_rank": rank_meta.get(row["chunk_id"], (by_id[row["chunk_id"]][0], None))[0],
                "rrf_score": rank_meta.get(row["chunk_id"], (None, round(float(chunk.score or 0.0), 6)))[1],
            }
            for row in res.payload.get("results", ())
        ]
        return replace(res, chunks=res.chunks[:eff_n], payload={**res.payload, "results": enriched})


class _UnrecordedCustomReplayEngine(BaseRAGEngine):
    """Fails loud in ``DEMO_MODE=replay`` for non-preset custom recipes."""

    def __init__(self, spec: PipelineSpec, settings: ArenaSettings) -> None:
        self.spec = spec
        self.engine_id = spec.pipeline_id
        self.engine_label = spec.summary_label(settings)
        self.tier_profile = spec.index_profile
        self.stages = active_query_stages(spec)
        super().__init__(settings=settings)

    async def run_query(
        self,
        query: str,
        *,
        question_id: str | None,
        solicitation_filter: str | None,
        emitter: StageEmitter,
        caller_access: CallerAccessContext | None = None,
    ) -> EngineResult:
        self.validate_query_inputs(query, solicitation_filter)
        raise ReplayUnavailableError(
            f"Custom pipeline recipe '{self.engine_label}' has no pre-recorded replay fixture; "
            "switch to Live mode (DEMO_MODE=live) to execute custom component combinations"
        )


def _embed_model_for(spec: PipelineSpec, settings: ArenaSettings) -> str:
    if spec.index_profile in ("multimodal", "bigquery_graphrag"):
        return settings.multimodal_embedding_model
    if spec.index_profile == "rag_engine":
        return settings.rag_engine_embedding_model
    return settings.text_embedding_model


def _bq_layout_source(chunks: Sequence[DocumentChunk]) -> str:
    return "+".join(sorted({c.layout_source for c in chunks if c.layout_source})) or "pymupdf"


class ComposableRAGEngine(_SdkComposableRAGEngine, BaseRAGEngine):
    """Modular executor for any validated ``PipelineSpec`` in ``live`` / ``record`` mode."""

    def __init__(
        self,
        spec: PipelineSpec,
        settings: ArenaSettings | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        ranking_client: RankingClient | None = None,
        vais_client: DiscoveryEngineClient | None = None,
        rag_client: VertexRagClient | None = None,
        cloudsql_conn_factory: Any | None = None,
        alloydb_conn_factory: Any | None = None,
        vvs2_client: Any | None = None,
        model_armor_client: ModelArmorClient | None = None,
    ) -> None:
        if not isinstance(spec, PipelineSpec):
            raise TypeError("spec must be a PipelineSpec instance")
        resolved_cfg = get_settings() if settings is None else settings
        if not isinstance(resolved_cfg, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance or None")
        resolved_model = synthesis_model or spec_for_settings_model(resolved_cfg, resolved_cfg.gemini_fast_model)
        if spec.slots.reasoning_mode == "adk_agent":
            from app.engines.agent_runtime import ensure_agent_model

            ensure_agent_model(resolved_model)

        preset_id = spec.preset_level_id(resolved_cfg)
        sdk_config = ComposableEngineConfig(
            max_guardrail_concurrency=_MODEL_ARMOR_MAX_CONCURRENCY,
            default_top_k=spec.slots.top_k,
            embedding_model=_embed_model_for(spec, resolved_cfg),
            acl_capabilities=ARCHITECTURE_ACL_CAPABILITIES,
            allowed_agent_tools=_CANONICAL_AGENT_TOOL_SET,
            required_agent_tools=_REQUIRED_AGENT_TOOLS,
            tool_profile_requirements=_TOOL_PROFILE_REQUIREMENTS,
            engine_id=preset_id or spec.pipeline_id,
            engine_label=spec.summary_label(resolved_cfg),
        )
        # Bind self.settings before calling the SDK initializer so cooperative diamond MRO passes through BaseRAGEngine.
        self.settings: ArenaSettings = resolved_cfg
        self._ranking_client = ranking_client
        self._vais_client = vais_client
        self._rag_client = rag_client
        self._cloudsql_conn_factory = cloudsql_conn_factory
        self._alloydb_conn_factory = alloydb_conn_factory
        self._vvs2_client = vvs2_client
        self._model_armor_client = model_armor_client
        self._adk_screen_chunks = False
        self._adk_screened_tokens = 0
        _SdkComposableRAGEngine.__init__(
            self,
            spec,
            retrievers=self._build_retrievers(),
            synthesis_model=resolved_model,
            config=sdk_config,
            reranker=_ArenaReranker(resolved_cfg, ranking_client),
            guardrail=_ArenaModelArmorGuardrail(resolved_cfg, model_armor_client),
            query_transform=self._sdk_query_transform,
        )
        self.spec: PipelineSpec = spec
        self.synthesis_model: ModelSpec = resolved_model

    def _build_retrievers(self) -> RetrieverRegistry:
        registry = RetrieverRegistry()
        for profile in BQ_INDEX_PROFILES:
            registry.register(profile, self._retriever_bq, emits_stages=True)
        for profile in SCANN_INDEX_PROFILES:
            registry.register(profile, self._retriever_scann, emits_stages=True)
        registry.register("vertex_ai_search", self._retriever_vais, emits_stages=True)
        registry.register("rag_engine", self._retriever_rag, emits_stages=True)
        return registry

    @property
    def _embed_model(self) -> str:
        return self._embedding_model

    @property
    def _embed_col(self) -> str:
        return "embedding_multimodal" if self.spec.index_profile in ("multimodal", "bigquery_graphrag") else "embedding"

    def _resolve_model_armor_client(self) -> ModelArmorClient:
        return self._model_armor_client or build_model_armor_client(self.settings)

    async def _screen_input_and_chunks(  # type: ignore[override]
        self,
        cleaned_prompt: str,
        chunks: list[DocumentChunk],
        emitter: StageEmitter,
    ) -> tuple[bool, str, float]:
        """Screen user prompt + untrusted chunks via SDK Model Armor guardrail (3-tuple Arena contract)."""
        blocked, answer, _safe, cost = await _SdkComposableRAGEngine._screen_input_and_chunks(
            self, cleaned_prompt, chunks, emitter
        )
        return blocked, answer, cost

    def _transform_query_local(self, query: str) -> tuple[str, str, L3PreparedQuery]:
        from app.engines.level2_hybrid import PreparedQuery
        from app.engines.level3_multimodal import L3PreparedQuery, prepare_l3_query

        l3 = prepare_l3_query(query)
        mode = self.spec.slots.query_transform
        if mode == "none":
            norm = " ".join(query.split())
            return norm, norm, L3PreparedQuery(base=PreparedQuery(norm, norm, ()), element_intent=(), intent_matches=())
        if mode == "acronym":
            return l3.base.prepared, l3.base.original, L3PreparedQuery(base=l3.base, element_intent=(), intent_matches=())
        return l3.base.prepared, l3.base.original, l3

    def _sdk_query_transform(self, query: str, *, spec: _SdkPipelineSpec) -> QueryTransformResult:
        prepared, _original, l3 = self._transform_query_local(query)
        meta = l3.payload() if spec.slots.query_transform == "acronym_plus_intent" else l3.base.payload()
        return QueryTransformResult(query=prepared, metadata=meta)

    async def _run_query_prep(  # type: ignore[override]
        self,
        query: str,
        emitter: StageEmitter,
        *,
        upload_scope: str | None = None,
    ) -> tuple[str, str, L3PreparedQuery]:
        mode = self.spec.slots.query_transform
        req: dict[str, Any] = {"query": query, "query_transform": mode}
        if mode != "none":
            from app.engines.level2_hybrid import ACRONYM_EXPANSIONS

            req["acronym_map"] = [{"term": t, "expansion": e} for t, e in ACRONYM_EXPANSIONS]
        if mode == "acronym_plus_intent":
            from app.engines.level3_multimodal import ELEMENT_INTENT_KEYWORDS

            req["intent_keywords"] = {i: list(w) for i, w in ELEMENT_INTENT_KEYWORDS}
        async with self.stage(emitter, "query_prep", label=_QUERY_PREP_LABELS[mode], service="Engine (local)", request=req) as ctx:
            prepared, original, l3 = self._transform_query_local(query)
            payload = l3.payload() if mode == "acronym_plus_intent" else l3.base.payload()
            if self.spec.slots.reasoning_mode in AGENTIC_REASONING_MODES:
                from app.engines.level4_agentic import user_message

                payload = {**payload, "handed_to_agent": user_message(l3, upload_scope=upload_scope)}
            ctx.payload = payload
        return prepared, original, l3

    def _record_candidate_ranks(self, candidates: Sequence[HybridCandidate]) -> None:
        qctx = _QUERY_CTX.get()
        if qctx is not None:
            qctx.candidate_ranks.update({c.chunk.chunk_id: (c.rrf_rank, c.rrf_score) for c in candidates})

    def _active_emitter(self, emitter: StageEmitter | None) -> StageEmitter:
        return emitter if emitter is not None else NullStageEmitter(run_id="retrieve", engine=self.engine_id)

    async def _retrieve_bq(
        self,
        prepared: str,
        original: str,
        sol_filter: str | None,
        genai_client: Any,
        bq_client: Any,
        emitter: StageEmitter,
        *,
        caller_access: CallerAccessContext | None = None,
    ) -> tuple[list[HybridCandidate], int]:
        from app.engines.level3_multimodal import candidate_summary

        mode = self.spec.slots.retrieval_mode
        cand_k = self.spec.slots.candidate_k
        tier = "multimodal" if self.spec.index_profile == "bigquery_graphrag" else self.spec.index_profile
        restricted = bool(caller_access and caller_access.is_restricted)
        caller_groups = caller_access.effective_groups if restricted and caller_access is not None else None
        acl_level = _BQ_ACL_LEVELS.get(self.spec.index_profile, "level2_hybrid")
        proj, ds, tbl = self.settings.gcp_project_id, self.settings.bq_dataset, self.settings.bq_table
        timeout = self.settings.query_timeout_seconds

        vector: list[float] = []
        emb_tokens = 0
        if mode in ("vector_cosine", "hybrid_rrf"):
            from app.engines.common_stages import embed_query_stage

            vector, emb_tokens = await embed_query_stage(self, prepared, genai_client, emitter, model=self._embed_model)

        extra_payload: dict[str, Any] = {}
        k_key = "candidate_k"
        if mode == "vector_cosine":
            from app.engines.level1_naive import _run_vector_search_job, build_vector_search_sql

            sql = build_vector_search_sql(
                proj, ds, tbl, top_k=cand_k, include_solicitation_filter=bool(sol_filter),
                tier_profile=tier, embedding_column=self._embed_col, include_acl_filter=restricted,
            )
            params: dict[str, Any] = {"query_embedding": {"dimensions": len(vector), "preview": vector[:_EMBEDDING_PREVIEW_DIMS]}}
            label = f"BigQuery VECTOR_SEARCH ({tier})"
            job_fn: Any = _run_vector_search_job
            job_args: tuple[Any, ...] = (bq_client, sql, vector, sol_filter, timeout)
            k_key = "top_k"
            empty_msg = f"vector_cosine retrieval returned 0 rows for tier '{tier}'"
        else:
            from app.ingestion.bq_indexer import build_hybrid_rrf_sql, build_lexical_search_sql, build_lexical_terms

            terms = build_lexical_terms(original)
            if mode == "lexical_bm25":
                sql = build_lexical_search_sql(
                    proj, ds, tbl, top_k=cand_k, include_solicitation_filter=bool(sol_filter),
                    tier_profile=tier, include_acl_filter=restricted,
                )
                params = {"lexical_query": " ".join(terms), "lexical_terms": list(terms)}
                label = f"BigQuery SEARCH() lexical ({tier})"
                job_fn = run_lexical_query_job
                job_args = (bq_client, sql, terms, sol_filter, timeout)
                empty_msg = f"lexical_bm25 retrieval returned 0 matching rows for tier '{tier}'"
            else:
                from app.engines.level2_hybrid import RRF_K, run_hybrid_query_job

                leg_k = max(cand_k, 50)
                sql = build_hybrid_rrf_sql(
                    proj, ds, tbl, rrf_k=RRF_K, top_k=cand_k, include_solicitation_filter=bool(sol_filter),
                    embedding_column=self._embed_col, tier_profile=tier, vector_k=leg_k, lexical_k=leg_k,
                    include_acl_filter=restricted,
                )
                params = {
                    "query_embedding": {"dimensions": len(vector), "preview": vector[:_EMBEDDING_PREVIEW_DIMS]},
                    "lexical_query": " ".join(terms),
                    "lexical_terms": list(terms),
                }
                label = f"BigQuery VECTOR_SEARCH + SEARCH() → RRF ({tier})"
                job_fn = run_hybrid_query_job
                job_args = (bq_client, sql, vector, terms, sol_filter, timeout)
                extra_payload = {"rrf_k": RRF_K}
                empty_msg = f"hybrid_rrf retrieval returned 0 rows for tier '{tier}'"

        if sol_filter:
            params["solicitation_id"] = sol_filter
        if caller_groups:
            params["caller_groups"] = list(caller_groups)

        async with self.stage(
            emitter, "retrieve", label=label, service="BigQuery",
            request={"sql": sql, "params": params, "candidate_k": cand_k, "tier_profile": tier},
        ) as ctx:
            job_kwargs = {"caller_groups": caller_groups} if caller_groups else {}
            rows, stats = await self.blocking(job_fn, *job_args, **job_kwargs)
            cands = [_row_to_bq_candidate(r, idx, tier, mode) for idx, r in enumerate(rows[:cand_k], start=1)]
            if not cands and not restricted:
                raise RuntimeError(empty_msg)
            acl_meta = {**acl_stage_metadata(acl_level, caller_access), "acl_access_denied": len(cands) == 0} if restricted else {}
            ctx.payload = {
                "rows_returned": len(rows), k_key: cand_k, **extra_payload, **stats,
                "candidates": [candidate_summary(c) for c in cands[:_MAX_CANDIDATES_IN_PAYLOAD]],
                **acl_meta,
            }
        return cands, emb_tokens

    async def _retriever_bq(
        self,
        query: str,
        *,
        spec: _SdkPipelineSpec,
        top_k: int,
        solicitation_filter: str | None = None,
        caller_access: CallerAccessContext | None = None,
        emitter: StageEmitter | None = None,
        engine: Any = None,
    ) -> RetrievalResult:
        _ = (spec, engine)
        qctx = _QUERY_CTX.get()
        original = qctx.original if qctx is not None else query
        genai_client = (qctx.genai_client if qctx and qctx.genai_client is not None else None) or gcp_clients.get_genai_client(self.settings)
        bq_client = (qctx.bq_client if qctx and qctx.bq_client is not None else None) or gcp_clients.get_bigquery_client(self.settings)
        active_emitter = self._active_emitter(emitter)
        cands, emb_tokens = await self._retrieve_bq(
            query, original, solicitation_filter, genai_client, bq_client, active_emitter, caller_access=caller_access
        )
        flags: dict[str, Any] = {}
        if self.spec.index_profile == "bigquery_graphrag":
            from app.engines.bigquery_graphrag import LAYOUT_SOURCE as GRAPHRAG_LAYOUT_SOURCE, BigQueryGraphRAGEngine

            graph_helper = BigQueryGraphRAGEngine(
                settings=self.settings, synthesis_model=self.synthesis_model, ranking_client=self._ranking_client
            )
            cands, _, _ = await graph_helper._graph_expand(
                cands, original, solicitation_filter, bq_client, active_emitter,
                caller_access=caller_access, max_total=top_k,
            )
            if not cands:
                flags["layout_source"] = GRAPHRAG_LAYOUT_SOURCE
        self._record_candidate_ranks(cands)
        return RetrievalResult(chunks=[c.chunk for c in cands], embedding_tokens=emb_tokens, flags=flags, service="BigQuery")

    async def _retriever_scann(
        self,
        query: str,
        *,
        spec: _SdkPipelineSpec,
        top_k: int,
        solicitation_filter: str | None = None,
        caller_access: CallerAccessContext | None = None,
        emitter: StageEmitter | None = None,
        engine: Any = None,
    ) -> RetrievalResult:
        from app.engines.common_stages import embed_query_stage

        _ = (spec, engine)
        qctx = _QUERY_CTX.get()
        original = qctx.original if qctx is not None else query
        genai_client = (qctx.genai_client if qctx and qctx.genai_client is not None else None) or gcp_clients.get_genai_client(self.settings)
        active_emitter = self._active_emitter(emitter)
        vector, emb_tokens = await embed_query_stage(self, query, genai_client, active_emitter, model=self._embed_model)
        dense_only = self.spec.slots.retrieval_mode == "vector_cosine"

        helper: Any
        if self.spec.index_profile == "cloudsql_pgvector":
            from app.engines.cloudsql_pgvector import LAYOUT_SOURCE as layout, CloudSQLPgVectorEngine

            helper = CloudSQLPgVectorEngine(
                settings=self.settings, synthesis_model=self.synthesis_model,
                ranking_client=self._ranking_client, conn_factory=self._cloudsql_conn_factory,
            )
        elif self.spec.index_profile == "alloydb_scann":
            from app.engines.alloydb_scann import LAYOUT_SOURCE as layout, AlloyDBScaNNEngine

            helper = AlloyDBScaNNEngine(
                settings=self.settings, synthesis_model=self.synthesis_model,
                ranking_client=self._ranking_client, conn_factory=self._alloydb_conn_factory,
            )
        else:
            from app.engines.vertex_vector_v2 import LAYOUT_SOURCE as layout, VertexVectorSearchV2Engine

            helper = VertexVectorSearchV2Engine(
                settings=self.settings, synthesis_model=self.synthesis_model,
                ranking_client=self._ranking_client, vvs2_client=self._vvs2_client,
            )
        cands = await helper._retrieve_candidates(
            vector, original, solicitation_filter, active_emitter,
            candidate_k=top_k, caller_access=caller_access, dense_only=dense_only,
        )
        self._record_candidate_ranks(cands)
        return RetrievalResult(
            chunks=[c.chunk for c in cands], embedding_tokens=emb_tokens,
            flags={"layout_source": layout}, service=self.spec.index_profile,
        )

    async def _retriever_vais(
        self,
        query: str,
        *,
        spec: _SdkPipelineSpec,
        top_k: int,
        solicitation_filter: str | None = None,
        caller_access: CallerAccessContext | None = None,
        emitter: StageEmitter | None = None,
        engine: Any = None,
    ) -> RetrievalResult:
        from app.engines.level2_hybrid import PreparedQuery
        from app.engines.managed_vertex import ManagedVertexSearchEngine, is_upload_scope
        from app.engines.vais_search import LAYOUT_SOURCE as VAIS_LAYOUT_SOURCE, segment_chunks

        _ = (spec, engine)
        qctx = _QUERY_CTX.get()
        original = qctx.original if qctx is not None else query
        in_adk = bool(qctx and qctx.in_adk_tool)
        if in_adk:
            scope = solicitation_filter if (solicitation_filter and solicitation_filter.startswith("upl_")) else None
        else:
            is_upload_scope(solicitation_filter)
            scope = solicitation_filter
        cfg = replace(self.settings, vais_page_size=top_k, vais_summary_result_count=self.spec.slots.top_k)
        helper = ManagedVertexSearchEngine(settings=cfg, synthesis_model=self.synthesis_model, client=self._vais_client)
        outcome = await helper._retrieve(
            PreparedQuery(original, query, ()), self._active_emitter(emitter),
            solicitation_filter=scope, caller_access=caller_access,
        )
        hits = outcome.hits if (in_adk or self.spec.slots.reranker == "vertex_ranking_api") else helper._context_hits(outcome)
        return RetrievalResult(
            chunks=segment_chunks(hits),
            cost_usd=vais_query_cost_usd(searches=1, summary_queries=0),
            flags={"layout_source": VAIS_LAYOUT_SOURCE},
            service="Vertex AI Search",
        )

    async def _retriever_rag(
        self,
        query: str,
        *,
        spec: _SdkPipelineSpec,
        top_k: int,
        solicitation_filter: str | None = None,
        caller_access: CallerAccessContext | None = None,
        emitter: StageEmitter | None = None,
        engine: Any = None,
    ) -> RetrievalResult:
        from app.engines.level2_hybrid import PreparedQuery
        from app.engines.rag_engine import LAYOUT_SOURCE as RAG_ENGINE_LAYOUT_SOURCE, RagEngine, hits_to_chunks

        _ = (spec, caller_access, engine)
        qctx = _QUERY_CTX.get()
        original = qctx.original if qctx is not None else query
        scope = (
            (solicitation_filter if (solicitation_filter and solicitation_filter.startswith("upl_")) else None)
            if (qctx and qctx.in_adk_tool)
            else solicitation_filter
        )
        cfg = replace(self.settings, rag_engine_top_k=top_k)
        helper_rag = RagEngine(settings=cfg, synthesis_model=self.synthesis_model, client=self._rag_client)
        hits, _, _, _ = await helper_rag._retrieve(
            PreparedQuery(original, query, ()), self._active_emitter(emitter), solicitation_filter=scope
        )
        return RetrievalResult(
            chunks=hits_to_chunks(hits),
            flags={"layout_source": RAG_ENGINE_LAYOUT_SOURCE},
            service="Vertex AI RAG Engine",
        )

    async def _synthesize_chunks(
        self, query: str, chunks: list[DocumentChunk], emitter: StageEmitter, emb_tokens: int
    ) -> tuple[str, TokenUsage]:
        from app.engines.common_stages import synthesize_stage

        if self.spec.slots.context_order == "authority_amendment_first":
            from app.engines.level3_multimodal import L3_INSTRUCTION, build_authority_context

            context_block, headers, mix = build_authority_context(chunks)
            return await synthesize_stage(
                self, self.synthesis_model, query, context_block, len(chunks), emitter, emb_tokens,
                instruction=L3_INSTRUCTION, embedding_model=self._embed_model,
                extra_payload={"authority_headers": headers, "element_mix": mix, "context_order": "authority_amendment_first"},
            )
        context_block = "\n\n".join(
            f"[{c.doc_name} | Sec: {c.section_id or 'GENERAL'} | p.{c.page_number}]: {c.content[:_MAX_CONTEXT_CHUNK_CHARS]}"
            for c in chunks
        )
        return await synthesize_stage(
            self, self.synthesis_model, query, context_block, len(chunks), emitter, emb_tokens,
            embedding_model=self._embed_model, extra_payload={"context_order": "score_order"},
        )

    async def _acl_zero_result(
        self,
        *,
        cleaned: str,
        caller_access: CallerAccessContext,
        emb_tokens: int,
        base_cost: float,
        layout: str,
        start: float,
        emitter: StageEmitter,
    ) -> EngineResult:
        """Emit deterministic zero-leak refusal preserving RAG Arena's procurement refusal wording."""
        await self._skip_if_declared(emitter, "rerank", f"0 authorized chunks after ACL filtering ({caller_access.persona_id})")
        await self._skip_if_declared(emitter, "guardrail_in", "0 authorized chunks after ACL filtering")
        refusal = acl_refusal_answer(caller_access, cleaned)
        acl_meta = acl_stage_metadata(self.spec.preset_level_id(self.settings) or "level2_hybrid", caller_access)
        async with self.stage(
            emitter, "synthesize", label="Row-level security refusal (0 authorized chunks)",
            service="ACL Policy (local)", request={"query": cleaned, "context_chunks": 0, **acl_meta},
        ) as ctx:
            ctx.payload = {
                "model": self.synthesis_model.id, "answer": refusal,
                "prompt_tokens": 0, "output_tokens": 0, "acl_access_denied": True, **acl_meta,
            }
        await self._skip_if_declared(emitter, "guardrail_out", "Deterministic ACL refusal (no synthesized LLM output)")
        return self._halted_result(
            refusal, emb_tokens=emb_tokens, extra_cost=base_cost, reranked=False, layout=layout, start=start, emitter=emitter
        )

    async def _run_managed_inline(
        self,
        cleaned: str,
        prepared: str,
        original: str,
        sol_filter: str | None,
        top_k: int,
        start: float,
        emitter: StageEmitter,
        *,
        caller_access: CallerAccessContext | None = None,
    ) -> EngineResult:
        """Execute managed inline-synthesis pseudo-models (VAIS summary / RAG Engine VertexRagStore)."""
        from app.engines.level2_hybrid import PreparedQuery

        if self.spec.index_profile == "vertex_ai_search":
            from app.engines.managed_vertex import ManagedVertexSearchEngine, is_upload_scope
            from app.engines.vais_search import LAYOUT_SOURCE as VAIS_LAYOUT_SOURCE, segment_chunks

            is_upload_scope(sol_filter)
            cfg = replace(self.settings, vais_page_size=self.spec.slots.candidate_k, vais_summary_result_count=top_k)
            helper = ManagedVertexSearchEngine(settings=cfg, synthesis_model=self.synthesis_model, client=self._vais_client)
            outcome = await helper._retrieve(
                PreparedQuery(original, prepared, ()), emitter, solicitation_filter=sol_filter, caller_access=caller_access
            )
            if not outcome.hits and caller_access is not None and caller_access.is_restricted:
                return await self._acl_zero_result(
                    cleaned=cleaned, caller_access=caller_access, emb_tokens=0,
                    base_cost=vais_query_cost_usd(searches=1, summary_queries=0),
                    layout=VAIS_LAYOUT_SOURCE, start=start, emitter=emitter,
                )
            answer, usage, cites, _ = await helper._synthesize_summary(outcome, emitter)
            ctx_chunks = segment_chunks(helper._context_hits(outcome))
            return EngineResult(
                engine_id=self.engine_id, engine_label=self.engine_label, answer=answer,
                citations=self.chunks_to_citations(cites, max_citations=min(len(cites), 50)) if cites else [],
                retrieved_chunks=ctx_chunks, agent_steps=[],
                latency_ms=max(1, int((time.perf_counter() - start) * 1000)),
                cost_usd=helper._cost(usage), stage_log=self.stage_log_of(emitter), usage=usage,
                flags=EngineFlags(reranker_used=False, adk_runner_used=False, layout_source=VAIS_LAYOUT_SOURCE),
            )

        from app.engines.rag_engine import LAYOUT_SOURCE as RAG_ENGINE_LAYOUT_SOURCE, RagEngine, hits_to_chunks

        cfg = replace(self.settings, rag_engine_top_k=self.spec.slots.candidate_k)
        helper_rag = RagEngine(settings=cfg, synthesis_model=self.synthesis_model, client=self._rag_client)
        hits, res, file_ids, corpus_label = await helper_rag._retrieve(
            PreparedQuery(original, prepared, ()), emitter, solicitation_filter=sol_filter
        )
        answer, usage, priced_id = await helper_rag._synthesize_grounded(cleaned, res, file_ids, corpus_label, emitter)
        top_chunks = hits_to_chunks(hits)[:top_k]
        return EngineResult(
            engine_id=self.engine_id, engine_label=self.engine_label, answer=answer,
            citations=self.chunks_to_citations(top_chunks, max_citations=len(top_chunks)) if top_chunks else [],
            retrieved_chunks=top_chunks, agent_steps=[],
            latency_ms=max(1, int((time.perf_counter() - start) * 1000)),
            cost_usd=cost_from_usage(usage, priced_id), stage_log=self.stage_log_of(emitter), usage=usage,
            flags=EngineFlags(reranker_used=False, adk_runner_used=False, layout_source=RAG_ENGINE_LAYOUT_SOURCE),
        )

    async def search_multimodal(
        self,
        query: str,
        *,
        solicitation_filter: str | None,
        element_types: tuple[str, ...],
        genai_client: Any,
        bq_client: Any,
        emitter: StageEmitter,
        caller_access: CallerAccessContext | None = None,
    ) -> MultimodalSearch:
        """Retriever entrypoint used by ADK ``search_procurement_corpus`` across ALL index profiles & reranker slots."""
        from app.engines.level3_multimodal import MultimodalSearch

        prepared, original, _ = self._transform_query_local(query)
        token = _QUERY_CTX.set(_QueryCtx(original=original, genai_client=genai_client, bq_client=bq_client, in_adk_tool=True))
        try:
            retrieval = await self.retrieve_chunks(
                prepared, solicitation_filter=solicitation_filter, caller_access=caller_access, emitter=emitter
            )
            kept = [c for c in retrieval.chunks if not element_types or c.element_type in element_types]
            if self.spec.slots.reranker == "vertex_ranking_api" and kept:
                selected, _, _ = await self._rerank_chunks(original, kept, top_k=self.spec.slots.top_k, emitter=emitter)
                top = tuple(selected)
                billed = rank_billed_counts(len(kept))
            else:
                top = tuple(kept[: self.spec.slots.top_k])
                billed = 0
        finally:
            _QUERY_CTX.reset(token)

        if self._adk_screen_chunks and top:
            report = await self._get_guardrail().screen_chunks(  # type: ignore[attr-defined]
                top, max_concurrency=self.config.max_guardrail_concurrency, stop_on_match=True
            )
            self._adk_screened_tokens += report.tokens_screened
            if report.blocked:
                idx = report.matched_indices[0]
                verdict = report.verdicts[idx]
                raise _AdkChunkBlockedError(top[idx], verdict.matched_filters, self._adk_screened_tokens, verdict.duration_ms)
        return MultimodalSearch(
            chunks=top, candidates=len(retrieval.chunks), filtered_candidates=len(kept),
            embedding_tokens=retrieval.embedding_tokens, rank_billed_counts=billed, stage_records=self.stage_log_of(emitter),
        )

    async def _run_adk_agent(
        self,
        cleaned: str,
        sol_filter: str | None,
        start: float,
        emitter: BaseStageEmitter,
        *,
        caller_access: CallerAccessContext | None = None,
    ) -> EngineResult:
        from app.engines.agent_ledger import AgentLedger
        from app.engines.agent_runtime import MODEL_CALL_ATTEMPTS, AgentLimits, agent_instruction_for_tools, run_agent
        from app.engines.agent_tools import ToolDeps, build_tools
        from app.engines.level4_agentic import (
            DEADLINE_MARGIN_SECONDS,
            FINAL_ANSWER_SOURCE,
            MAX_JUDGE_CHUNKS,
            _layout_source,
            _tool_calls_by_name,
            final_answer_check,
            resolve_citations,
            user_message,
            verification_summary,
        )

        upload_scope: str | None = None
        if sol_filter:
            if not sol_filter.startswith("upl_"):
                raise ValueError("ADK agent chooses corpus solicitation filters itself; solicitation_filter is only for upl_* workspaces")
            from app.ingestion.uploads import check_workspace_id

            upload_scope = check_workspace_id(sol_filter)
        deadline = time.monotonic() + self.settings.query_timeout_seconds - DEADLINE_MARGIN_SECONDS
        _, _, l3 = await self._run_query_prep(cleaned, emitter, upload_scope=upload_scope)
        blocked_in, blocked_answer, _, in_cost = await _SdkComposableRAGEngine._screen_input_and_chunks(self, cleaned, [], emitter)
        if blocked_in:
            await self._skip_if_declared(emitter, "agent_turn", "Halted by Google Cloud Model Armor (MATCH_FOUND on user prompt)")
            await emitter.skipped("synthesize", reason="Halted by Google Cloud Model Armor (MATCH_FOUND before agent loop)")
            await self._skip_if_declared(emitter, "guardrail_out", "Agent loop skipped due to pre-synthesis guardrail block")
            return self._halted_result(
                blocked_answer, emb_tokens=0, extra_cost=in_cost, reranked=False, layout="pymupdf", start=start, emitter=emitter
            )

        ledger = AgentLedger(run_id=emitter.run_id)
        retriever_spec = replace(
            self.spec, slots=replace(self.spec.slots, reasoning_mode="single_pass", agent_tools=()), guardrail="none"
        )
        retriever = ComposableRAGEngine(
            retriever_spec, settings=self.settings, synthesis_model=self.synthesis_model,
            ranking_client=self._ranking_client, vais_client=self._vais_client, rag_client=self._rag_client,
            cloudsql_conn_factory=self._cloudsql_conn_factory, alloydb_conn_factory=self._alloydb_conn_factory,
            vvs2_client=self._vvs2_client, model_armor_client=self._model_armor_client,
        )
        retriever._adk_screen_chunks = self.guardrail_mode == "full"
        needs_bq = self.spec.index_profile in BQ_INDEX_PROFILES or "check_amendments" in self.spec.slots.agent_tools
        deps = ToolDeps(
            settings=self.settings, retriever=retriever, genai_client=gcp_clients.get_genai_client(self.settings),
            bq_client=gcp_clients.get_bigquery_client(self.settings) if needs_bq else None,
            ledger=ledger, upload_scope=upload_scope, tier_profile=self.spec.index_profile, caller_access=caller_access,
        )
        limits = AgentLimits(
            max_turns=self.settings.agent_max_turns,
            max_tool_calls_per_turn=self.settings.agent_max_tool_calls_per_turn,
            budget_seconds=max(1.0, deadline - time.monotonic()),
        )
        enabled_tools = self.spec.slots.agent_tools
        req = {
            "framework": "google-adk", "agent": "LlmAgent", "runner": "InMemoryRunner",
            "model": self.synthesis_model.id, "tools": list(enabled_tools),
            "instruction": agent_instruction_for_tools(limits.max_tool_calls_per_turn, enabled_tools),
            "max_turns": limits.max_turns, "max_tool_calls_per_turn": limits.max_tool_calls_per_turn,
            "model_call_attempts": MODEL_CALL_ATTEMPTS,
        }
        chunk_blocked: _AdkChunkBlockedError | None = None
        async with self.stage(
            emitter, "agent_turn", label="ADK agent loop (tools)",
            service=f"Google ADK · Vertex AI · {self.synthesis_model.label}", request=req,
        ) as ctx:
            tools = build_tools(deps, enabled_tools=enabled_tools)
            agent = build_agent(self.synthesis_model, self.settings, tools, enabled_tools=enabled_tools)
            try:
                outcome: AgentOutcome = await run_agent(
                    agent, user_message(l3, upload_scope=upload_scope), limits=limits, ledger=ledger, emitter=emitter
                )
            except _AdkChunkBlockedError as blocked_exc:
                chunk_blocked = blocked_exc
                ctx.payload = {
                    "match_state": "MATCH_FOUND", "blocked": True, "blocked_target": "retrieved_chunk",
                    "blocked_chunk_id": blocked_exc.chunk.chunk_id, "blocked_doc_name": blocked_exc.chunk.doc_name,
                    "matched_filters": list(blocked_exc.matched_filters),
                    "latency_ms": max(0, blocked_exc.latency_ms), "tokens_screened": blocked_exc.tokens,
                }
            else:
                cites: ResolvedCitations = resolve_citations(
                    outcome.final_text, ledger,
                    allow_empty_abstention=bool(deps.caller_access and deps.caller_access.is_restricted),
                )
                ctx.payload = {
                    "turns": len(outcome.turns), "agent_turn_events": outcome.agent_turn_events,
                    "tool_calls": len(ledger.tool_records), "tool_calls_by_name": _tool_calls_by_name(ledger),
                    **verification_summary(ledger),
                    "final_answer_check": final_answer_check(cites.answer, cites.chunks, ledger),
                    "final_answer_source": FINAL_ANSWER_SOURCE, "final_turn_index": outcome.final_turn_index,
                    "tokens": outcome.tokens().to_dict(), "citations": [c.chunk_id for c in cites.chunks],
                    "tool_chunks_returned": len(ledger.chunks),
                }

        tool_armor_cost = model_armor_cost_usd(retriever._adk_screened_tokens)
        if chunk_blocked is not None:
            await emitter.skipped("synthesize", reason="Halted by Google Cloud Model Armor (MATCH_FOUND on ADK retrieved chunk)")
            await self._skip_if_declared(emitter, "guardrail_out", "Synthesis skipped due to retrieved-chunk guardrail block")
            blocked_msg = (
                "Synthesis halted by Google Cloud Model Armor before ADK synthesis "
                f"(filterMatchState=MATCH_FOUND; target=retrieved_chunk; chunk_id={chunk_blocked.chunk.chunk_id}; "
                f"doc={chunk_blocked.chunk.doc_name}; matched_filters={', '.join(chunk_blocked.matched_filters)})."
            )
            halted = self._halted_result(
                blocked_msg, emb_tokens=ledger.usage.embedding_tokens,
                extra_cost=rank_cost_usd(ledger.usage.rank_billed_counts) + in_cost + tool_armor_cost,
                reranked=ledger.usage.rank_billed_counts > 0, layout="pymupdf", start=start, emitter=emitter,
            )
            return replace(halted, flags=replace(halted.flags, adk_runner_used=True))

        tokens = outcome.tokens()
        final = next(t for t in outcome.turns if t.turn_index == outcome.final_turn_index)
        async with self.stage(
            emitter, "synthesize", label="Final response (ADK agent)",
            service=f"Google ADK · Vertex AI · {self.synthesis_model.label}",
            request={"model": self.synthesis_model.id, "source": FINAL_ANSWER_SOURCE, "final_turn_index": final.turn_index},
        ) as ctx:
            ctx.payload = {
                "model": self.synthesis_model.id, "provider": self.synthesis_model.provider,
                "prompt_tokens": tokens.prompt, "output_tokens": tokens.output, "thinking_tokens": tokens.thinking,
                "turns": len(outcome.turns), "answer": cites.answer,
            }
        blocked_out, final_answer, out_cost = await self._screen_model_output(cites.answer, cleaned, emitter)
        usage = TokenUsage(
            prompt_tokens=tokens.prompt, output_tokens=tokens.output, thinking_tokens=tokens.thinking,
            embedding_tokens=ledger.usage.embedding_tokens, model=self.synthesis_model.id, embedding_model=self._embed_model,
        )
        steps = [
            AgentStep(step_number=i, tool_name=r.tool_name, tool_args=r.args, result_summary=r.summary, latency_ms=r.duration_ms)
            for i, r in enumerate(ledger.tool_records, start=1)
        ]
        citations: list[Citation] = (
            [] if (blocked_out or not cites.chunks) else self.chunks_to_citations(list(cites.chunks), max_citations=len(cites.chunks))
        )
        return EngineResult(
            engine_id=self.engine_id, engine_label=self.engine_label, answer=final_answer, citations=citations,
            retrieved_chunks=[] if blocked_out else list(ledger.chunks[:MAX_JUDGE_CHUNKS]), agent_steps=steps,
            latency_ms=max(1, int((time.perf_counter() - start) * 1000)),
            cost_usd=round(
                cost_from_usage(usage, self.synthesis_model.id)
                + rank_cost_usd(ledger.usage.rank_billed_counts)
                + in_cost + tool_armor_cost + out_cost,
                8,
            ),
            stage_log=self.stage_log_of(emitter), usage=usage,
            flags=EngineFlags(
                reranker_used=ledger.usage.rank_billed_counts > 0,
                adk_runner_used=True,
                layout_source=_layout_source(ledger.chunks) or "pymupdf",
            ),
        )

    async def run_query(
        self,
        query: str,
        *,
        question_id: str | None = None,
        solicitation_filter: str | None = None,
        emitter: StageEmitter | None = None,
        caller_access: CallerAccessContext | None = None,
        top_k: int | None = None,
    ) -> EngineResult:
        """Execute ``self.spec`` across all configured query slots with real ``StageEmitter`` telemetry."""
        cleaned = self.validate_query_inputs(query, solicitation_filter)
        if not self.settings.is_live:
            raise RuntimeError("ComposableRAGEngine requires DEMO_MODE=live|record; use build_composable_engine for replay")
        if caller_access is not None and not isinstance(caller_access, CallerAccessContext):
            raise TypeError("caller_access must be a CallerAccessContext")
        resolved_top_k = self._effective_top_k(top_k)
        active_emitter: StageEmitter = (
            NullStageEmitter(run_id=question_id or "run", engine=self.engine_id) if emitter is None else emitter
        )
        start = time.perf_counter()
        await self._check_acl_supported(caller_access, cleaned, active_emitter)
        await self._ensure_guardrail_ready(active_emitter)
        if self.spec.slots.reasoning_mode in AGENTIC_REASONING_MODES:
            if not isinstance(active_emitter, BaseStageEmitter):
                raise TypeError("ADK agent mode requires a BaseStageEmitter")
            return await self._run_adk_agent(cleaned, solicitation_filter, start, active_emitter, caller_access=caller_access)

        prepared, original, _ = await self._run_query_prep(cleaned, active_emitter)
        if self.synthesis_model.provider in _INLINE_MANAGED_PROVIDERS:
            return await self._run_managed_inline(
                cleaned, prepared, original, solicitation_filter, resolved_top_k, start, active_emitter,
                caller_access=caller_access,
            )

        token = _QUERY_CTX.set(_QueryCtx(original=original))
        try:
            retrieval = await self.retrieve_chunks(
                prepared, top_k=resolved_top_k, solicitation_filter=solicitation_filter,
                caller_access=caller_access, emitter=active_emitter,
            )
            base_cost = float(retrieval.cost_usd)
            is_bq = self.spec.index_profile in BQ_INDEX_PROFILES
            flag_layout = str(retrieval.flags.get("layout_source") or "pymupdf")
            if not retrieval.chunks and caller_access is not None and caller_access.is_restricted:
                return await self._acl_zero_result(
                    cleaned=cleaned, caller_access=caller_access, emb_tokens=retrieval.embedding_tokens,
                    base_cost=base_cost, layout=flag_layout, start=start, emitter=active_emitter,
                )
            if self.spec.slots.reranker == "none":
                selected = retrieval.chunks if self.spec.index_profile == "vertex_ai_search" else retrieval.chunks[:resolved_top_k]
                rank_cost, reranked_flag = 0.0, False
            else:
                selected, rank_cost, reranked_flag = await self._rerank_chunks(
                    original, retrieval.chunks, top_k=resolved_top_k, emitter=active_emitter
                )
        finally:
            _QUERY_CTX.reset(token)

        layout = _bq_layout_source(selected) if is_bq else flag_layout
        blocked_in, blocked_answer, safe_chunks, in_cost = await _SdkComposableRAGEngine._screen_input_and_chunks(
            self, cleaned, selected, active_emitter
        )
        if blocked_in:
            await active_emitter.skipped("synthesize", reason="Halted by Google Cloud Model Armor (MATCH_FOUND before synthesis)")
            await self._skip_if_declared(active_emitter, "guardrail_out", "Synthesis skipped due to pre-synthesis guardrail block")
            return self._halted_result(
                blocked_answer, emb_tokens=retrieval.embedding_tokens,
                extra_cost=base_cost + rank_cost + in_cost, reranked=reranked_flag,
                layout=layout, start=start, emitter=active_emitter,
            )

        answer, usage = await self._synthesize_chunks(cleaned, safe_chunks, active_emitter, retrieval.embedding_tokens)
        blocked_out, final_answer, out_cost = await self._screen_model_output(answer, cleaned, active_emitter)
        citations = [] if (blocked_out or not safe_chunks) else self.chunks_to_citations(safe_chunks, max_citations=len(safe_chunks))
        return EngineResult(
            engine_id=self.engine_id, engine_label=self.engine_label, answer=final_answer, citations=citations,
            retrieved_chunks=[] if blocked_out else safe_chunks, agent_steps=[],
            latency_ms=max(1, int((time.perf_counter() - start) * 1000)),
            cost_usd=round(self._usage_cost(usage) + base_cost + rank_cost + in_cost + out_cost, 8),
            stage_log=self.stage_log_of(active_emitter), usage=usage,
            flags=EngineFlags(
                reranker_used=reranked_flag, adk_runner_used=False,
                layout_source=_bq_layout_source(safe_chunks) if is_bq else flag_layout,
            ),
        )


def build_composable_engine(
    spec: PipelineSpec,
    settings: ArenaSettings | None = None,
    *,
    models: RunModels | None = None,
) -> BaseRAGEngine:
    """Build a ``ComposableRAGEngine`` in live/record mode, or a preset ``ReplayRAGEngine`` in replay mode."""
    cfg = settings or ArenaSettings()
    if models is not None:
        validate_pipeline_models(spec, models)
    if cfg.demo_mode == "replay":
        preset_id = spec.preset_level_id(cfg)
        if preset_id is not None:
            return ReplayRAGEngine(
                engine_id=preset_id,
                engine_label=spec.summary_label(cfg),
                stages=active_query_stages(spec),
                tier_profile=spec.index_profile,
                settings=cfg,
                models=models,
            )
        return _UnrecordedCustomReplayEngine(spec, cfg)
    return ComposableRAGEngine(spec, settings=cfg, synthesis_model=models.synthesis if models else None)


__all__ = [
    "ComposableRAGEngine",
    "build_composable_engine",
    "run_lexical_query_job",
]
