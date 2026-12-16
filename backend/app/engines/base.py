"""Abstract base engine contract (spec §6.1), delegated to ``rag_composer.engines.base``."""

from __future__ import annotations

from app.core.config import ArenaSettings, get_settings
from rag_composer.engines.base import BaseRAGEngine as _BaseRAGEngine, StageContext


class BaseRAGEngine(_BaseRAGEngine):
    """``rag_composer.BaseRAGEngine`` validated against ``ArenaSettings``."""

    def __init__(self, settings: ArenaSettings | None = None, *, config: object | None = None) -> None:
        if settings is None and config is not None and isinstance(getattr(self, "settings", None), ArenaSettings):
            # Cooperative diamond-MRO pass-through when a rag_composer engine subclass forwards its
            # typed SDK config after the Arena subclass has already validated and bound self.settings.
            super().__init__(config=config)
            return
        raw = config if (settings is None and config is not None) else settings
        resolved = get_settings() if raw is None else raw
        if not isinstance(resolved, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance or None")
        super().__init__(config=resolved)
        self.settings: ArenaSettings = resolved


__all__ = ["BaseRAGEngine", "StageContext"]
