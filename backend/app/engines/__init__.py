"""Engine registry gated by ``ENABLED_LEVELS`` (spec P4). Parked engines live under ``engines/parked`` and are
never registered. In ``DEMO_MODE=replay`` every enabled level is served by a ``ReplayRAGEngine`` that mirrors
the live engine's metadata (label, stages, tier) and plays back recordings without importing any live engine SDKs."""

from __future__ import annotations

from dataclasses import dataclass
import importlib
from typing import TYPE_CHECKING, Any

from app.core.architectures import get_architecture_descriptor, ingest_stages_for
from app.core.config import ALL_LEVEL_IDS, ArenaSettings, get_settings
from app.core.models_catalog import RunModels
from app.engines.base import BaseRAGEngine
from app.engines.replay_engine import ReplayRAGEngine

if TYPE_CHECKING:
    from app.engines.alloydb_scann import AlloyDBScaNNEngine
    from app.engines.bigquery_graphrag import BigQueryGraphRAGEngine
    from app.engines.cloudsql_pgvector import CloudSQLPgVectorEngine
    from app.engines.level1_naive import Level1NaiveEngine, build_vector_search_sql
    from app.engines.level2_hybrid import Level2HybridEngine, expand_procurement_acronyms, prepare_query
    from app.engines.level3_multimodal import (
        Level3MultimodalEngine,
        format_chunk_with_authority_header,
    )
    from app.engines.level4_agentic import Level4AgenticEngine
    from app.engines.managed_vertex import ManagedVertexSearchEngine
    from app.engines.rag_engine import RagEngine
    from app.engines.vertex_vector_v2 import VertexVectorSearchV2Engine

    ENGINE_CLASSES: tuple[type[BaseRAGEngine], ...]


@dataclass(frozen=True)
class EngineMeta:
    """Lightweight static metadata for one registered RAG engine (no SDK imports at startup)."""

    engine_id: str
    engine_label: str
    stages: tuple[str, ...]
    tier_profile: str
    import_target: tuple[str, str]  # (module_path, class_name)

    @property
    def module_path(self) -> str:
        return self.import_target[0]

    @property
    def class_name(self) -> str:
        return self.import_target[1]


# Canonical Order A registry matching ``config.ALL_LEVEL_IDS`` verbatim.
# Metadata parity against the live engine classes is enforced by ``test_phase1_lazy_imports.py``.
_ENGINE_META: dict[str, EngineMeta] = {
    "managed_vertex": EngineMeta(
        engine_id="managed_vertex",
        engine_label="Level 1: Managed Vertex AI Search",
        stages=("query_prep", "retrieve", "synthesize", "evaluate"),
        tier_profile="vertex_ai_search",
        import_target=("app.engines.managed_vertex", "ManagedVertexSearchEngine"),
    ),
    "rag_engine": EngineMeta(
        engine_id="rag_engine",
        engine_label="Level 2: Managed Vertex AI RAG Engine",
        stages=("query_prep", "retrieve", "synthesize", "evaluate"),
        tier_profile="rag_engine",
        import_target=("app.engines.rag_engine", "RagEngine"),
    ),
    "level1_naive": EngineMeta(
        engine_id="level1_naive",
        engine_label="Level 3: Naive Vector RAG (BigQuery)",
        stages=("query_prep", "embed_query", "retrieve", "synthesize", "evaluate"),
        tier_profile="naive",
        import_target=("app.engines.level1_naive", "Level1NaiveEngine"),
    ),
    "level2_hybrid": EngineMeta(
        engine_id="level2_hybrid",
        engine_label="Level 4: BigQuery Hybrid + Reranker",
        stages=("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate"),
        tier_profile="hybrid",
        import_target=("app.engines.level2_hybrid", "Level2HybridEngine"),
    ),
    "cloudsql_pgvector": EngineMeta(
        engine_id="cloudsql_pgvector",
        engine_label="Level 5: Cloud SQL PostgreSQL + pgvector",
        stages=("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate"),
        tier_profile="cloudsql_pgvector",
        import_target=("app.engines.cloudsql_pgvector", "CloudSQLPgVectorEngine"),
    ),
    "alloydb_scann": EngineMeta(
        engine_id="alloydb_scann",
        engine_label="Level 6: AlloyDB PostgreSQL + ScaNN",
        stages=("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate"),
        tier_profile="alloydb_scann",
        import_target=("app.engines.alloydb_scann", "AlloyDBScaNNEngine"),
    ),
    "vertex_vector_v2": EngineMeta(
        engine_id="vertex_vector_v2",
        engine_label="Level 7: Vertex AI Vector Search 2.0",
        stages=("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate"),
        tier_profile="vertex_vector_v2",
        import_target=("app.engines.vertex_vector_v2", "VertexVectorSearchV2Engine"),
    ),
    "level3_multimodal": EngineMeta(
        engine_id="level3_multimodal",
        engine_label="Level 8: Layout-Aware Multimodal RAG",
        stages=("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate"),
        tier_profile="multimodal",
        import_target=("app.engines.level3_multimodal", "Level3MultimodalEngine"),
    ),
    "bigquery_graphrag": EngineMeta(
        engine_id="bigquery_graphrag",
        engine_label="Level 9: BigQuery GraphRAG (Property Graph · GQL)",
        stages=("query_prep", "embed_query", "retrieve", "graph_expand", "rerank", "synthesize", "evaluate"),
        tier_profile="multimodal",
        import_target=("app.engines.bigquery_graphrag", "BigQueryGraphRAGEngine"),
    ),
    "level4_agentic": EngineMeta(
        engine_id="level4_agentic",
        engine_label="Level 10: Agentic RAG (Google ADK)",
        stages=("query_prep", "agent_turn", "synthesize", "evaluate"),
        tier_profile="multimodal",
        import_target=("app.engines.level4_agentic", "Level4AgenticEngine"),
    ),
}

