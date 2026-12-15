"""Discovery Engine (Vertex AI Search) REST v1 client, delegated to ``rag_composer.clients.vertex_search``."""

from __future__ import annotations

from typing import Any

import httpx  # noqa: F401 - preserved for module-scoped httpx patching in tests

from app.core.http_client import pooled_send
from rag_composer.clients.vertex_search import (
    BACKOFF_BASE_SECONDS,
    COLLECTION,
    DEFAULT_BRANCH,
    MAX_ATTEMPTS,
    MAX_OPERATION_POLLS,
    RETRYABLE_STATUS,
    SERVING_CONFIG,
    DiscoveryEngineClient as _BaseDiscoveryEngineClient,
    DiscoveryEngineHTTPError,
    OperationFailedError,
    OperationTimeoutError,
    VaisResources,
    discovery_host,
    redact_resource_text,
)


class DiscoveryEngineClient(_BaseDiscoveryEngineClient):
    """``rag_composer.DiscoveryEngineClient`` defaulting to the shared ``ClientRegistry`` HTTP/2 pool."""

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
    "COLLECTION",
    "DEFAULT_BRANCH",
    "DiscoveryEngineClient",
    "DiscoveryEngineHTTPError",
    "MAX_ATTEMPTS",
    "MAX_OPERATION_POLLS",
    "OperationFailedError",
    "OperationTimeoutError",
    "RETRYABLE_STATUS",
    "SERVING_CONFIG",
    "VaisResources",
    "discovery_host",
    "redact_resource_text",
]
