"""Level 6: AlloyDB for PostgreSQL + ScaNN Hybrid adapter over ``rag_composer.engines.postgres``.

Delegates DDL/SQL builders, parameterized ScaNN cosine ANN + GIN FTS RRF execution, transaction-scoped
PostgreSQL RLS (``set_config(..., true)``), lazy ``RlsConnectionPool`` management, Ranking API reranking,
and restricted-ACL refusal handling to ``rag_composer.engines.postgres.AlloyDBScannEngine``, while
preserving ``ArenaSettings`` validation, ``AlloyDBScaNNEngine`` class/metadata naming, shared bounded
pool reuse across per-request engine instances (avoiding pool/thread leaks), ``DEMO_MODE=live|record``
and upload-scope rejection messages, procurement synthesis instruction, pooled ``RankingClient`` and
``build_synthesizer`` routing, dynamic ``gcp_clients`` monkeypatch seams, and ``ComposableRAGEngine``
helper signatures.
"""

from __future__ import annotations

import atexit
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
import threading
import time
from typing import Any

from app.core import gcp_clients
from app.core.acl import CallerAccessContext
from app.core.config import ArenaSettings
from app.core.gcp_clients import get_alloydb_client
from app.core.models import EngineResult
from app.core.models_catalog import ModelSpec, spec_for_settings_model
from app.core.ranking import RankingClient
from app.core.telemetry import StageEmitter
from app.engines.base import BaseRAGEngine
from app.engines.level1_naive import _resolve_arena_settings_and_model
from app.engines.level2_hybrid import (
    ACRONYM_EXPANSIONS,
    PreparedQuery,
    _validate_ranking_client,
    build_ranking_client,
    prepare_query,
)
from app.engines.synthesis import SYNTHESIS_INSTRUCTION, build_synthesizer
from app.recording.redaction import redact_text, redaction_tokens
from rag_composer.engines.postgres import (
    ALLOYDB_LAYOUT_SOURCE as LAYOUT_SOURCE,
    ALLOYDB_RETRIEVE_SERVICE as RETRIEVE_SERVICE,
    RRF_K,
    SCANN_DEFAULT_LEAVES_TO_SEARCH,
    SCANN_DEFAULT_NUM_LEAVES,
    AlloyDBScannConfig,
    AlloyDBScannEngine as _SdkAlloyDBScannEngine,
    HybridCandidate,
    build_alloydb_hybrid_search_sql,
    build_alloydb_scann_ddl,
    build_alloydb_vector_search_sql,
    format_pgvector_literal,
    rows_to_candidates as _sdk_rows_to_candidates,
    validate_pg_identifier as _sdk_validate_pg_identifier,
)
from rag_composer.engines.postgres_pool import (
    DEFAULT_RLS_SETTING_NAME,
    PostgresPoolConfig,
    RlsConnectionPool,
    format_caller_groups_setting,
    validate_rls_setting_name,
)
from rag_composer.engines.synthesis import ModelSpecLike, Synthesizer

_ENGINE_LABEL = "Level 6: AlloyDB PostgreSQL + ScaNN"
_MAX_SHARED_POOLS = 8
_SHARED_POOL_LOCK = threading.Lock()
_SHARED_POOLS: dict[tuple[str, str, int, float], RlsConnectionPool] = {}
_ORIG_GET_ALLOYDB_CLIENT = gcp_clients.get_alloydb_client


def validate_pg_identifier(name: str, field: str = "table") -> str:
    """Strictly validate an unqualified PostgreSQL identifier (preserving ``field`` keyword parameter)."""
    return _sdk_validate_pg_identifier(name, field_name=field)


def _rows_to_candidates(
    rows: Sequence[Mapping[str, Any]],
    *,
    tier_profile: str = LAYOUT_SOURCE,
    layout_source: str | None = None,
) -> list[HybridCandidate]:
    """Map PostgreSQL retrieval rows to ``HybridCandidate`` records (default ``doc_type='SOLICITATION'``)."""
    candidates = _sdk_rows_to_candidates(rows, tier_profile=tier_profile, layout_source=layout_source or LAYOUT_SOURCE)
    return [
        replace(cand, chunk=replace(cand.chunk, doc_type="SOLICITATION"))
        if not row.get("doc_type") and cand.chunk.doc_type == "DOCUMENT"
        else cand
        for row, cand in zip(rows, candidates)
    ]


