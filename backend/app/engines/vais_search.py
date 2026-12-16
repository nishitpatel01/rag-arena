"""Vertex AI Search ``servingConfigs/default_search:search`` helpers, delegated to ``rag_composer.engines.vertex_search``.

Preserves RAG Arena's strict ``VALID_ACL_GROUPS`` allow-list and ``upl_<12hex>`` workspace validation in
``build_vais_acl_filter`` while delegating all request-body builders, strict response parsers, dataclasses,
and bucket-redaction helpers directly to ``rag-composer`` (pure stdlib at import time).
"""

from __future__ import annotations

from collections.abc import Sequence

from app.core.acl import VALID_ACL_GROUPS
from rag_composer.engines.vertex_search import (
    BBOX_SOURCE,
    LAYOUT_SOURCE,
    SearchHit,
    SearchOutcome,
    Segment,
    SummaryOutcome,
    VaisResponseError,
    _MARKER_RE,
    _MAX_RESULTS,
    _MAX_SEGMENTS_PER_RESULT,
    _MAX_SNIPPETS,
    _MAX_TEXT_CHARS,
    _UPLOAD_FILE_PREFIX_RE,
    _UPLOAD_WS_RE,
    _cited_ranks,
    _clean_doc_name,
    _hit,
    _int_page,
    _reference,
    _segment,
    build_search_body,
    build_vais_acl_filter as _sdk_build_vais_acl_filter,
    hit_payload,
    parse_search_response,
    parse_summary,
    redact_vais_uri,
    segment_chunks,
    solicitation_of,
)


def build_vais_acl_filter(
    caller_groups: Sequence[str] | None,
    *,
    workspace_id: str | None = None,
) -> str | None:
    """Build an allow-listed Discovery Engine filter expression combining optional workspace_id and allowed_groups."""
    if workspace_id is not None and workspace_id.strip():
        ws = workspace_id.strip()
        if not _UPLOAD_WS_RE.fullmatch(ws):
            raise ValueError(f"workspace_id must match {_UPLOAD_WS_RE.pattern}, got {workspace_id!r}")
    return _sdk_build_vais_acl_filter(
        caller_groups,
        workspace_id=workspace_id,
        allowed_groups=VALID_ACL_GROUPS,
    )


__all__ = [
    "BBOX_SOURCE",
    "LAYOUT_SOURCE",
    "SearchHit",
    "SearchOutcome",
    "Segment",
    "SummaryOutcome",
    "VaisResponseError",
    "build_search_body",
    "build_vais_acl_filter",
    "hit_payload",
    "parse_search_response",
    "parse_summary",
    "redact_vais_uri",
    "segment_chunks",
    "solicitation_of",
]
