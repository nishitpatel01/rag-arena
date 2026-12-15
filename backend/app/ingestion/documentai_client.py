"""Document AI Layout Parser REST client, delegated to ``rag_composer.clients.documentai``."""

from __future__ import annotations

from typing import Any

import httpx  # noqa: F401 - preserved for module-scoped httpx patching in tests

from app.core.http_client import pooled_get, pooled_post
from rag_composer.clients.documentai import (
    BACKOFF_BASE_SECONDS,
    LAYOUT_PARSER_TYPE,
    LIST_PAGE_SIZE,
    MAX_ATTEMPTS,
    MAX_LIST_PAGES,
    MAX_PDF_BYTES,
    RETRYABLE_STATUS,
    DocumentAIHTTPError,
    DocumentAILayoutClient,
    Getter,
    Poster,
    ProcessorInfo,
    ensure_layout_parser as _ensure_layout_parser,
    find_layout_parser as _find_layout_parser,
    processor_info,
    short_id,
    validate_location,
    validate_processor_id,
)

# Preserve RAG Arena's provisioned processor displayName convention (not rag-composer's generic default).
LAYOUT_PARSER_DISPLAY_NAME = "rag-arena-layout-parser"


class DocumentAIClient(DocumentAILayoutClient):
    """``rag_composer.DocumentAILayoutClient`` defaulting to the shared ``ClientRegistry`` HTTP/2 pool."""

    def __init__(self, **kwargs: Any) -> None:
        if (
            kwargs.get("send") is None
            and kwargs.get("http_client") is None
            and kwargs.get("registry") is None
        ):
            if kwargs.get("post") is None:
                kwargs["post"] = pooled_post
            if kwargs.get("get") is None:
                kwargs["get"] = pooled_get
        super().__init__(**kwargs)


def find_layout_parser(processors: list[ProcessorInfo]) -> ProcessorInfo | None:
    """Locate ``rag-arena-layout-parser`` of type ``LAYOUT_PARSER_PROCESSOR`` (fail loud on ambiguity)."""
    return _find_layout_parser(processors, display_name=LAYOUT_PARSER_DISPLAY_NAME)


def ensure_layout_parser(client: DocumentAIClient) -> tuple[ProcessorInfo, bool]:
    """Idempotent provisioning for ``rag-arena-layout-parser``: return ``(processor, created)``."""
    return _ensure_layout_parser(client, display_name=LAYOUT_PARSER_DISPLAY_NAME)


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "DocumentAIClient",
    "DocumentAIHTTPError",
    "Getter",
    "LAYOUT_PARSER_DISPLAY_NAME",
    "LAYOUT_PARSER_TYPE",
    "LIST_PAGE_SIZE",
    "MAX_ATTEMPTS",
    "MAX_LIST_PAGES",
    "MAX_PDF_BYTES",
    "Poster",
    "ProcessorInfo",
    "RETRYABLE_STATUS",
    "ensure_layout_parser",
    "find_layout_parser",
    "processor_info",
    "short_id",
    "validate_location",
    "validate_processor_id",
]