if tuple(_ENGINE_META) != ALL_LEVEL_IDS:
    raise RuntimeError(f"_ENGINE_META {tuple(_ENGINE_META)} must match config.ALL_LEVEL_IDS {ALL_LEVEL_IDS}")

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    **{meta.class_name: meta.import_target for meta in _ENGINE_META.values()},
    "build_vector_search_sql": ("app.engines.level1_naive", "build_vector_search_sql"),
    "expand_procurement_acronyms": ("app.engines.level2_hybrid", "expand_procurement_acronyms"),
    "format_chunk_with_authority_header": ("app.engines.level3_multimodal", "format_chunk_with_authority_header"),
    "prepare_query": ("app.engines.level2_hybrid", "prepare_query"),
}


def _load_engine_class(level_id: str) -> type[BaseRAGEngine]:
    meta = _ENGINE_META[level_id]
    mod = importlib.import_module(meta.module_path)
    return getattr(mod, meta.class_name)


def _resolve(settings: ArenaSettings | None) -> ArenaSettings:
    resolved = get_settings() if settings is None else settings
    if not isinstance(resolved, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance or None")
    return resolved


def build_engine(level_id: str, settings: ArenaSettings, models: RunModels | None = None) -> BaseRAGEngine:
    """Instantiate the engine for ``level_id`` for one run: live class in live/record, a replay player in replay.

    ``models`` is the run's (synthesis, judge) selection. Levels 1–3 and 5 synthesize with ``models.synthesis``;
    Level 4 runs its ADK agent on ``models.synthesis`` (Gemini only — a Claude selection raises ``ValueError`` → HTTP
    400); replay plays the recording of exactly that pair. A model restricted to other levels (the pseudo model
    ``vertex-ai-search-summary`` is ``managed_vertex`` only) raises ``ModelSelectionError`` → HTTP 400, in every mode.
    """
    if level_id not in _ENGINE_META:
        raise KeyError(f"Unknown level '{level_id}'")
    if models is not None and not isinstance(models, RunModels):
        raise TypeError("models must be a RunModels or None")
    if models is not None:
        models.synthesis.check_level(level_id)
    meta = _ENGINE_META[level_id]
    if settings.demo_mode == "replay":
        return ReplayRAGEngine(
            engine_id=meta.engine_id,
            engine_label=meta.engine_label,
            stages=meta.stages,
            tier_profile=meta.tier_profile,
            settings=settings,
            models=models,
        )
    cls = _load_engine_class(level_id)
    return cls(settings=settings, synthesis_model=models.synthesis if models else None)


def get_engine_registry(
    settings: ArenaSettings | None = None, models: RunModels | None = None, level_ids: tuple[str, ...] | None = None
) -> dict[str, BaseRAGEngine]:
    """Engines keyed by id, restricted to ``settings.enabled_levels`` in delivery order (built for one run).

    ``level_ids`` (optional) further restricts the build to the levels a request actually selected, so a model that
    one level rejects (e.g. Claude on Level 4, the Vertex AI Search summary outside Level 5) does not fail a run that
    never touches that level."""
    resolved = _resolve(settings)
    wanted = resolved.enabled_levels if level_ids is None else tuple(level_ids)
    return {
        level_id: build_engine(level_id, resolved, models)
        for level_id in ALL_LEVEL_IDS
        if level_id in resolved.enabled_levels and level_id in wanted
    }


def engine_labels() -> dict[str, str]:
    """``{level_id: engine_label}`` for all registered levels (static metadata; no settings, clients, or SDK imports)."""
    return {level_id: _ENGINE_META[level_id].engine_label for level_id in ALL_LEVEL_IDS}


def list_levels(settings: ArenaSettings | None = None) -> list[dict[str, Any]]:
    """Metadata for all registered levels (``GET /api/v1/levels``): enabled flag, stages, architecture descriptor."""
    resolved = _resolve(settings)
    levels: list[dict[str, Any]] = []
    for order, level_id in enumerate(ALL_LEVEL_IDS, start=1):
        meta = _ENGINE_META[level_id]
        levels.append(
            {
                "level_id": level_id,
                "label": meta.engine_label,
                "order": order,
                "enabled": level_id in resolved.enabled_levels,
                "stages": list(meta.stages),
                "ingest_stages": list(ingest_stages_for(level_id)),
                "tier_profile": meta.tier_profile,
                "architecture": get_architecture_descriptor(level_id, resolved).to_dict(),
            }
        )
    return levels


def __getattr__(name: str) -> Any:
    """PEP 562 lazy attribute exports for live engine classes, ``ENGINE_CLASSES``, and legacy helpers."""
    if name == "ENGINE_CLASSES":
        classes = tuple(_load_engine_class(level_id) for level_id in ALL_LEVEL_IDS)
        globals()["ENGINE_CLASSES"] = classes
        return classes
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        module_path, attr_name = target
        value = getattr(importlib.import_module(module_path), attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "AlloyDBScaNNEngine",
    "BaseRAGEngine",
    "BigQueryGraphRAGEngine",
    "CloudSQLPgVectorEngine",
    "ENGINE_CLASSES",
    "Level1NaiveEngine",
    "Level2HybridEngine",
    "Level3MultimodalEngine",
    "Level4AgenticEngine",
    "ManagedVertexSearchEngine",
    "RagEngine",
    "ReplayRAGEngine",
    "VertexVectorSearchV2Engine",
    "build_engine",
    "build_vector_search_sql",
    "engine_labels",
    "expand_procurement_acronyms",
    "format_chunk_with_authority_header",
    "get_engine_registry",
    "list_levels",
    "prepare_query",
]
