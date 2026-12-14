"""Stage telemetry contract (spec §6.2), delegated to ``rag_composer.core.telemetry``."""

from __future__ import annotations

from rag_composer.core.telemetry import (
    MAX_PAYLOAD_STRING_CHARS,
    BaseStageEmitter,
    NullStageEmitter,
    QueueStageEmitter,
    RecordingStageEmitter,
    StageContext,
    StageEmitter,
    StageHandle,
    StageRecord,
    StageScope,
    StageTelemetryError,
    _MAX_CAPTURED_EVENTS,
    _MAX_OPEN_HANDLES,
    _MAX_PAYLOAD_DEPTH,
    _MAX_PAYLOAD_ITEMS,
    _STAGE_EVENT_TYPES,
    _bound_value,
    _record_from_replayed,
    bound_payload,
    stage_scope,
    utc_now_iso,
)

__all__ = [
    "BaseStageEmitter",
    "MAX_PAYLOAD_STRING_CHARS",
    "NullStageEmitter",
    "QueueStageEmitter",
    "RecordingStageEmitter",
    "StageContext",
    "StageEmitter",
    "StageHandle",
    "StageRecord",
    "StageScope",
    "StageTelemetryError",
    "bound_payload",
    "stage_scope",
    "utc_now_iso",
]
