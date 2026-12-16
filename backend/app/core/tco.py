"""Pure deterministic FCIS Enterprise TCO & Workload-Fit Engine (Slice #1, v1.6.1).

All math, dataclasses, crossover thresholds, and workload-fit scoring delegate to
``rag_composer.core.tco``; this module preserves RAG Arena's procurement scenario preset IDs/copy,
strict ``TCO_SYNTHESIS_MODELS`` enforcement on ``TcoWorkload``, and ``ALL_LEVEL_IDS`` alignment guard.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping

from rag_composer.core.pricing import PriceRegistry
from rag_composer.core.tco import (
    ALLOYDB_BASE_MONTHLY_USD,
    CLOUDSQL_BASE_MONTHLY_USD,
    COMPLIANCE_POSTURE_OPTIONS,
    CORPUS_PAGES_BOUNDS,
    DATA_GRAVITY_OPTIONS,
    DOC_COMPLEXITY_OPTIONS,
    LATENCY_SLA_OPTIONS,
    MONTHLY_QUERIES_BOUNDS,
    RAG_ENGINE_SPANNER_BASIC_MONTHLY_USD,
    TCO_ARCHITECTURE_IDS,
    TCO_SYNTHESIS_MODELS,
    VVS2_BASE_REPLICA_MONTHLY_USD,
    ArchitectureTcoRow,
    CrossoverAnalysis,
    EnterpriseTcoEstimate,
    RecordedCohortSnapshot,
    ScenarioPreset,
    TcoValidationError,
    TcoWorkload as _SdkTcoWorkload,
    _require_enum,
    estimate_enterprise_tco as _sdk_estimate_enterprise_tco,
    parse_tco_workload as _sdk_parse_tco_workload,
    pricing_basis_metadata as _sdk_pricing_basis_metadata,
)

from app.core.config import ALL_LEVEL_IDS
from app.core.pricing import PRICE_TABLE

if TCO_ARCHITECTURE_IDS != ALL_LEVEL_IDS:
    raise RuntimeError("rag_composer.core.tco.TCO_ARCHITECTURE_IDS must stay aligned 1:1 with config.ALL_LEVEL_IDS")

_ARENA_CLAUDE_ADK_TRADEOFF = (
    "Agentic ADK requires a Gemini 4 worker (Neon, Hydrogen, or Carbon); Claude models are judge-only on ADK."
)


@dataclass(frozen=True)
class TcoWorkload(_SdkTcoWorkload):
    """Validated enterprise workload profile restricted to RAG Arena's ``TCO_SYNTHESIS_MODELS``."""

    def __post_init__(self) -> None:
        super().__post_init__()
        _require_enum("synthesis_model", self.synthesis_model, TCO_SYNTHESIS_MODELS)


DEFAULT_WORKLOAD = TcoWorkload()


def parse_tco_workload(raw: Mapping[str, Any] | None) -> TcoWorkload:
    """Parse an untrusted JSON mapping at module ingress into a validated ``TcoWorkload``."""
    parsed = _sdk_parse_tco_workload(raw, allowed_models=TCO_SYNTHESIS_MODELS)
    return TcoWorkload(
        data_gravity=parsed.data_gravity,
        monthly_queries=parsed.monthly_queries,
        corpus_pages=parsed.corpus_pages,
        latency_sla=parsed.latency_sla,
        compliance_posture=parsed.compliance_posture,
        doc_complexity=parsed.doc_complexity,
        synthesis_model=parsed.synthesis_model,
    )


