"""Replay engine (spec §6.4 ``replay``), delegated to ``rag_composer.engines.replay``."""

from __future__ import annotations

from app.core.config import ArenaSettings
from app.core.models_catalog import RunModels, default_selection_ids
from app.engines.base import BaseRAGEngine
from app.recording.store import RecordingStore
from rag_composer.engines.replay import (
    ReplayRAGEngine as _BaseReplayRAGEngine,
    ReplayUnavailableError,
    load_recording_or_raise,
    replay_evaluation,
    replay_events,
    split_engine_and_eval_events,
)


def recording_store_for(settings: ArenaSettings) -> RecordingStore:
    """Build the ``RecordingStore`` configured by ``ArenaSettings``."""
    return RecordingStore(settings.recordings_path, allow_dev_fixtures=settings.allow_dev_fixtures)


def replay_pair(settings: ArenaSettings, models: RunModels | None) -> tuple[str, str]:
    """The ``(synthesis, judge)`` pair to replay: the run's selection, else settings defaults."""
    return models.pair if models is not None else default_selection_ids(settings)


class ReplayRAGEngine(_BaseReplayRAGEngine, BaseRAGEngine):
    """``ArenaSettings`` adapter over ``rag_composer.ReplayRAGEngine``."""

    def __init__(
        self,
        *,
        engine_id: str,
        engine_label: str,
        stages: tuple[str, ...],
        tier_profile: str,
        settings: ArenaSettings,
        store: RecordingStore | None = None,
        models: RunModels | None = None,
    ) -> None:
        if not isinstance(settings, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance or None")
        if models is not None and not isinstance(models, RunModels):
            raise TypeError("models must be a RunModels or None")
        resolved_store = store if store is not None else recording_store_for(settings)
        _BaseReplayRAGEngine.__init__(
            self,
            engine_id=engine_id,
            engine_label=engine_label,
            stages=stages,
            tier_profile=tier_profile,
            store=resolved_store,
            pair=replay_pair(settings, models),
            replay_speed=settings.replay_speed,
            config=settings,
        )
        self.settings: ArenaSettings = settings


__all__ = [
    "ReplayRAGEngine",
    "ReplayUnavailableError",
    "load_recording_or_raise",
    "recording_store_for",
    "replay_evaluation",
    "replay_events",
    "replay_pair",
    "split_engine_and_eval_events",
]
