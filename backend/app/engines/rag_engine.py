"""Level 2: Managed Vertex AI RAG Engine adapter over ``rag_composer.engines.rag_engine``.

Delegates ``:retrieveContexts`` request building/parsing (preserving cosine-distance score semantics),
fail-closed ``AclEnforcementUnsupportedError`` on restricted personas, native ``VertexRagStore``
grounded synthesis, and resource redaction to ``rag_composer.engines.rag_engine.VertexRagEngine``,
while preserving ``ArenaSettings`` validation, procurement instruction wording, ``rag-arena-``
upload corpus naming, pooled ``VertexRagClient`` construction, dynamic ``get_genai_client`` lookup,
and ``ComposableRAGEngine`` helper signatures.
"""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Any

from app.core.acl import CallerAccessContext
from app.core.config import ArenaSettings, get_settings
from app.core.gcp_clients import get_access_token, get_genai_client
from app.core.models import EngineResult, TokenUsage
from app.core.models_catalog import PROVIDER_VERTEX_RAG_ENGINE, ModelSpec, spec_for_settings_model
from app.core.rag_engine_client import RagEngineResources, VertexRagClient
from app.core.telemetry import StageEmitter
from app.engines.base import BaseRAGEngine
from app.engines.level2_hybrid import ACRONYM_EXPANSIONS, PreparedQuery, prepare_query
from app.engines.synthesis import build_synthesizer
from app.ingestion.rag_engine_job import UPLOAD_CORPUS_PREFIX
from app.ingestion.uploads import check_workspace_id
from rag_composer.core.config import RagEngineConfig
from rag_composer.engines.rag_engine import (
    BBOX_SOURCE,
    LAYOUT_SOURCE,
    RETRIEVE_SERVICE,
    SCORE_SEMANTICS,
    TIER_PROFILE,
    RagEngineResponseError,
    RetrievedContextHit,
    VertexRagEngine as _SdkVertexRagEngine,
    VertexRagEngineConfig,
    _MAX_CONTEXTS,
    _MAX_TEXT_CHARS,
    _UPLOAD_FILE_PREFIX_RE,
    _clean_doc_name,
    _parse_page_span,
    _redact_all as _sdk_redact_all,
    build_retrieve_body,
    chunks_context,
    hits_to_chunks,
    parse_retrieve_response,
)
from rag_composer.engines.synthesis import ModelSpecLike, SynthesisModelSpec, Synthesizer

MODEL_INSTRUCTION = (
    "Answer the procurement question using ONLY the retrieved Vertex AI RAG Engine chunks below. Each chunk is "
    "headed by its document and page. Cite the document name and page for every claim. If the chunks do not "
    "contain the answer, say so."
)
_ENGINE_LABEL = "Level 2: Managed Vertex AI RAG Engine"
_CORPUS_SOL_RE = re.compile(r"^solicitation_[0-9]{2}$")


def build_rag_client(settings: ArenaSettings) -> VertexRagClient:
    """Bounded-retry REST client inside the query budget."""
    return VertexRagClient(
        project_id=settings.gcp_project_id,
        location=settings.rag_engine_location,
        token_provider=lambda: get_access_token(settings),
        attempt_timeout_seconds=float(settings.rag_engine_timeout_seconds),
        budget_seconds=float(min(settings.rag_engine_timeout_seconds * 2, settings.query_timeout_seconds)),
    )


def _redact_all(text: str, settings: ArenaSettings, extra_corpus_id: str = "") -> str:
    return _sdk_redact_all(
        text,
        project_id=settings.gcp_project_id,
        corpus_id=settings.rag_engine_corpus_id,
        extra_corpus_id=extra_corpus_id,
        corpus_bucket=settings.gcs_corpus_bucket,
        upload_bucket=settings.upload_bucket,
    )


def _resolve_target_corpus(
    client: VertexRagClient, settings: ArenaSettings, solicitation_filter: str | None
) -> tuple[RagEngineResources, tuple[str, ...], str]:
    """Return ``(resources, rag_file_ids, corpus_display_label)`` for corpus or ``upl_<12hex>`` queries."""
    engine = RagEngine(settings=settings, client=client)
    corpus_id, file_ids, corpus_label = engine._resolve_target_corpus(client, solicitation_filter, None)
    return RagEngineResources(settings.gcp_project_id, settings.rag_engine_location, corpus_id), file_ids, corpus_label


