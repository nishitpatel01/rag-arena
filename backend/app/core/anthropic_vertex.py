"""Claude on Vertex AI ``:rawPredict`` REST client, delegated to ``rag_composer.clients.anthropic_vertex``."""

from __future__ import annotations

from typing import Any

import httpx  # noqa: F401 - tests patch ``app.core.anthropic_vertex.httpx.post``

from app.core.http_client import pooled_send
from rag_composer.clients.anthropic_vertex import (
    ANTHROPIC_VERTEX_VERSION,
    BACKOFF_BASE_SECONDS,
    MAX_ATTEMPTS,
    RETRYABLE_STATUS,
    AnthropicCompletionResult,
    AnthropicVertexClient as _BaseAnthropicVertexClient,
    RawPredictHTTPError,
    message_text,
    message_usage,
    raw_predict_url,
    redact_project,
)


class AnthropicVertexClient(_BaseAnthropicVertexClient):
    """``rag_composer.AnthropicVertexClient`` defaulting to the shared ``ClientRegistry`` HTTP/2 pool."""

    def __init__(self, **kwargs: Any) -> None:
        if (
            kwargs.get("send") is None
            and kwargs.get("http_client") is None
            and kwargs.get("registry") is None
        ):
            kwargs["send"] = pooled_send
        super().__init__(**kwargs)


__all__ = [
    "ANTHROPIC_VERTEX_VERSION",
    "AnthropicCompletionResult",
    "AnthropicVertexClient",
    "BACKOFF_BASE_SECONDS",
    "MAX_ATTEMPTS",
    "RETRYABLE_STATUS",
    "RawPredictHTTPError",
    "message_text",
    "message_usage",
    "raw_predict_url",
    "redact_project",
]
