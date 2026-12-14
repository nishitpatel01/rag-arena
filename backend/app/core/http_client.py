"""Thread-safe pooled HTTP/2 client for outbound Google Cloud / Vertex AI REST calls.

Reuses a single process-wide ``httpx.Client`` connection pool (HTTP/2 enabled automatically when ``h2`` is
installed) so repeated REST calls share TLS sessions and keep-alive sockets across threads.

Mock-compatibility invariant: original ``httpx.post`` / ``httpx.get`` / ``httpx.request`` references are captured
at import time. Whenever a unit test patches ``httpx.post`` / ``httpx.get`` / ``httpx.request`` (including via
``patch("app...httpx.post")``), ``pooled_post`` / ``pooled_get`` / ``pooled_request`` detect the patched callable
and delegate to it so existing offline tests keep working unchanged.
"""

from __future__ import annotations

import atexit
import importlib.util
import threading
from typing import Any

import httpx

DEFAULT_LIMITS = httpx.Limits(
    max_connections=32,
    max_keepalive_connections=16,
    keepalive_expiry=60.0,
)

_ORIG_HTTPX_POST = httpx.post
_ORIG_HTTPX_GET = httpx.get
_ORIG_HTTPX_REQUEST = httpx.request

_CLIENT_LOCK = threading.Lock()
_HTTP_CLIENT: httpx.Client | None = None


def h2_available() -> bool:
    """Return True when the optional ``h2`` HTTP/2 transport dependency is importable."""
    return importlib.util.find_spec("h2") is not None


def get_http_client() -> httpx.Client:
    """Return the lazily constructed, thread-safe process-wide ``httpx.Client``."""
    global _HTTP_CLIENT
    with _CLIENT_LOCK:
        if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT = httpx.Client(http2=h2_available(), limits=DEFAULT_LIMITS)
        return _HTTP_CLIENT


def close_http_client() -> None:
    """Close and clear the shared ``httpx.Client`` (safe to call repeatedly on shutdown or in tests)."""
    global _HTTP_CLIENT
    with _CLIENT_LOCK:
        client = _HTTP_CLIENT
        _HTTP_CLIENT = None
    if client is not None and not client.is_closed:
        client.close()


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


__all__ = [
    "DEFAULT_LIMITS",
    "close_http_client",
    "get_http_client",
    "h2_available",
    "pooled_get",
    "pooled_post",
    "pooled_request",
]
