"""Leaderboard aggregation (spec §7.4), delegated to ``rag_composer.evaluation.leaderboard``."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from app.core.telemetry import utc_now_iso
from app.recording.store import RecordingStore
from rag_composer.evaluation.leaderboard import (
    MAX_GIT_SHAS,
    MAX_SAMPLES,
    RECORDINGS_UPLOADS_NOTE,
    SCOPES,
    SOURCES,
    UNKNOWN_MODEL,
    UNKNOWN_PAIR_NOTE,
    LeaderboardFilters,
    RunSample,
    _recording_sample,
    aggregate_leaderboard as _base_aggregate_leaderboard,
    leaderboard_from_recordings as _base_leaderboard_from_recordings,
    parse_filters,
)


def aggregate_leaderboard(
    samples: Iterable[RunSample],
    *,
    source: str,
    filters: LeaderboardFilters,
    level_labels: Mapping[str, str],
    table: str | None = None,
    notes: Iterable[str] = (),
    stats: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Group by ``(synthesis, judge)`` then engine; preserves ``app.evaluation.leaderboard.utc_now_iso`` patching."""
    out = _base_aggregate_leaderboard(
        samples,
        source=source,
        filters=filters,
        level_labels=level_labels,
        table=table,
        notes=notes,
        stats=stats,
    )
    out["generated_at"] = utc_now_iso()
    return out


_RECORDINGS_GOLDEN_NOTE = (
    "Recordings are live runs captured with DEMO_MODE=record; synthetic dev fixtures are never aggregated."
)


def leaderboard_from_recordings(
    store: RecordingStore,
    filters: LeaderboardFilters | None = None,
    level_labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Aggregate recorded live runs; preserves ``utc_now_iso`` patching and RAG Arena's golden note."""
    out = _base_leaderboard_from_recordings(store, filters=filters, level_labels=level_labels)
    if (filters or LeaderboardFilters()).scope != "uploads":
        out["notes"] = [_RECORDINGS_GOLDEN_NOTE]
    out["generated_at"] = utc_now_iso()
    return out


__all__ = [
    "LeaderboardFilters",
    "MAX_GIT_SHAS",
    "MAX_SAMPLES",
    "RECORDINGS_UPLOADS_NOTE",
    "RunSample",
    "SCOPES",
    "SOURCES",
    "UNKNOWN_MODEL",
    "UNKNOWN_PAIR_NOTE",
    "_recording_sample",
    "aggregate_leaderboard",
    "leaderboard_from_recordings",
    "parse_filters",
]
