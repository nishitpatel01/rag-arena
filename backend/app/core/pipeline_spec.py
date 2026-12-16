"""Canonical ``PipelineSpec`` (``IndexProfile`` + ``QuerySlots``), validator, presets, and dynamic descriptors.

Core constants, dataclasses, deterministic ``pipeline_id`` hashing, and stage resolution delegate to
``rag_composer.core.pipeline_spec``; this module enforces RAG Arena's procurement ``CANONICAL_AGENT_TOOLS``
ordering/policy, level presets, and SVG ``ArchitectureDescriptor`` diagram builder.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from rag_composer.core.pipeline_spec import (
    BACKING_LEVEL_BY_PROFILE,
    BQ_INDEX_PROFILES,
    BQ_RETRIEVAL_MODES,
    CONTEXT_ORDERS,
    GUARDRAIL_MODES,
    INDEX_PROFILES,
    MANAGED_INDEX_PROFILES,
    MAX_CANDIDATE_K_BY_PROFILE,
    PROFILE_LABELS,
    QUERY_TRANSFORMS,
    REASONING_MODES,
    RERANKERS,
    RETRIEVAL_MODES,
    SCANN_INDEX_PROFILES,
    SCANN_RETRIEVAL_MODES,
    TOP_K_RANGE,
    GuardrailMode,
    PipelineSpec as _SdkPipelineSpec,
    PipelineSpecError,
    QuerySlots as _SdkQuerySlots,
    _check_model_id_compatibility,
    _require_choice,
    active_query_stages,
    validate_pipeline_spec,
    validate_slot_id,
)

from app.core.architectures import (
    DOCAI_LOCATION_PLACEHOLDER,
    GCP_LOCATION_PLACEHOLDER,
    GENAI_LOCATION_PLACEHOLDER,
    JUDGE_LOCATION_PLACEHOLDER,
    JUDGE_SERVICE_PLACEHOLDER,
    MM_EMBED_SERVICE_PLACEHOLDER,
    MODEL_ARMOR_LOCATION_PLACEHOLDER,
    RAG_ENGINE_LOCATION_PLACEHOLDER,
    RAG_ENGINE_STORE_SERVICE_PLACEHOLDER,
    VAIS_LOCATION_PLACEHOLDER,
    VVS2_LOCATION_PLACEHOLDER,
    ArchEdge,
    ArchNode,
    ArchitectureDescriptor,
    get_architecture_descriptor,
)
from app.core.config import ALL_LEVEL_IDS, ArenaSettings
from app.core.models_catalog import (
    PROVIDER_VERTEX_GEMINI,
    RunModels,
)

CANONICAL_AGENT_TOOLS: tuple[str, ...] = (
    "search_procurement_corpus",
    "check_amendments",
    "calculate_contract_pricing",
    "verify_citations",
)
_CANONICAL_AGENT_TOOL_SET: frozenset[str] = frozenset(CANONICAL_AGENT_TOOLS)
_REQUIRED_AGENT_TOOLS: frozenset[str] = frozenset({"search_procurement_corpus"})
_TOOL_PROFILE_REQUIREMENTS: dict[str, frozenset[str]] = {"check_amendments": frozenset(BQ_INDEX_PROFILES)}
PRESET_LEVEL_IDS: tuple[str, ...] = ALL_LEVEL_IDS


def _canonicalize_agent_tools(raw_tools: Any, reasoning_mode: str) -> tuple[str, ...]:
    if raw_tools is None:
        items: list[Any] = []
    elif isinstance(raw_tools, (list, tuple)):
        items = list(raw_tools)
    else:
        raise PipelineSpecError("Field 'agent_tools' must be a list or tuple of tool name strings")
    if reasoning_mode == "single_pass":
        if items:
            raise PipelineSpecError("agent_tools must be empty when reasoning_mode is 'single_pass'")
        return ()
    if len(items) > len(CANONICAL_AGENT_TOOLS) or not items:
        raise PipelineSpecError(
            f"reasoning_mode 'adk_agent' requires 1..{len(CANONICAL_AGENT_TOOLS)} agent_tools"
        )
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str) or item not in _CANONICAL_AGENT_TOOL_SET:
            raise PipelineSpecError(f"Unknown agent tool {item!r}; allowed: {list(CANONICAL_AGENT_TOOLS)}")
        if item in seen:
            raise PipelineSpecError(f"Duplicate agent tool {item!r}")
        seen.add(item)
    if "search_procurement_corpus" not in seen:
        raise PipelineSpecError("reasoning_mode 'adk_agent' requires 'search_procurement_corpus' in agent_tools")
    return tuple(tool for tool in CANONICAL_AGENT_TOOLS if tool in seen)


@dataclass(frozen=True)
class QuerySlots(_SdkQuerySlots):
    """Composable query-time slots enforcing RAG Arena's canonical agent tool ordering & allow-list."""

    def __post_init__(self) -> None:
        super().__post_init__()
        canonical = _canonicalize_agent_tools(self.agent_tools, self.reasoning_mode)
        if self.agent_tools != canonical:
            object.__setattr__(self, "agent_tools", canonical)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, allowed_agent_tools: frozenset[str] | None = None) -> "QuerySlots":
        base = _SdkQuerySlots.from_dict(
            data,
            allowed_agent_tools=_CANONICAL_AGENT_TOOL_SET if allowed_agent_tools is None else allowed_agent_tools,
        )
        return cls(
            query_transform=base.query_transform,
            retrieval_mode=base.retrieval_mode,
            candidate_k=base.candidate_k,
            top_k=base.top_k,
            reranker=base.reranker,
            context_order=base.context_order,
            reasoning_mode=base.reasoning_mode,
            agent_tools=base.agent_tools,
        )


