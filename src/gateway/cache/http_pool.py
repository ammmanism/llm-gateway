"""Shared pooled httpx client for hot-path upstream calls.

A single process-wide ``AsyncClient`` with explicit connection limits
avoids per-request client construction (TLS/handshake churn) and bounds
upstream connection fan-out. Ownership: callers must NOT close the
shared client per request; ``aclose_shared_http_client`` is for test
teardown and FastAPI lifespan shutdown (call it in ``finally:``).
"""

import httpx

_client: httpx.AsyncClient | None = None

DEFAULT_LIMITS = httpx.Limits(
    max_connections=100, max_keepalive_connections=20, keepalive_expiry=30.0
)


def get_shared_http_client(limits: httpx.Limits | None = None) -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(limits=limits or DEFAULT_LIMITS)
    return _client


async def aclose_shared_http_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None