ENTERPRISE_SCENARIO_PRESETS: tuple[ScenarioPreset, ...] = (
    ScenarioPreset(
        preset_id="procurement_multimodal",
        title="RFP Tables, Exhibits & Diagrams",
        subtitle="Unstructured PDFs with pricing schedules, SOC matrices, and architecture diagrams",
        workload=TcoWorkload(
            data_gravity="unstructured_pdfs",
            monthly_queries=25_000,
            corpus_pages=5_000,
            latency_sla="interactive_rag",
            compliance_posture="standard_serverless",
            doc_complexity="tables_diagrams",
            synthesis_model="gemini-4-hydrogen",
        ),
    ),
    ScenarioPreset(
        preset_id="contract_audit_agentic",
        title="Multi-Hop Contract & SLA Audit",
        subtitle="Superseding amendments, cross-document rate cards, and verified financial math",
        workload=TcoWorkload(
            data_gravity="unstructured_pdfs",
            monthly_queries=15_000,
            corpus_pages=10_000,
            latency_sla="deep_agentic_reasoning",
            compliance_posture="cmek_vpc",
            doc_complexity="multi_hop_math",
            synthesis_model="gemini-4-neon",
        ),
    ),
    ScenarioPreset(
        preset_id="bq_warehouse_rag",
        title="BigQuery Lakehouse RAG",
        subtitle="SQL-governed enterprise documents already curated in BigQuery at $0/mo idle",
        workload=TcoWorkload(
            data_gravity="bigquery_warehouse",
            monthly_queries=50_000,
            corpus_pages=20_000,
            latency_sla="interactive_rag",
            compliance_posture="standard_serverless",
            doc_complexity="plain_text",
            synthesis_model="gemini-4-carbon",
        ),
    ),
    ScenarioPreset(
        preset_id="turnkey_managed_paas",
        title="Zero-Ops Managed Enterprise PaaS",
        subtitle="Turnkey GCS corpus import without maintaining SQL chunk tables or vector indexes",
        workload=TcoWorkload(
            data_gravity="managed_turnkey",
            monthly_queries=30_000,
            corpus_pages=10_000,
            latency_sla="interactive_rag",
            compliance_posture="managed_turnkey",
            doc_complexity="plain_text",
            synthesis_model="gemini-4-hydrogen",
        ),
    ),
    ScenarioPreset(
        preset_id="high_qps_operational",
        title="High-QPS Operational ScaNN (1M/mo)",
        subtitle="Sub-second retrieval for customer-facing transactional apps at 1M queries/month",
        workload=TcoWorkload(
            data_gravity="postgres_oltp",
            monthly_queries=1_000_000,
            corpus_pages=100_000,
            latency_sla="sub_second_retrieval",
            compliance_posture="cmek_vpc",
            doc_complexity="plain_text",
            synthesis_model="gemini-4-hydrogen",
        ),
    ),
    ScenarioPreset(
        preset_id="enterprise_document_acls",
        title="Strict Document ACLs & RLS",
        subtitle="Multi-group Finance, Legal & SOC2 corpora with row-level retrieval isolation at $0/mo idle",
        workload=TcoWorkload(
            data_gravity="bigquery_warehouse",
            monthly_queries=50_000,
            corpus_pages=25_000,
            latency_sla="interactive_rag",
            compliance_posture="strict_document_acls",
            doc_complexity="tables_diagrams",
            synthesis_model="gemini-4-hydrogen",
        ),
    ),
)


def estimate_enterprise_tco(
    workload: TcoWorkload,
    *,
    level_labels: Mapping[str, str] | None = None,
    recorded_cohorts: Mapping[tuple[str, str], RecordedCohortSnapshot] | None = None,
    fallback_cohorts: Mapping[str, RecordedCohortSnapshot] | None = None,
) -> EnterpriseTcoEstimate:
    """Compute pure deterministic monthly TCO, ingestion cost, crossover, and workload fit."""
    if not isinstance(workload, TcoWorkload):
        raise TypeError("workload must be a TcoWorkload instance")
    registry = PriceRegistry(PRICE_TABLE, include_defaults=False)
    est = _sdk_estimate_enterprise_tco(
        workload,
        pricing=registry,
        level_labels=level_labels,
        recorded_cohorts=recorded_cohorts,
        fallback_cohorts=fallback_cohorts,
    )
    if not workload.synthesis_model.startswith("claude-"):
        return est
    updated = tuple(
        replace(row, tradeoffs=(_ARENA_CLAUDE_ADK_TRADEOFF, *row.tradeoffs[1:]))
        if row.level_id == "level4_agentic" and row.tradeoffs
        else row
        for row in est.architectures
    )
    return replace(est, architectures=updated)


def pricing_basis_metadata() -> dict[str, Any]:
    """Return auditable published GCP pricing metadata used by the TCO engine."""
    return _sdk_pricing_basis_metadata(pricing=PriceRegistry(PRICE_TABLE, include_defaults=False))


__all__ = [
    "ALLOYDB_BASE_MONTHLY_USD",
    "CLOUDSQL_BASE_MONTHLY_USD",
    "COMPLIANCE_POSTURE_OPTIONS",
    "CORPUS_PAGES_BOUNDS",
    "DATA_GRAVITY_OPTIONS",
    "DEFAULT_WORKLOAD",
    "DOC_COMPLEXITY_OPTIONS",
    "ENTERPRISE_SCENARIO_PRESETS",
    "LATENCY_SLA_OPTIONS",
    "MONTHLY_QUERIES_BOUNDS",
    "RAG_ENGINE_SPANNER_BASIC_MONTHLY_USD",
    "TCO_ARCHITECTURE_IDS",
    "TCO_SYNTHESIS_MODELS",
    "VVS2_BASE_REPLICA_MONTHLY_USD",
    "ArchitectureTcoRow",
    "CrossoverAnalysis",
    "EnterpriseTcoEstimate",
    "RecordedCohortSnapshot",
    "ScenarioPreset",
    "TcoValidationError",
    "TcoWorkload",
    "estimate_enterprise_tco",
    "parse_tco_workload",
    "pricing_basis_metadata",
]