@dataclass(frozen=True)
class PipelineSpec(_SdkPipelineSpec):
    """Validated, immutable RAG pipeline configuration with RAG Arena preset helpers."""

    def __post_init__(self) -> None:
        if not isinstance(self.slots, QuerySlots):
            raise PipelineSpecError("Field 'slots' must be a QuerySlots instance")
        super().__post_init__()
        validate_pipeline_spec(
            self,
            allowed_agent_tools=_CANONICAL_AGENT_TOOL_SET,
            required_agent_tools=_REQUIRED_AGENT_TOOLS,
            tool_profile_requirements=_TOOL_PROFILE_REQUIREMENTS,
        )

    def preset_level_id(self, settings: ArenaSettings | None = None) -> str | None:
        """Return the matching ``ALL_LEVEL_IDS`` preset id when structural slots match 1:1, else ``None``."""
        if self.guardrail != "none":
            return None
        cfg = settings or ArenaSettings()
        for level_id in PRESET_LEVEL_IDS:
            preset = preset_spec(level_id, cfg)
            if self.index_profile == preset.index_profile and self.slots == preset.slots:
                return level_id
        return None

    def summary_label(self, settings: ArenaSettings | None = None) -> str:
        """Concise human-readable recipe label for UI headers, rails, and scoreboards."""
        if self.label:
            return self.label
        preset_id = self.preset_level_id(settings)
        if preset_id:
            return f"Preset · {preset_id}"
        return super().summary_label()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, allowed_agent_tools: frozenset[str] | None = None) -> "PipelineSpec":
        if not isinstance(data, Mapping):
            raise PipelineSpecError("PipelineSpec payload must be a JSON object")
        profile = _require_choice(data.get("index_profile"), INDEX_PROFILES, "index_profile")
        raw_slots = data.get("slots")
        slots = QuerySlots.from_dict(raw_slots, allowed_agent_tools=allowed_agent_tools)  # type: ignore[arg-type]
        raw_guard = data.get("guardrail")
        slot_guard = raw_slots.get("guardrail") if isinstance(raw_slots, Mapping) else None
        if raw_guard is not None and slot_guard is not None and raw_guard != slot_guard:
            raise PipelineSpecError(f"Conflicting guardrail values {raw_guard!r} vs {slot_guard!r}")
        eff_guard = raw_guard if raw_guard is not None else (slot_guard if slot_guard is not None else "none")
        guardrail = _require_choice(eff_guard, GUARDRAIL_MODES, "guardrail")
        return cls(
            index_profile=profile,
            slots=slots,
            synthesis_model=data.get("synthesis_model"),
            judge_model=data.get("judge_model"),
            label=str(data.get("label") or ""),
            guardrail=guardrail,  # type: ignore[arg-type]
        )


