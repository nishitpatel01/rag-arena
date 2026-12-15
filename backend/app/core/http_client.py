"""Thread-safe pooled HTTP/2 client backed by ``rag_composer.clients.ClientRegistry``.

Reuses a single process-wide ``ClientRegistry`` and its ``httpx.Client`` connection pool (HTTP/2 enabled automatically
when ``h2`` is installed) so repeated outbound Google Cloud / Vertex AI REST calls share TLS sessions and keep-alive
sockets across threads.

Mock-compatibility invariant: original ``httpx.post`` / ``httpx.get`` / ``httpx.request`` references are captured
at import time. Whenever a unit test patches ``httpx.post`` / ``httpx.get`` / ``httpx.request`` (including via
``patch("app...httpx.post")``), ``pooled_post`` / ``pooled_get`` / ``pooled_request`` / ``pooled_send`` detect the
patched callable and delegate to it so existing offline tests keep working unchanged.
"""

from __future__ import annotations

import atexit
import importlib.util
import threading
from typing import Any

import httpx

from rag_composer.clients.registry import DEFAULT_LIMITS, ClientRegistry

_SHARED_REGISTRY_PROJECT_ID = "rag-arena-shared"

_ORIG_HTTPX_POST = httpx.post
_ORIG_HTTPX_GET = httpx.get
_ORIG_HTTPX_REQUEST = httpx.request

_CLIENT_LOCK = threading.Lock()
_REGISTRY: ClientRegistry | None = None


def h2_available() -> bool:
    """Return True when the optional ``h2`` HTTP/2 transport dependency is importable."""
    return importlib.util.find_spec("h2") is not None


def get_client_registry() -> ClientRegistry:
    """Return the lazily constructed, thread-safe process-wide ``rag_composer.ClientRegistry``."""
    global _REGISTRY
    with _CLIENT_LOCK:
        if _REGISTRY is None:
            _REGISTRY = ClientRegistry(
                project_id=_SHARED_REGISTRY_PROJECT_ID,
                limits=DEFAULT_LIMITS,
                http2=h2_available(),
            )
        return _REGISTRY


def get_http_client() -> httpx.Client:
    """Return the lazily constructed, thread-safe process-wide ``httpx.Client`` from ``ClientRegistry``."""
    return get_client_registry().http_client


def close_http_client() -> None:
    """Close and clear the shared ``ClientRegistry`` (safe to call repeatedly on shutdown or in tests)."""
    global _REGISTRY
    with _CLIENT_LOCK:
        registry = _REGISTRY
        _REGISTRY = None
    if registry is not None:
        registry.close()


atexit.register(close_http_client)


def pooled_post(
    url: str | httpx.URL,
    *,
    client: httpx.Client | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """POST via the shared pooled client, or an explicit ``client``, honoring patched ``httpx.post`` in tests."""
    if client is not None:
        return client.post(url, **kwargs)
    if httpx.post is not _ORIG_HTTPX_POST:
        return httpx.post(url, **kwargs)
    return get_http_client().post(url, **kwargs)


def pooled_get(
    url: str | httpx.URL,
    *,
    client: httpx.Client | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """GET via the shared pooled client, or an explicit ``client``, honoring patched ``httpx.get`` in tests."""
    if client is not None:
        return client.get(url, **kwargs)
    if httpx.get is not _ORIG_HTTPX_GET:
        return httpx.get(url, **kwargs)
    return get_http_client().get(url, **kwargs)


def pooled_request(
    method: str,
    url: str | httpx.URL,
    *,
    client: httpx.Client | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """Issue a REST call via the shared pooled client (or explicit ``client``), honoring patched ``httpx.request``."""
    if client is not None:
        return client.request(method, url, **kwargs)
    if httpx.request is not _ORIG_HTTPX_REQUEST:
        return httpx.request(method, url, **kwargs)
    return get_http_client().request(method, url, **kwargs)


def pooled_send(
    method: str,
    url: str | httpx.URL,
    *,
    client: httpx.Client | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """``rag_composer`` ``SyncSendFn`` adapter honoring patched ``httpx.post`` / ``httpx.get`` / ``httpx.request``."""
    upper = method.upper()
    if client is None:
        if upper == "POST" and httpx.post is not _ORIG_HTTPX_POST:
            return httpx.post(url, **kwargs)
        if upper == "GET" and httpx.get is not _ORIG_HTTPX_GET:
            return httpx.get(url, **kwargs)
    return pooled_request(upper, url, client=client, **kwargs)


__all__ = [
    "ClientRegistry",
    "DEFAULT_LIMITS",
    "close_http_client",
    "get_client_registry",
    "get_http_client",
    "h2_available",
    "pooled_get",
    "pooled_post",
    "pooled_request",
    "pooled_send",
]
