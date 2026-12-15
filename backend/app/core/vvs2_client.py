"""Vertex AI Vector Search 2.0 REST v1beta client, delegated to ``rag_composer.clients.vvs2``."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

import httpx

from app.core.acl import allowed_groups_for_doc
from app.core.config import ArenaSettings
from app.core.gcp_clients import get_access_token
from app.core.http_client import pooled_send
from app.recording.redaction import redact_text, redaction_tokens
from rag_composer.clients.vvs2 import (
    BACKOFF_BASE_SECONDS,
    MAX_ATTEMPTS,
    MAX_SPARSE_DIMENSIONS,
    RETRYABLE_STATUS,
    VVS2_API_VERSION,
    VVS2_HOST,
    VectorSearchV2Client,
    Vvs2HttpError,
    Vvs2Resources as _BaseVvs2Resources,
    _ID_RE,
    _LOCATION_RE,
    batch_search_body,
    build_sparse_token_embedding,
    collection_body,
    data_object_id,
    data_object_request as _base_data_object_request,
    dense_scann_index_body,
)

TransportFn = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]]


@dataclass(frozen=True)
class Vvs2Resources(_BaseVvs2Resources):
    """``rag_composer.Vvs2Resources`` with ``ArenaSettings`` factory and Arena-specific validation messages."""

    @classmethod
    def from_settings(cls, settings: ArenaSettings) -> "Vvs2Resources":
        if not isinstance(settings, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance")
        project = settings.gcp_project_id.strip()
        location = settings.vvs2_location.strip()
        collection = settings.vvs2_collection.strip()
        index_id = settings.vvs2_index_id.strip()
        if not project:
            raise ValueError("GCP_PROJECT_ID is required for Vector Search 2.0")
        if not _LOCATION_RE.fullmatch(location):
            raise ValueError(
                f"VVS2_LOCATION must be a regional location (e.g. 'us-central1', never 'global'), got {location!r}"
            )
        if not collection or not _ID_RE.fullmatch(collection):
            raise ValueError(
                "VVS2_COLLECTION is not configured or invalid — set VVS2_COLLECTION (matching [a-z][a-z0-9-]{0,62}) "
                "via scripts/ephemeral_vvs2.sh --up or use DEMO_MODE=replay"
            )
        if not index_id or not _ID_RE.fullmatch(index_id):
            raise ValueError(f"VVS2_INDEX_ID must match [a-z][a-z0-9-]{{0,62}}, got {index_id!r}")
        return cls(project_id=project, location=location, collection_id=collection, index_id=index_id)


def data_object_request(
    *,
    collection_name: str,
    chunk_row: dict[str, Any],
    dense_embedding: list[float],
) -> dict[str, Any]:
    """Build a ``CreateDataObjectRequest`` using RAG Arena's default ``SOLICITATION`` doc_type and ACL policy."""
    doc_name = str(chunk_row.get("doc_name") or "")
    doc_type = str(chunk_row.get("doc_type") or "SOLICITATION")
    normalized_row = {**chunk_row, "doc_type": doc_type}
    return _base_data_object_request(
        collection_name=collection_name,
        chunk_row=normalized_row,
        dense_embedding=dense_embedding,
        default_allowed_groups=allowed_groups_for_doc(doc_name, doc_type),
    )


def _adapt_transport(transport: TransportFn) -> Callable[..., httpx.Response]:
    def _send(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        timeout: float | httpx.Timeout | None = None,
        **_kwargs: Any,
    ) -> httpx.Response:
        if isinstance(timeout, httpx.Timeout):
            raw_timeout = timeout.read if timeout.read is not None else (timeout.connect or 30.0)
        else:
            raw_timeout = float(timeout) if timeout is not None else 30.0
        status, raw = transport(method, url, dict(headers or {}), content, float(raw_timeout))
        return httpx.Response(status, content=raw, request=httpx.Request(method, url))

    return _send


class Vvs2Client:
    """``ArenaSettings``-configured adapter over ``rag_composer.VectorSearchV2Client``."""

    def __init__(
        self,
        settings: ArenaSettings,
        *,
        token_provider: Callable[[], str] | None = None,
        transport: TransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not isinstance(settings, ArenaSettings):
            raise TypeError("settings must be an ArenaSettings instance")
        self.settings = settings
        self._tokens = redaction_tokens(settings)
        self._has_project = bool(settings.gcp_project_id.strip())
        project_id = settings.gcp_project_id.strip() or "unconfigured-project"
        raw_loc = settings.vvs2_location.strip()
        location = raw_loc if _LOCATION_RE.fullmatch(raw_loc) else "us-central1"
        send_fn = _adapt_transport(transport) if transport is not None else pooled_send

        outer = self

        class _ArenaVvs2Client(VectorSearchV2Client):
            def _headers_from_token(self, token: str) -> dict[str, str]:
                headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                if outer._has_project:
                    headers["x-goog-user-project"] = project_id
                return headers

            def _redact(self, message: str) -> str:
                return outer._redact(message)

        self._client = _ArenaVvs2Client(
            project_id=project_id,
            location=location,
            token_provider=token_provider or (lambda: get_access_token(settings)),
            timeout_seconds=float(settings.vvs2_timeout_seconds),
            send=send_fn,
            sleep=sleep_fn,
        )

    def _redact(self, message: str) -> str:
        return redact_text(message, self._tokens)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Issue one v1beta REST call with bounded retries; returns ``(json_dict, attempts)``."""
        return self._client.request(
            method,
            path,
            params=params,
            json_body=json_body,
            timeout_seconds=timeout_seconds,
        )

    def wait_operation(
        self,
        operation_name: str,
        *,
        timeout_seconds: float = 900.0,
        poll_interval_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Poll a ``GoogleLongrunningOperation`` until ``done`` within ``timeout_seconds``."""
        return self._client.wait_operation(
            operation_name,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "MAX_ATTEMPTS",
    "MAX_SPARSE_DIMENSIONS",
    "RETRYABLE_STATUS",
    "TransportFn",
    "VVS2_API_VERSION",
    "VVS2_HOST",
    "VectorSearchV2Client",
    "Vvs2Client",
    "Vvs2HttpError",
    "Vvs2Resources",
    "batch_search_body",
    "build_sparse_token_embedding",
    "collection_body",
    "data_object_id",
    "data_object_request",
    "dense_scann_index_body",
]