def validate_pipeline_models(spec: PipelineSpec, run_models: RunModels) -> None:
    """Validate resolved ``RunModels`` against ``spec`` invariants; raise ``PipelineSpecError`` on conflict."""
    _check_model_id_compatibility(spec, run_models.synthesis.id, run_models.judge.id)
    if spec.slots.reasoning_mode == "adk_agent" and run_models.synthesis.provider != PROVIDER_VERTEX_GEMINI:
        raise PipelineSpecError(
            f"reasoning_mode 'adk_agent' requires a '{PROVIDER_VERTEX_GEMINI}' synthesis model "
            f"(got '{run_models.synthesis.id}' with provider '{run_models.synthesis.provider}')"
        )


def preset_spec(level_id: str, settings: ArenaSettings | None = None) -> PipelineSpec:
    """Return the canonical ``PipelineSpec`` corresponding to one of ``ALL_LEVEL_IDS``."""
    cfg = settings or ArenaSettings()
    if level_id == "level1_naive":
        return PipelineSpec("naive", QuerySlots("none", "vector_cosine", 5, 5, "none", "score_order", "single_pass"))
    if level_id == "level2_hybrid":
        return PipelineSpec(
            "hybrid",
            QuerySlots(
                "acronym", "hybrid_rrf", cfg.hybrid_candidate_k, cfg.rerank_top_n,
                "vertex_ranking_api", "score_order", "single_pass",
            ),
        )
    if level_id == "level3_multimodal":
        return PipelineSpec(
            "multimodal",
            QuerySlots(
                "acronym_plus_intent", "hybrid_rrf", cfg.hybrid_candidate_k, cfg.rerank_top_n,
                "vertex_ranking_api", "authority_amendment_first", "single_pass",
            ),
        )
    if level_id == "level4_agentic":
        return PipelineSpec(
            "multimodal",
            QuerySlots(
                "acronym_plus_intent", "hybrid_rrf", cfg.hybrid_candidate_k, cfg.rerank_top_n,
                "vertex_ranking_api", "authority_amendment_first", "adk_agent", CANONICAL_AGENT_TOOLS,
            ),
        )
    if level_id == "managed_vertex":
        return PipelineSpec(
            "vertex_ai_search",
            QuerySlots(
                "acronym", "managed_retrieval", cfg.vais_page_size, cfg.vais_summary_result_count,
                "none", "score_order", "single_pass",
            ),
        )
    if level_id == "rag_engine":
        return PipelineSpec(
            "rag_engine",
            QuerySlots(
                "acronym", "managed_retrieval", cfg.rag_engine_top_k, cfg.rag_engine_top_k,
                "none", "score_order", "single_pass",
            ),
        )
    if level_id == "cloudsql_pgvector":
        return PipelineSpec(
            "cloudsql_pgvector",
            QuerySlots(
                "acronym", "hybrid_rrf", cfg.cloudsql_candidate_k, cfg.rerank_top_n,
                "vertex_ranking_api", "score_order", "single_pass",
            ),
        )
    if level_id == "alloydb_scann":
        return PipelineSpec(
            "alloydb_scann",
            QuerySlots(
                "acronym", "hybrid_rrf", cfg.alloydb_candidate_k, cfg.rerank_top_n,
                "vertex_ranking_api", "score_order", "single_pass",
            ),
        )
    if level_id == "vertex_vector_v2":
        return PipelineSpec(
            "vertex_vector_v2",
            QuerySlots(
                "acronym", "hybrid_rrf", cfg.vvs2_top_k, cfg.rerank_top_n,
                "vertex_ranking_api", "score_order", "single_pass",
            ),
        )
    if level_id == "bigquery_graphrag":
        return PipelineSpec(
            "bigquery_graphrag",
            QuerySlots(
                "acronym_plus_intent", "hybrid_rrf", cfg.hybrid_candidate_k, cfg.rerank_top_n,
                "vertex_ranking_api", "authority_amendment_first", "single_pass",
            ),
        )
    raise PipelineSpecError(f"Unknown preset level_id {level_id!r}; expected one of {list(PRESET_LEVEL_IDS)}")