def _to_sdk_config(settings: ArenaSettings, synthesis_model: ModelSpec) -> VertexRagEngineConfig:
    base_spec = spec_for_settings_model(settings, settings.gemini_fast_model)
    return VertexRagEngineConfig(
        project_id=settings.gcp_project_id.strip() or "unconfigured-project",
        rag=RagEngineConfig(
            corpus_id=settings.rag_engine_corpus_id,
            location=settings.rag_engine_location,
            embedding_model=settings.rag_engine_embedding_model,
            top_k=settings.rag_engine_top_k,
            chunk_size=settings.rag_engine_chunk_size,
            chunk_overlap=settings.rag_engine_chunk_overlap,
            timeout_seconds=settings.rag_engine_timeout_seconds,
        ),
        corpus_bucket=settings.gcs_corpus_bucket,
        upload_bucket=settings.upload_bucket,
        upload_corpus_prefix=UPLOAD_CORPUS_PREFIX,
        default_model=settings.gemini_fast_model,
        grounded_base_model=base_spec.id,
        genai_location=base_spec.location,
        thinking_level=settings.gemini_thinking_level,
        query_timeout_seconds=settings.query_timeout_seconds,
        use_grounded_mode=synthesis_model.provider == PROVIDER_VERTEX_RAG_ENGINE,
        engine_label=_ENGINE_LABEL,
    )