def _shared_rls_pool(engine_id: str, pool_config: PostgresPoolConfig) -> RlsConnectionPool:
    """Return a shared, lazily opened ``RlsConnectionPool`` (``min_size=0``, ``autocommit=False``).

    ``routes.py`` and ``ComposableRAGEngine`` construct an engine per query without calling ``close()``;
    sharing a bounded cache of ``RlsConnectionPool`` instances prevents leaking ``psycopg_pool`` worker
    threads and sockets while deferring ``psycopg_pool`` imports and ``open()`` until first live query.
    """
    key = (engine_id, pool_config.conninfo, pool_config.statement_timeout_ms, float(pool_config.timeout))
    evicted: list[RlsConnectionPool] = []
    with _SHARED_POOL_LOCK:
        cached = _SHARED_POOLS.get(key)
        if cached is not None and not cached.is_closed:
            return cached
        _SHARED_POOLS.pop(key, None)
        while len(_SHARED_POOLS) >= _MAX_SHARED_POOLS:
            oldest_key = next(iter(_SHARED_POOLS))
            evicted.append(_SHARED_POOLS.pop(oldest_key))
        pool = RlsConnectionPool(pool_config)
        _SHARED_POOLS[key] = pool
    for old in evicted:
        old.close()
    return pool


def _close_shared_pools() -> None:
    """Close and clear all cached PostgreSQL RLS pools (never imports ``psycopg_pool`` if unopened)."""
    with _SHARED_POOL_LOCK:
        pools = list(_SHARED_POOLS.values())
        _SHARED_POOLS.clear()
    for pool in pools:
        pool.close()


atexit.register(_close_shared_pools)


def _wrap_conn_factory(
    conn_factory: Callable[[ArenaSettings], Any] | None,
    settings: ArenaSettings,
) -> Callable[[], Any] | None:
    if conn_factory is None:
        return None
    if not callable(conn_factory):
        raise TypeError("conn_factory must be callable or None")
    return lambda: conn_factory(settings)


def _common_sdk_config_kwargs(
    settings: ArenaSettings,
    *,
    table: str,
    dsn: str,
    candidate_k: int,
    timeout_seconds: int,
    synthesis_model_id: str,
) -> dict[str, Any]:
    timeout_int = int(timeout_seconds)
    return {
        "table": table,
        "conninfo": dsn.strip(),
        "project_id": settings.gcp_project_id.strip(),
        "genai_location": settings.vertex_genai_location,
        "embedding_model": settings.text_embedding_model,
        "synthesis_model": synthesis_model_id,
        "thinking_level": settings.gemini_thinking_level,
        "candidate_k": candidate_k,
        "rrf_k": RRF_K,
        "dense_only": False,
        "enable_rerank": True,
        "reranker_model": settings.reranker_model,
        "rerank_top_n": min(settings.rerank_top_n, candidate_k),
        "ranking_timeout_seconds": float(settings.ranking_timeout_seconds),
        "rls_setting_name": DEFAULT_RLS_SETTING_NAME,
        "tier_profile_filter": "hybrid",
        "acronym_expansions": ACRONYM_EXPANSIONS,
        "raise_on_empty_unrestricted": True,
        "pool_min_size": 0,
        "pool_max_size": 8,
        "pool_timeout": float(max(2, min(15, timeout_int))),
        "statement_timeout_ms": max(1, timeout_int) * 1000,
        "use_pool": True,
        "synthesis_instruction": SYNTHESIS_INSTRUCTION,
    }


def _to_sdk_config(settings: ArenaSettings, synthesis_model_id: str) -> AlloyDBScannConfig:
    return AlloyDBScannConfig(
        **_common_sdk_config_kwargs(
            settings,
            table=settings.alloydb_table,
            dsn=settings.alloydb_dsn,
            candidate_k=settings.alloydb_candidate_k,
            timeout_seconds=settings.alloydb_timeout_seconds,
            synthesis_model_id=synthesis_model_id,
        ),
        num_leaves=SCANN_DEFAULT_NUM_LEAVES,
        num_leaves_to_search=SCANN_DEFAULT_LEAVES_TO_SEARCH,
    )