def list_preset_specs(settings: ArenaSettings | None = None) -> tuple[tuple[str, PipelineSpec], ...]:
    """Return ``(level_id, PipelineSpec)`` pairs in delivery order."""
    cfg = settings or ArenaSettings()
    return tuple((lid, preset_spec(lid, cfg)) for lid in PRESET_LEVEL_IDS)


# --------------------------------------------------------------------------- dynamic ArchitectureDescriptor builder


def _user_node(transform: str) -> ArchNode:
    labels = {
        "none": ("User question", "Browser"),
        "acronym": ("User question + acronym expansion", "Engine (local)"),
        "acronym_plus_intent": ("User question + element intent", "Engine (local)"),
    }
    label, service = labels[transform]
    return ArchNode("user", label, service, "actor", 0, 1, ("query_prep",), code_ref="app.engines.composable:ComposableRAGEngine")


def _bq_service_label(spec: PipelineSpec) -> str:
    mode = spec.slots.retrieval_mode
    k = spec.slots.candidate_k
    if mode == "vector_cosine":
        return f"BigQuery VECTOR_SEARCH (top-{k})"
    if mode == "lexical_bm25":
        return f"BigQuery SEARCH() + lexical rank (top-{k})"
    return f"BigQuery VECTOR_SEARCH + SEARCH() → RRF (top-{k})"


