"""Immutable data models and schemas for The RAG Arena (delegating core models to ``rag_composer``)."""

from __future__ import annotations

from dataclasses import dataclass, field

from rag_composer.core.models import (
    VALID_LAYOUT_SOURCES,
    VALID_STAGE_STATUSES,
    AgentStep,
    BoundingBox,
    Citation,
    DocumentChunk,
    EngineFlags,
    EngineResult,
    EvalMetrics,
    EvalOutcome,
    StageRecord,
    TokenUsage,
    _SerializableMixin,
    _VALID_LAYOUT_SOURCES,
    _VALID_STAGE_STATUSES,
)


@dataclass(frozen=True)
class BattleRequest(_SerializableMixin):
    """Incoming request payload for a multi-engine RAG Arena battle."""

    query: str
    question_id: str | None = None
    engines: list[str] | None = field(default=None)
    solicitation_filter: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or not self.query.strip():
            raise ValueError("BattleRequest query must be a non-empty string")
        if len(self.query) > 4000:
            raise ValueError("BattleRequest query exceeds 4000 character bound")


__all__ = [
    "AgentStep",
    "BattleRequest",
    "BoundingBox",
    "Citation",
    "DocumentChunk",
    "EngineFlags",
    "EngineResult",
    "EvalMetrics",
    "EvalOutcome",
    "StageRecord",
    "TokenUsage",
    "VALID_LAYOUT_SOURCES",
    "VALID_STAGE_STATUSES",
    "_SerializableMixin",
    "_VALID_LAYOUT_SOURCES",
    "_VALID_STAGE_STATUSES",
]