class _ArenaPostgresMixin:
    """Shared RAG Arena overrides for ``AlloyDBScaNNEngine`` and ``CloudSQLPgVectorEngine``."""

    settings: ArenaSettings
    engine_id: str
    engine_label: str
    config: Any
    _pool: RlsConnectionPool | None
    _conn_factory: Callable[..., Any] | None
    _ranking_client: Any | None
    _conn_lock: threading.Lock
    _missing_dsn_message: str
    _upload_scope_message: str

    def _empty_table_message(self) -> str:
        raise NotImplementedError

    def _patched_client_factory(self) -> Callable[[ArenaSettings], Any] | None:
        return None

    def _get_genai_client(self) -> Any:
        return gcp_clients.get_genai_client(self.settings)

    def _get_ranking_client(self) -> Any:
        return self._ranking_client if self._ranking_client is not None else build_ranking_client(self.settings)

    def _get_synthesizer(self, override: Synthesizer | None, spec: ModelSpecLike) -> Synthesizer:
        if override is not None:
            return override
        arena_spec = spec if isinstance(spec, ModelSpec) else spec_for_settings_model(self.settings, spec.id)
        return build_synthesizer(arena_spec, self.settings)

    def _redact(self, message: str) -> str:
        return redact_text(super()._redact(message), redaction_tokens(self.settings))  # type: ignore[misc]

    def _get_or_create_pool(self) -> RlsConnectionPool:
        if self._pool is not None:
            return self._pool
        if not self.settings.is_live:
            raise RuntimeError(
                f"{type(self).__name__} only runs in DEMO_MODE=live|record; replay is served by ReplayRAGEngine"
            )
        if not self.config.conninfo.strip():
            raise RuntimeError(self._missing_dsn_message)
        return _shared_rls_pool(self.engine_id, self.config.to_pool_config())

    def _run_cursor_query(
        self,
        conn: Any,
        sql_text: str,
        params: dict[str, Any],
        *,
        filtered: bool,
        has_acl: bool,
        set_rls_locally: bool,
        caller_groups: tuple[str, ...] | None,
    ) -> list[dict[str, Any]]:
        if set_rls_locally:
            setting = validate_rls_setting_name(self.config.rls_setting_name)
            groups_value = format_caller_groups_setting(caller_groups)
            with conn.cursor() as cur:
                # Keep the strictly validated setting name as a SQL literal (value stays parameterized)
                # for parity with statement_timeout/hnsw.ef_search and SQL-inspection tests (SDK uses %s).
                cur.execute(f"SELECT set_config('{setting}', %s, true);", (groups_value,))
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true);",
                    (f"{self.config.statement_timeout_ms}ms",),
                )
        return super()._run_cursor_query(  # type: ignore[misc]
            conn,
            sql_text,
            params,
            filtered=filtered,
            has_acl=has_acl,
            set_rls_locally=False,
            caller_groups=caller_groups,
        )

    def _execute_sql(
        self,
        sql_text: str,
        params: dict[str, Any],
        *,
        filtered: bool,
        caller_groups: tuple[str, ...] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        patched = self._patched_client_factory() if (self._conn_factory is None and self._pool is None) else None
        if patched is None:
            return super()._execute_sql(sql_text, params, filtered=filtered, caller_groups=caller_groups)  # type: ignore[misc]
        has_acl = bool(caller_groups)
        try:
            t0 = time.perf_counter()
            conn = patched(self.settings)
            with self._conn_lock:
                if getattr(conn, "autocommit", None) is True:
                    raise RuntimeError(
                        "autocommit=True connection is forbidden; SET LOCAL / set_config(..., true) "
                        "requires an explicit transaction"
                    )
                tx_fn = getattr(conn, "transaction", None)
                if callable(tx_fn):
                    with tx_fn():
                        rows = self._run_cursor_query(
                            conn,
                            sql_text,
                            params,
                            filtered=filtered,
                            has_acl=has_acl,
                            set_rls_locally=True,
                            caller_groups=caller_groups,
                        )
                else:
                    try:
                        rows = self._run_cursor_query(
                            conn,
                            sql_text,
                            params,
                            filtered=filtered,
                            has_acl=has_acl,
                            set_rls_locally=True,
                            caller_groups=caller_groups,
                        )
                    except Exception:
                        conn.rollback()
                        raise
                    conn.commit()
            return rows, max(1, int((time.perf_counter() - t0) * 1000))
        except ModuleNotFoundError:
            raise
        except Exception as exc:
            raise RuntimeError(f"{self.engine_label} query failed: {self._redact(str(exc))}") from None

    async def _query_prep(self, query: str, emitter: StageEmitter) -> PreparedQuery:
        async with self.stage(  # type: ignore[attr-defined]
            emitter,
            "query_prep",
            label="Query preparation (acronym expansion)",
            service="Engine (local)",
            request={"query": query, "acronym_map": [{"term": t, "expansion": e} for t, e in ACRONYM_EXPANSIONS]},
        ) as ctx:
            prepared = prepare_query(query)
            ctx.payload = prepared.payload()
        return prepared

    async def retrieve_candidates(
        self,
        vector: list[float],
        original_query: str,
        solicitation_filter: str | None,
        emitter: StageEmitter,
        *,
        candidate_k: int | None = None,
        caller_access: CallerAccessContext | None = None,
        dense_only: bool | None = None,
    ) -> list[HybridCandidate]:
        try:
            return await super().retrieve_candidates(  # type: ignore[misc]
                vector,
                original_query,
                solicitation_filter,
                emitter,
                candidate_k=candidate_k,
                caller_access=caller_access,
                dense_only=dense_only,
            )
        except RuntimeError as exc:
            if not (caller_access and caller_access.is_restricted) and "returned 0 rows" in str(exc):
                raise RuntimeError(self._empty_table_message()) from exc
            raise

    _retrieve_candidates = retrieve_candidates

    def _validate_live_run_inputs(self, query: str, solicitation_filter: str | None) -> None:
        self.validate_query_inputs(query, solicitation_filter)  # type: ignore[attr-defined]
        if not self.settings.is_live:
            raise RuntimeError(
                f"{type(self).__name__} only runs in DEMO_MODE=live|record; replay is served by ReplayRAGEngine"
            )
        stripped_filter = (solicitation_filter or "").strip()
        if stripped_filter and (stripped_filter.startswith("upl_") or stripped_filter.startswith("upload_")):
            raise ValueError(self._upload_scope_message)
        if not self.config.conninfo.strip():
            raise RuntimeError(self._missing_dsn_message)


class AlloyDBScaNNEngine(_ArenaPostgresMixin, _SdkAlloyDBScannEngine, BaseRAGEngine):
    """Level 6: Ephemeral Operational AlloyDB for PostgreSQL + ScaNN Hybrid + Ranking API."""

    engine_id: str = "alloydb_scann"
    engine_label: str = _ENGINE_LABEL
    tier_profile: str = LAYOUT_SOURCE
    stages: tuple[str, ...] = ("query_prep", "embed_query", "retrieve", "rerank", "synthesize", "evaluate")
    _missing_dsn_message: str = (
        "ALLOYDB_DSN is not configured — run scripts/ephemeral_alloydb.sh --up (or --omni) "
        "or use DEMO_MODE=replay"
    )
    _upload_scope_message: str = (
        "Upload workspaces (upl_*) are not indexed in ephemeral AlloyDB ScaNN benchmark instances; "
        "select the procurement benchmark corpus or run Levels 1–4 & 7–8 on uploads"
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
        _SdkAlloyDBScannEngine.__init__(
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
            f"AlloyDB ScaNN table '{self.settings.alloydb_table}' returned 0 rows — "
            "run scripts/ephemeral_alloydb.sh --up (or --omni) to load the corpus or use DEMO_MODE=replay"
        )

    def _patched_client_factory(self) -> Callable[[ArenaSettings], Any] | None:
        if get_alloydb_client is not _ORIG_GET_ALLOYDB_CLIENT:
            return get_alloydb_client
        if gcp_clients.get_alloydb_client is not _ORIG_GET_ALLOYDB_CLIENT:
            return gcp_clients.get_alloydb_client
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
        """Execute Level 6 live: query_prep -> embed_query -> AlloyDB ScaNN+FTS RRF -> Ranking API -> synthesize."""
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
    "AlloyDBScaNNEngine",
    "LAYOUT_SOURCE",
    "RETRIEVE_SERVICE",
    "RRF_K",
    "SCANN_DEFAULT_LEAVES_TO_SEARCH",
    "SCANN_DEFAULT_NUM_LEAVES",
    "build_alloydb_hybrid_search_sql",
    "build_alloydb_scann_ddl",
    "build_alloydb_vector_search_sql",
    "format_pgvector_literal",
    "validate_pg_identifier",
]