def _single_pass_retrieval(spec: PipelineSpec) -> tuple[list[ArchNode], list[ArchEdge], str]:
    nodes: list[ArchNode] = []
    edges: list[ArchEdge] = []
    if spec.index_profile in BQ_INDEX_PROFILES:
        bq_tier = "multimodal" if spec.index_profile == "bigquery_graphrag" else spec.index_profile
        bq = ArchNode(
            "bq", f"document_chunks (tier {bq_tier})", _bq_service_label(spec),
            "store", 2, 0 if spec.index_profile == "bigquery_graphrag" else 1, ("retrieve",), region=GCP_LOCATION_PLACEHOLDER,
        )
        if spec.slots.retrieval_mode in ("vector_cosine", "hybrid_rrf"):
            emb_svc = MM_EMBED_SERVICE_PLACEHOLDER if bq_tier == "multimodal" else "Vertex AI · gemini-embedding-2"
            embed = ArchNode("embed", "Query embedding", emb_svc, "model", 1, 0, ("embed_query",), region=GENAI_LOCATION_PLACEHOLDER)
            nodes.append(embed)
            edges.extend([ArchEdge("user", "embed", "prepared query"), ArchEdge("embed", "bq", "3072-d vector")])
        if spec.slots.retrieval_mode in ("lexical_bm25", "hybrid_rrf"):
            edges.append(ArchEdge("user", "bq", "lexical terms"))
        nodes.append(bq)
        if spec.index_profile == "bigquery_graphrag":
            graph = ArchNode(
                "graph", "BigQuery Property Graph (GQL)", "GRAPH_TABLE · AMENDS_SECTION & SUPERSEDES_DOC",
                "store", 2, 2, ("graph_expand",), region=GCP_LOCATION_PLACEHOLDER,
            )
            nodes.append(graph)
            edges.append(ArchEdge("bq", "graph", "seed docs + sections"))
            return nodes, edges, "graph"
        return nodes, edges, "bq"
    if spec.index_profile == "cloudsql_pgvector":
        dense = spec.slots.retrieval_mode == "vector_cosine"
        embed = ArchNode("embed", "Query embedding", "Vertex AI · gemini-embedding-2", "model", 1, 0, ("embed_query",), region=GENAI_LOCATION_PLACEHOLDER)
        cloudsql = ArchNode(
            "cloudsql", "Cloud SQL PG16 + pgvector",
            (
                f"pgvector HNSW cosine dense-only (top-{spec.slots.candidate_k})"
                if dense
                else f"pgvector HNSW + GIN FTS → RRF (top-{spec.slots.candidate_k})"
            ),
            "store", 2, 1, ("retrieve",), region=GCP_LOCATION_PLACEHOLDER,
        )
        nodes.extend([embed, cloudsql])
        edges.extend([ArchEdge("user", "embed", "prepared query"), ArchEdge("embed", "cloudsql", "3072-d halfvec")])
        if not dense:
            edges.append(ArchEdge("user", "cloudsql", "websearch tsquery"))
        return nodes, edges, "cloudsql"
    if spec.index_profile == "alloydb_scann":
        dense = spec.slots.retrieval_mode == "vector_cosine"
        embed = ArchNode("embed", "Query embedding", "Vertex AI · gemini-embedding-2", "model", 1, 0, ("embed_query",), region=GENAI_LOCATION_PLACEHOLDER)
        alloydb = ArchNode(
            "alloydb", "AlloyDB PostgreSQL + ScaNN",
            (
                f"alloydb_scann cosine dense-only (top-{spec.slots.candidate_k})"
                if dense
                else f"alloydb_scann cosine + GIN FTS → RRF (top-{spec.slots.candidate_k})"
            ),
            "store", 2, 1, ("retrieve",), region=GCP_LOCATION_PLACEHOLDER,
        )
        nodes.extend([embed, alloydb])
        edges.extend([ArchEdge("user", "embed", "prepared query"), ArchEdge("embed", "alloydb", "3072-d vector")])
        if not dense:
            edges.append(ArchEdge("user", "alloydb", "websearch tsquery"))
        return nodes, edges, "alloydb"
    if spec.index_profile == "vertex_vector_v2":
        dense = spec.slots.retrieval_mode == "vector_cosine"
        embed = ArchNode("embed", "Query embedding", "Vertex AI · gemini-embedding-2", "model", 1, 0, ("embed_query",), region=GENAI_LOCATION_PLACEHOLDER)
        vvs2 = ArchNode(
            "vvs2", "Vector Search 2.0 Collection",
            (
                f"dataObjects:batchSearch · Dense ScaNN (top-{spec.slots.candidate_k})"
                if dense
                else f"dataObjects:batchSearch · ScaNN + Sparse RRF (top-{spec.slots.candidate_k})"
            ),
            "store", 2, 1, ("retrieve",), region=VVS2_LOCATION_PLACEHOLDER,
        )
        nodes.extend([embed, vvs2])
        edges.extend([ArchEdge("user", "embed", "prepared query"), ArchEdge("embed", "vvs2", "3072-d vector")])
        if not dense:
            edges.append(ArchEdge("user", "vvs2", "CRC32 sparse tokens"))
        return nodes, edges, "vvs2"
    if spec.index_profile == "vertex_ai_search":
        search = ArchNode("search", "Search app", "Vertex AI Search · :search", "api", 1, 1, ("retrieve",), region=VAIS_LOCATION_PLACEHOLDER)
        ds = ArchNode("ds", "Data store", "Vertex AI Search data store", "store", 2, 0, ("retrieve",), region=VAIS_LOCATION_PLACEHOLDER)
        nodes.extend([search, ds])
        edges.extend([ArchEdge("user", "search", "prepared query"), ArchEdge("search", "ds", "query"), ArchEdge("ds", "search", "extractive segments")])
        return nodes, edges, "search"
    retrieve = ArchNode("retrieve", "RetrieveContexts API", "Vertex AI RAG Engine · :retrieveContexts", "api", 1, 1, ("retrieve",), region=RAG_ENGINE_LOCATION_PLACEHOLDER)
    corpus = ArchNode("rag_corpus", "RagCorpus", RAG_ENGINE_STORE_SERVICE_PLACEHOLDER, "store", 2, 0, ("retrieve",), region=RAG_ENGINE_LOCATION_PLACEHOLDER)
    nodes.extend([retrieve, corpus])
    edges.extend([ArchEdge("user", "retrieve", "prepared query"), ArchEdge("retrieve", "rag_corpus", f"KNN (top-{spec.slots.candidate_k})"), ArchEdge("rag_corpus", "retrieve", "chunks + pageSpan")])
    return nodes, edges, "retrieve"


