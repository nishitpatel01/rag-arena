"""Vertex AI RAG Engine REST v1 client, delegated to ``rag_composer.clients.rag_engine``."""

from __future__ import annotations

from typing import Any

import httpx  # noqa: F401 - preserved for module-scoped httpx patching in tests

from app.core.http_client import pooled_send
from app.core.vertex_search import (
    BACKOFF_BASE_SECONDS,
    MAX_ATTEMPTS,
    MAX_OPERATION_POLLS,
    OperationFailedError,
    OperationTimeoutError,
    RETRYABLE_STATUS,
    redact_resource_text,
)
from rag_composer.clients.rag_engine import (
    RagEngineHTTPError,
    RagEngineResources,
    VertexRagClient as _BaseVertexRagClient,
    aiplatform_host,
    classify_engine_config,
    corpus_body,
    extract_short_corpus_id,
)


class VertexRagClient(_BaseVertexRagClient):
    """``rag_composer.VertexRagClient`` defaulting to the shared ``ClientRegistry`` HTTP/2 pool."""

    def __init__(self, **kwargs: Any) -> None:
        if (
            kwargs.get("send") is None
            and kwargs.get("http_client") is None
            and kwargs.get("registry") is None
        ):
            kwargs["send"] = pooled_send
        super().__init__(**kwargs)


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "MAX_ATTEMPTS",
    "MAX_OPERATION_POLLS",
    "OperationFailedError",
    "OperationTimeoutError",
    "RETRYABLE_STATUS",
    "RagEngineHTTPError",
    "RagEngineResources",
    "VertexRagClient",
    "aiplatform_host",
    "classify_engine_config",
    "corpus_body",
    "extract_short_corpus_id",
    "redact_resource_text",
]
