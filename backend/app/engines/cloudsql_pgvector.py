"""Level 5: Cloud SQL for PostgreSQL + pgvector 0.8.5 Hybrid adapter over ``rag_composer.engines.postgres``.

Delegates DDL/SQL builders, parameterized ``halfvec`` HNSW cosine + GIN FTS RRF execution,
transaction-scoped PostgreSQL RLS (``set_config(..., true)``), lazy ``RlsConnectionPool`` management,
Ranking API reranking, and restricted-ACL refusal handling to
``rag_composer.engines.postgres.CloudSQLPgvectorEngine``, while preserving ``ArenaSettings`` validation,
``CloudSQLPgVectorEngine`` class/metadata naming, shared bounded pool reuse across per-request engine
instances, ``DEMO_MODE=live|record`` and upload-scope rejection messages, procurement synthesis
instruction, pooled ``RankingClient`` and ``build_synthesizer`` routing, dynamic ``gcp_clients``
monkeypatch seams, and ``ComposableRAGEngine`` helper signatures.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.core import gcp_clients
from app.core.acl import CallerAccessContext
from app.core.config import ArenaSettings
from app.core.gcp_clients import get_cloudsql_client
from app.core.models import EngineResult
from app.core.models_catalog import ModelSpec
from app.core.ranking import RankingClient
from app.core.telemetry import StageEmitter
from app.engines.alloydb_scann import (
    _ArenaPostgresMixin,
    _common_sdk_config_kwargs,
    _wrap_conn_factory,
)
from app.engines.base import BaseRAGEngine
from app.engines.level1_naive import _resolve_arena_settings_and_model
from app.engines.level2_hybrid import _validate_ranking_client
from rag_composer.engines.postgres import (
    CLOUDSQL_DENSE_RETRIEVE_SERVICE as DENSE_RETRIEVE_SERVICE,
    CLOUDSQL_LAYOUT_SOURCE as LAYOUT_SOURCE,
    CLOUDSQL_RETRIEVE_SERVICE as RETRIEVE_SERVICE,
    HNSW_DEFAULT_EF_CONSTRUCTION,
    HNSW_DEFAULT_EF_SEARCH,
    HNSW_DEFAULT_M,
    CloudSQLPgvectorConfig,
    CloudSQLPgvectorEngine as _SdkCloudSQLPgvectorEngine,
    build_cloudsql_hybrid_search_sql,
    build_cloudsql_pgvector_ddl,
    build_cloudsql_vector_search_sql,
)
from rag_composer.engines.postgres_pool import RlsConnectionPool

_ENGINE_LABEL = "Level 5: Cloud SQL PostgreSQL + pgvector"
_ORIG_GET_CLOUDSQL_CLIENT = gcp_clients.get_cloudsql_client


def _to_sdk_config(settings: ArenaSettings, synthesis_model_id: str) -> CloudSQLPgvectorConfig:
    return CloudSQLPgvectorConfig(
        **_common_sdk_config_kwargs(
            settings,
            table=settings.cloudsql_table,
            dsn=settings.cloudsql_dsn,
            candidate_k=settings.cloudsql_candidate_k,
            timeout_seconds=settings.cloudsql_timeout_seconds,
            synthesis_model_id=synthesis_model_id,
        ),
        hnsw_m=HNSW_DEFAULT_M,
        hnsw_ef_construction=HNSW_DEFAULT_EF_CONSTRUCTION,
        hnsw_ef_search=HNSW_DEFAULT_EF_SEARCH,
    )


class CloudSQLPgVectorEngine(_ArenaPostgresMixin, _SdkCloudSQLPgvectorEngine, BaseRAGEngine):
    """Level 5: Ephemeral Cloud SQL PostgreSQL 16 + pgvector 0.8.5 HNSW (halfvec 3072-d) + GIN FTS + RLS."""

    engine_id: str = "cloudsql_pgvector"
    engine_label: str = _ENGINE_LABEL
    tier_profile: str = LAYOUT_SOURCE
    stages: tuple[str, ...] = ("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate")
    _missing_dsn_message: str = (
        "CLOUDSQL_DSN is not configured — run scripts/ephemeral_cloudsql.sh --up or use DEMO_MODE=replay"
    )
    _upload_scope_message: str = (
        "Upload workspaces (upl_*) are not indexed in ephemeral Cloud SQL pgvector benchmark instances; "
        "select the procurement benchmark corpus or run standing BigQuery/Managed levels on uploads"
    )

    def __init__(
        self,
        settings: ArenaSettings | None = None,
        *,
        synthesis_model: ModelSpec | None = None,
        ranking_client: RankingClient | None = None,
        conn_factory: Callable[[ArenaSettings], Any] | None = None,
        pool: RlsConnectionPool | None = None,
    ) -> None:
        resolved, resolved_model = _resolve_arena_settings_and_model(settings, synthesis_model)
        _validate_ranking_client(ranking_client)
        wrapped_factory = _wrap_conn_factory(conn_factory, resolved)
        self.settings: ArenaSettings = resolved
        _SdkCloudSQLPgvectorEngine.__init__(
            self,
            _to_sdk_config(resolved, resolved_model.id),
            pool=pool,
            conn_factory=wrapped_factory,
            ranking_client=ranking_client,
            synthesis_model=resolved_model,
        )
        self.synthesis_model: ModelSpec = resolved_model

    def _empty_table_message(self) -> str:
        return (
            f"Cloud SQL pgvector table '{self.settings.cloudsql_table}' returned 0 rows — "
            "run scripts/ephemeral_cloudsql.sh --up to load the corpus or use DEMO_MODE=replay"
        )

    def _patched_client_factory(self) -> Callable[[ArenaSettings], Any] | None:
        if get_cloudsql_client is not _ORIG_GET_CLOUDSQL_CLIENT:
            return get_cloudsql_client
        if gcp_clients.get_cloudsql_client is not _ORIG_GET_CLOUDSQL_CLIENT:
            return gcp_clients.get_cloudsql_client
        return None

    async def run_query(
        self,
        query: str,
        *,
        question_id: str | None = None,
        solicitation_filter: str | None = None,
        emitter: StageEmitter,
        caller_access: CallerAccessContext | None = None,
        **kwargs: Any,
    ) -> EngineResult:
        """Execute Level 5 live: query_prep -> embed_query -> Cloud SQL pgvector HNSW+FTS RRF -> Ranking API -> synthesize."""
        self._validate_live_run_inputs(query, solicitation_filter)
        return await super().run_query(
            query,
            question_id=question_id,
            solicitation_filter=solicitation_filter,
            emitter=emitter,
            caller_access=caller_access,
            **kwargs,
        )


__all__ = [
    "CloudSQLPgVectorEngine",
    "DENSE_RETRIEVE_SERVICE",
    "HNSW_DEFAULT_EF_CONSTRUCTION",
    "HNSW_DEFAULT_EF_SEARCH",
    "HNSW_DEFAULT_M",
    "LAYOUT_SOURCE",
    "RETRIEVE_SERVICE",
    "build_cloudsql_hybrid_search_sql",
    "build_cloudsql_pgvector_ddl",
    "build_cloudsql_vector_search_sql",
]