def _model_armor_node(col: int, row: int) -> ArchNode:
    return ArchNode(
        "model_armor",
        "Model Armor",
        "Google Cloud Model Armor · v1",
        "api",
        col,
        row,
        ("guardrail_in", "guardrail_out"),
        region=MODEL_ARMOR_LOCATION_PLACEHOLDER,
        code_ref="app.core.model_armor:ModelArmorClient",
    )


def _agent_nodes_and_edges(spec: PipelineSpec) -> tuple[tuple[ArchNode, ...], tuple[ArchEdge, ...]]:
    turn = ("agent_turn",)
    tools = set(spec.slots.agent_tools)
    armored = spec.guardrail == "model_armor"
    shift = 1 if armored else 0
    user = _user_node(spec.slots.query_transform)
    agent = ArchNode("agent", "ADK LlmAgent loop", "Google ADK InMemoryRunner · Vertex AI Gemini", "agent", 1 + shift, 1, turn, region=GENAI_LOCATION_PLACEHOLDER)
    nodes: list[ArchNode] = [user]
    edges: list[ArchEdge] = []
    if armored:
        nodes.append(_model_armor_node(1, 1))
        edges.extend([ArchEdge("user", "model_armor", "prompt"), ArchEdge("model_armor", "agent", "sanitized")])
    else:
        edges.append(ArchEdge("user", "agent", "prepared query"))
    nodes.append(agent)

    store_tools = ("search_procurement_corpus",) + (("check_amendments",) if "check_amendments" in tools else ())
    tool_search = ArchNode("tool_search", "search_procurement_corpus", f"{spec.index_profile} · {spec.slots.retrieval_mode}", "process", 2 + shift, 0, turn, tool_names=("search_procurement_corpus",))
    if spec.index_profile in BQ_INDEX_PROFILES:
        bq_tier = "multimodal" if spec.index_profile == "bigquery_graphrag" else spec.index_profile
        store_svc = (
            f"{_bq_service_label(spec)} + Property Graph GQL"
            if spec.index_profile == "bigquery_graphrag"
            else _bq_service_label(spec)
        )
        store_node = ArchNode("bq", f"document_chunks (tier {bq_tier})", store_svc, "store", 3 + shift, 1, turn, region=GCP_LOCATION_PLACEHOLDER, tool_names=store_tools)
    elif spec.index_profile == "cloudsql_pgvector":
        store_node = ArchNode("cloudsql", "Cloud SQL PG16 + pgvector", f"pgvector HNSW ({spec.slots.retrieval_mode})", "store", 3 + shift, 1, turn, region=GCP_LOCATION_PLACEHOLDER, tool_names=("search_procurement_corpus",))
    elif spec.index_profile == "alloydb_scann":
        store_node = ArchNode("alloydb", "AlloyDB PostgreSQL + ScaNN", f"alloydb_scann ({spec.slots.retrieval_mode})", "store", 3 + shift, 1, turn, region=GCP_LOCATION_PLACEHOLDER, tool_names=("search_procurement_corpus",))
    elif spec.index_profile == "vertex_vector_v2":
        store_node = ArchNode("vvs2", "Vector Search 2.0 Collection", f"VVS2 ScaNN ({spec.slots.retrieval_mode})", "store", 3 + shift, 1, turn, region=VVS2_LOCATION_PLACEHOLDER, tool_names=("search_procurement_corpus",))
    elif spec.index_profile == "vertex_ai_search":
        store_node = ArchNode("search", "Vertex AI Search", "Discovery Engine · :search", "api", 3 + shift, 1, turn, region=VAIS_LOCATION_PLACEHOLDER, tool_names=("search_procurement_corpus",))
    else:
        store_node = ArchNode("rag_corpus", "Vertex AI RAG Engine", RAG_ENGINE_STORE_SERVICE_PLACEHOLDER, "store", 3 + shift, 1, turn, region=RAG_ENGINE_LOCATION_PLACEHOLDER, tool_names=("search_procurement_corpus",))

    store_id = store_node.id
    nodes.extend([tool_search, store_node])
    edges.extend([ArchEdge("agent", "tool_search", "tool call"), ArchEdge("tool_search", "agent", "chunks")])

    if spec.index_profile in BQ_INDEX_PROFILES or spec.index_profile in SCANN_INDEX_PROFILES:
        if spec.slots.retrieval_mode in ("vector_cosine", "hybrid_rrf"):
            emb_svc = MM_EMBED_SERVICE_PLACEHOLDER if spec.index_profile in ("multimodal", "bigquery_graphrag") else "Vertex AI · gemini-embedding-2"
            nodes.append(ArchNode("embed", "Query embedding", emb_svc, "model", 3 + shift, 0, turn, region=GENAI_LOCATION_PLACEHOLDER, tool_names=("search_procurement_corpus",)))
            edges.extend([ArchEdge("tool_search", "embed", "query"), ArchEdge("embed", store_id, "3072-d vector")])
        else:
            edges.append(ArchEdge("tool_search", store_id, "lexical terms"))
    else:
        edges.append(ArchEdge("tool_search", store_id, "managed query"))

    if spec.slots.reranker == "vertex_ranking_api":
        nodes.append(ArchNode("rank", "Semantic rerank", "Discovery Engine Ranking API", "api", 4 + shift, 0, turn, region="global", tool_names=("search_procurement_corpus",)))
        edges.extend([ArchEdge(store_id, "rank", f"candidates (≤ {spec.slots.candidate_k})"), ArchEdge("rank", "tool_search", f"top-{spec.slots.top_k} chunks")])
    else:
        edges.append(ArchEdge(store_id, "tool_search", f"top-{spec.slots.top_k} chunks"))

    if "check_amendments" in tools:
        nodes.append(ArchNode("tool_amend", "check_amendments", "BigQuery Property Graph / SQL amendment lookup", "process", 2 + shift, 1, turn, tool_names=("check_amendments",)))
        edges.extend([ArchEdge("agent", "tool_amend", "tool call"), ArchEdge("tool_amend", store_id, "@section_id"), ArchEdge("tool_amend", "agent", "superseding text")])
    if "calculate_contract_pricing" in tools:
        nodes.append(ArchNode("tool_calc", "calculate_contract_pricing", "Local AST-validated arithmetic", "process", 2 + shift, 2, turn, tool_names=("calculate_contract_pricing",)))
        edges.extend([ArchEdge("agent", "tool_calc", "tool call"), ArchEdge("tool_calc", "agent", "value")])
    if "verify_citations" in tools:
        nodes.append(ArchNode("tool_verify", "verify_citations", "Local claim ↔ cited-chunk check", "process", 2 + shift, 3, turn, tool_names=("verify_citations",)))
        edges.extend([ArchEdge("agent", "tool_verify", "tool call"), ArchEdge("tool_verify", "agent", "unsupported claims")])

    final = ArchNode("llm", "Final response (ADK)", "Google ADK · final model turn", "model", 4 + shift, 2, ("synthesize",), region=GENAI_LOCATION_PLACEHOLDER)
    judge = ArchNode("judge", "LLM-as-a-judge", JUDGE_SERVICE_PLACEHOLDER, "model", 5 + shift, 2, ("evaluate",), region=JUDGE_LOCATION_PLACEHOLDER)
    nodes.extend([final, judge])
    edges.append(ArchEdge("agent", "llm", "final turn"))
    if armored:
        edges.append(ArchEdge("llm", "model_armor", "screen output"))
    edges.append(ArchEdge("llm", "judge", "answer + tool chunks"))
    return tuple(nodes), tuple(edges)


