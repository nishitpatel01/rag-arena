"""JSON codec for EngineResult / StageRecord / EvalOutcome round-trips, delegated to ``rag_composer.recording.codec``."""

from __future__ import annotations

from rag_composer.recording.codec import (
    RecordingCodecError,
    _MAX_LIST_ITEMS,
    _agent_step_from_dict,
    _bbox_from_dict,
    _chunk_from_dict,
    _citation_from_dict,
    _require_dict,
    engine_result_from_dict,
    engine_result_to_dict,
    eval_outcome_from_dict,
    eval_outcome_to_dict,
    stage_record_from_dict,
)

__all__ = [
    "RecordingCodecError",
    "_MAX_LIST_ITEMS",
    "_agent_step_from_dict",
    "_bbox_from_dict",
    "_chunk_from_dict",
    "_citation_from_dict",
    "_require_dict",
    "engine_result_from_dict",
    "engine_result_to_dict",
    "eval_outcome_from_dict",
    "eval_outcome_to_dict",
    "stage_record_from_dict",
]
