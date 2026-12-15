"""Shared ``gemini-embedding-2`` request shaping, delegated to ``rag_composer.engines.embeddings``."""

from __future__ import annotations

from rag_composer.engines.embeddings import (
    DOCUMENT_PREFIX,
    DOCUMENT_TASK_TYPE,
    QUERY_PREFIX,
    QUERY_TASK_TYPE,
    embed_config,
    format_document_for_embedding,
    format_query_for_embedding,
    single_vector,
)

__all__ = [
    "DOCUMENT_PREFIX",
    "DOCUMENT_TASK_TYPE",
    "QUERY_PREFIX",
    "QUERY_TASK_TYPE",
    "embed_config",
    "format_document_for_embedding",
    "format_query_for_embedding",
    "single_vector",
]
