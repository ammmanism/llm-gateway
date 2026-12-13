"""Distributed two-tier semantic cache (Redis L1/L2 + in-memory backends)."""

from gateway.cache.backend import (
    CachedResponse,
    SemanticCacheBackend,
    SemanticHit,
    cosine,
    exact_hash,
    normalize_embedding,
    temperature_bucket,
)
from gateway.cache.http_pool import (
    aclose_shared_http_client,
    get_shared_http_client,
)
from gateway.cache.memory_cache import InMemorySemanticCache
from gateway.cache.redis_vector_cache import RedisSemanticCache
from gateway.cache.serde import BACKEND as SERDE_BACKEND
from gateway.cache.serde import dumps_canonical, loads
from gateway.cache.stream_cache import (
    StreamingCacheWriter,
    replay_sse,
    sse_content,
    x_cache_header,
)

__all__ = [
    "SERDE_BACKEND",
    "CachedResponse",
    "InMemorySemanticCache",
    "RedisSemanticCache",
    "SemanticCacheBackend",
    "SemanticHit",
    "StreamingCacheWriter",
    "aclose_shared_http_client",
    "cosine",
    "dumps_canonical",
    "exact_hash",
    "get_shared_http_client",
    "loads",
    "normalize_embedding",
    "replay_sse",
    "sse_content",
    "temperature_bucket",
    "x_cache_header",
]