def descriptor_for_pipeline(spec: PipelineSpec, settings: ArenaSettings | None = None) -> ArchitectureDescriptor:
    """Return the exact preset ``ArchitectureDescriptor`` when matching a preset, else build a live slot diagram."""
    cfg = settings or ArenaSettings()
    preset_id = spec.preset_level_id(cfg)
    if preset_id is not None:
        return get_architecture_descriptor(preset_id, cfg)

    backing_raw = get_architecture_descriptor(spec.backing_level_id)
    if spec.slots.reasoning_mode == "adk_agent":
        q_nodes, q_edges = _agent_nodes_and_edges(spec)
    else:
        user = _user_node(spec.slots.query_transform)
        ret_nodes, ret_edges, ret_out = _single_pass_retrieval(spec)
        nodes_acc: list[ArchNode] = [user, *ret_nodes]
        edges_acc: list[ArchEdge] = list(ret_edges)
        pre_llm = ret_out
        if spec.slots.reranker == "vertex_ranking_api":
            nodes_acc.append(ArchNode("rank", "Semantic rerank", "Discovery Engine Ranking API", "api", 3, 1, ("rerank",), region="global"))
            edges_acc.append(ArchEdge(ret_out, "rank", f"candidates (≤ {spec.slots.candidate_k})"))
            pre_llm = "rank"
        llm_label = "Authority-headed synthesis" if spec.slots.context_order == "authority_amendment_first" else "Answer synthesis"
        ctx_edge = f"top-{spec.slots.top_k} · amendments first" if spec.slots.context_order == "authority_amendment_first" else f"top-{spec.slots.top_k} chunks"
        if spec.guardrail == "model_armor":
            nodes_acc.append(_model_armor_node(4, 1))
            llm = ArchNode("llm", llm_label, f"Vertex AI · {cfg.gemini_fast_model}", "model", 5, 1, ("synthesize",), region=GENAI_LOCATION_PLACEHOLDER)
            judge = ArchNode("judge", "LLM-as-a-judge", JUDGE_SERVICE_PLACEHOLDER, "model", 6, 1, ("evaluate",), region=JUDGE_LOCATION_PLACEHOLDER)
            nodes_acc.extend([llm, judge])
            edges_acc.extend([
                ArchEdge(pre_llm, "model_armor", ctx_edge),
                ArchEdge("model_armor", "llm", "sanitized input"),
                ArchEdge("llm", "model_armor", "screen output"),
                ArchEdge("llm", "judge", "answer + context"),
            ])
        else:
            llm = ArchNode("llm", llm_label, f"Vertex AI · {cfg.gemini_fast_model}", "model", 4, 1, ("synthesize",), region=GENAI_LOCATION_PLACEHOLDER)
            judge = ArchNode("judge", "LLM-as-a-judge", JUDGE_SERVICE_PLACEHOLDER, "model", 5, 1, ("evaluate",), region=JUDGE_LOCATION_PLACEHOLDER)
            nodes_acc.extend([llm, judge])
            edges_acc.extend([ArchEdge(pre_llm, "llm", ctx_edge), ArchEdge("llm", "judge", "answer + context")])
        q_nodes, q_edges = tuple(nodes_acc), tuple(edges_acc)

    raw_desc = ArchitectureDescriptor(
        level_id=spec.pipeline_id,
        nodes=q_nodes,
        edges=q_edges,
        ingest_nodes=backing_raw.ingest_nodes,
        ingest_edges=backing_raw.ingest_edges,
    )
    return raw_desc.resolved(cfg)


__all__ = [
    "BACKING_LEVEL_BY_PROFILE",
    "BQ_INDEX_PROFILES",
    "BQ_RETRIEVAL_MODES",
    "CANONICAL_AGENT_TOOLS",
    "CONTEXT_ORDERS",
    "GUARDRAIL_MODES",
    "GuardrailMode",
    "INDEX_PROFILES",
    "MANAGED_INDEX_PROFILES",
    "MAX_CANDIDATE_K_BY_PROFILE",
    "PRESET_LEVEL_IDS",
    "PROFILE_LABELS",
    "QUERY_TRANSFORMS",
    "REASONING_MODES",
    "RERANKERS",
    "RETRIEVAL_MODES",
    "SCANN_INDEX_PROFILES",
    "SCANN_RETRIEVAL_MODES",
    "TOP_K_RANGE",
    "PipelineSpec",
    "PipelineSpecError",
    "QuerySlots",
    "active_query_stages",
    "descriptor_for_pipeline",
    "list_preset_specs",
    "preset_spec",
    "validate_pipeline_models",
    "validate_slot_id",
]
