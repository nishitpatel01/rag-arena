"""Battle Score + diagnostics (spec §6.5), delegated to ``rag_composer.evaluation.scoring``."""

from __future__ import annotations

from rag_composer.evaluation.scoring import (
    DEFAULT_WEIGHTS,
    EFFICIENCY_COST_REF_USD,
    EFFICIENCY_LATENCY_REF_MS,
    SCORE_WEIGHTS,
    ScoreBreakdown,
    ScoringWeights,
    _COST_REFERENCE_USD,
    _LATENCY_REFERENCE_MS,
    _LOW_METRIC_THRESHOLD,
    _MAX_DIAGNOSTICS,
    battle_score,
    diagnostics,
    efficiency_score,
    resolve_engine_cost_usd,
    stage_log_from_dicts,
)

__all__ = [
    "DEFAULT_WEIGHTS",
    "EFFICIENCY_COST_REF_USD",
    "EFFICIENCY_LATENCY_REF_MS",
    "SCORE_WEIGHTS",
    "ScoreBreakdown",
    "ScoringWeights",
    "battle_score",
    "diagnostics",
    "efficiency_score",
    "resolve_engine_cost_usd",
    "stage_log_from_dicts",
]
