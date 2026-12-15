"""Discovery Engine (Vertex AI Search) Ranking API client, delegated to ``rag_composer.clients.ranking``."""

from __future__ import annotations

from typing import Any

import httpx  # noqa: F401 - preserved for module-scoped httpx patching in tests

from app.core.http_client import pooled_send
from rag_composer.clients.ranking import (
    BACKOFF_BASE_SECONDS,
    MAX_ATTEMPTS,
    MAX_RECORDS_PER_REQUEST,
    MAX_RECORD_CONTENT_CHARS,
    MAX_RECORD_TITLE_CHARS,
    RANKING_CONFIG,
    RANKING_HOST,
    RETRYABLE_STATUS,
    RankRecord,
    RankResult,
    RankingClient as _BaseRankingClient,
    RankingError,
    RankingHTTPError,
    RankingResponseError,
    make_record,
    parse_rank_response,
    ranking_url,
    redact_project,
)

RankResponse = RankResult


class RankingClient(_BaseRankingClient):
    """``rag_composer.RankingClient`` defaulting to the shared ``ClientRegistry`` HTTP/2 pool."""

    def __init__(self, **kwargs: Any) -> None:
        if (
            kwargs.get("send") is None
            and kwargs.get("post") is None
            and kwargs.get("http_client") is None
            and kwargs.get("registry") is None
        ):
            kwargs["send"] = pooled_send
        super().__init__(**kwargs)


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "MAX_ATTEMPTS",
    "MAX_RECORDS_PER_REQUEST",
    "MAX_RECORD_CONTENT_CHARS",
    "MAX_RECORD_TITLE_CHARS",
    "RANKING_CONFIG",
    "RANKING_HOST",
    "RETRYABLE_STATUS",
    "RankRecord",
    "RankResponse",
    "RankResult",
    "RankingClient",
    "RankingError",
    "RankingHTTPError",
    "RankingResponseError",
    "make_record",
    "parse_rank_response",
    "ranking_url",
    "redact_project",
]