class RagEngine(_SdkVertexRagEngine, BaseRAGEngine):
    """Level 2: Managed Vertex AI RAG Engine (``RagCorpus`` + ``:retrieveContexts`` + catalog LLM | ``VertexRagStore``)."""

    engine_id: str = "rag_engine"
    engine_label: str = _ENGINE_LABEL
    tier_profile: str = TIER_PROFILE
    stages: tuple[str, ...] = ("query_prep", "retrieve", "synthesize", "evaluate")

    def __init__(
        self,
        settings: ArenaSettings | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        client: VertexRagClient | None = None,
    ) -> None:
        resolved = get_settings() if settings is None else settings
        if not isinstance(resolved, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance or None")
        if synthesis_model is not None and not isinstance(synthesis_model, ModelSpec):
            raise TypeError("synthesis_model must be a ModelSpec or None")
        self.settings: ArenaSettings = resolved
        resolved_model = synthesis_model or spec_for_settings_model(resolved, resolved.gemini_fast_model)
        _SdkVertexRagEngine.__init__(
            self,
            _to_sdk_config(resolved, resolved_model),
            synthesis_model=resolved_model,
            client=client,
            token_provider=lambda: get_access_token(resolved),
            query_prep=lambda q: prepare_query(q).prepared,
            instruction=MODEL_INSTRUCTION,
        )
        self.synthesis_model: ModelSpec = resolved_model

    def _get_client(self) -> Any:
        return self._client if self._client is not None else build_rag_client(self.settings)

    def _get_genai_client(self, location: str) -> Any:
        return self._genai_client if self._genai_client is not None else get_genai_client(self.settings, location=location)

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
            ctx.payload = {**prepared.payload(), "sent_to": "Vertex AI RAG Engine query.text"}
        return prepared.original, prepared.prepared

    def _resolve_target_corpus(
        self,
        client: Any,
        solicitation_filter: str | None,
        explicit_file_ids: Sequence[str] | None,
    ) -> tuple[str, tuple[str, ...], str]:
        if explicit_file_ids is not None:
            if not self.settings.rag_engine_corpus_id:
                raise RuntimeError("rag_engine needs RAG_ENGINE_CORPUS_ID in .env")
            return super()._resolve_target_corpus(client, solicitation_filter, explicit_file_ids)
        if not solicitation_filter or not solicitation_filter.strip():
            if not self.settings.rag_engine_corpus_id:
                raise RuntimeError(
                    "rag_engine needs RAG_ENGINE_CORPUS_ID (run scripts/provision_rag_engine.py and add it to .env)"
                )
            return super()._resolve_target_corpus(client, solicitation_filter, None)
        scope = solicitation_filter.strip()
        if scope.startswith("upl_"):
            check_workspace_id(scope)
            try:
                return super()._resolve_target_corpus(client, scope, None)
            except RuntimeError as exc:
                if "has no Vertex AI RAG Engine corpus" in str(exc):
                    raise RuntimeError(f"{exc}; run Level 2 upload ingestion first") from None
                raise
        if not _CORPUS_SOL_RE.match(scope):
            raise ValueError(f"invalid solicitation_filter for rag_engine: {solicitation_filter!r}")
        if not self.settings.rag_engine_corpus_id:
            raise RuntimeError("rag_engine needs RAG_ENGINE_CORPUS_ID in .env")
        return super()._resolve_target_corpus(client, scope, None)

    async def _retrieve(
        self,
        prepared: PreparedQuery | str,
        emitter: StageEmitter,
        *,
        solicitation_filter: str | None = None,
        rag_file_ids: Sequence[str] | None = None,
        top_k: int | None = None,
        vector_distance_threshold: float | None = None,
    ) -> tuple[tuple[RetrievedContextHit, ...], Any, tuple[str, ...], str]:
        text = prepared.prepared if isinstance(prepared, PreparedQuery) else prepared
        hits, corpus_id, file_ids, corpus_label = await super()._retrieve(
            text,
            emitter,
            solicitation_filter=solicitation_filter,
            rag_file_ids=rag_file_ids,
            top_k=self.settings.rag_engine_top_k if top_k is None else top_k,
            vector_distance_threshold=vector_distance_threshold,
        )
        if top_k is None:
            res = RagEngineResources(self.settings.gcp_project_id, self.settings.rag_engine_location, corpus_id)
            return hits, res, file_ids, corpus_label
        return hits, corpus_id, file_ids, corpus_label

    async def _synthesize_grounded(
        self,
        query: str,
        corpus_or_res: str | RagEngineResources,
        file_ids: tuple[str, ...],
        corpus_label: str,
        top_k_or_emitter: int | StageEmitter,
        spec: ModelSpecLike | None = None,
        emitter: StageEmitter | None = None,
    ) -> tuple[str, TokenUsage, str]:
        base_spec = spec_for_settings_model(self.settings, self.settings.gemini_fast_model)
        if emitter is None:
            corpus_id = corpus_or_res.corpus_id if isinstance(corpus_or_res, RagEngineResources) else str(corpus_or_res)
            eff_top_k = self.settings.rag_engine_top_k
            eff_spec: ModelSpecLike = self.synthesis_model
            eff_emitter: StageEmitter = top_k_or_emitter  # type: ignore[assignment]
        else:
            corpus_id = corpus_or_res.corpus_id if isinstance(corpus_or_res, RagEngineResources) else corpus_or_res
            eff_top_k = int(top_k_or_emitter)  # type: ignore[arg-type]
            eff_spec = spec or self.synthesis_model
            eff_emitter = emitter
        grounded_spec = SynthesisModelSpec(
            id=eff_spec.id,
            provider=eff_spec.provider,
            label=eff_spec.label or eff_spec.id,
            location=base_spec.location,
        )
        return await super()._synthesize_grounded(
            query, corpus_id, file_ids, corpus_label, eff_top_k, grounded_spec, eff_emitter
        )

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
        """query_prep -> :retrieveContexts -> (catalog LLM | VertexRagStore grounded Gemini); live/record only."""
        self.validate_query_inputs(query, solicitation_filter)
        if not self.settings.is_live:
            raise RuntimeError("RagEngine only runs in DEMO_MODE=live|record; replay is served by ReplayRAGEngine")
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
    "LAYOUT_SOURCE",
    "MODEL_INSTRUCTION",
    "RETRIEVE_SERVICE",
    "RagEngine",
    "RagEngineResponseError",
    "RetrievedContextHit",
    "SCORE_SEMANTICS",
    "TIER_PROFILE",
    "build_rag_client",
    "build_retrieve_body",
    "chunks_context",
    "hits_to_chunks",
    "parse_retrieve_response",
]
