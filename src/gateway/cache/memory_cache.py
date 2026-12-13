"""Offline in-memory semantic cache backend (zero external dependencies).

Deterministic cosine scan over per-namespace partitions, driven by an
injectable monotonic clock for TTL tests. This is the backend for unit
tests and hard-negative threshold sweeps where Redis is unavailable.
"""

import time
from collections.abc import Callable

from gateway.cache.backend import (
    CachedResponse,
    Embedding,
    SemanticHit,
    cosine,
    normalize_embedding,
)


class InMemorySemanticCache:
    """L1 exact dict + L2 partitioned cosine scan, single process."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        max_entries_per_namespace: int = 10_000,
    ):
        self._clock = clock or time.monotonic
        self._max = max_entries_per_namespace
        self._exact: dict[tuple[str, str], tuple[CachedResponse, float]] = {}
        self._semantic: dict[
            str, list[tuple[tuple[float, ...], CachedResponse, float]]
        ] = {}

    def _expired(self, expires_at: float) -> bool:
        return self._clock() >= expires_at

    async def get_exact(self, namespace: str, key: str) -> CachedResponse | None:
        entry = self._exact.get((namespace, key))
        if entry is None:
            return None
        value, expires_at = entry
        if self._expired(expires_at):
            del self._exact[(namespace, key)]
            return None
        return value

    async def set_exact(
        self, namespace: str, key: str, value: CachedResponse, ttl_seconds: int = 3600
    ) -> None:
        self._exact[(namespace, key)] = (value, self._clock() + ttl_seconds)

    async def store_semantic(
        self,
        namespace: str,
        embedding: Embedding,
        value: CachedResponse,
        ttl_seconds: int = 3600,
    ) -> None:
        entries = self._semantic.setdefault(namespace, [])
        entries.append(
            (normalize_embedding(embedding), value, self._clock() + ttl_seconds)
        )
        if len(entries) > self._max:
            del entries[: len(entries) - self._max]

    async def search_semantic(
        self, namespace: str, embedding: Embedding, threshold: float = 0.85
    ) -> SemanticHit | None:
        query = normalize_embedding(embedding)
        best: SemanticHit | None = None
        live = []
        for vec, response, expires_at in self._semantic.get(namespace, []):
            if self._expired(expires_at):
                continue
            live.append((vec, response, expires_at))
            if len(vec) != len(query):
                continue
            similarity = cosine(query, vec)
            if similarity >= threshold and (
                best is None or similarity > best.similarity
            ):
                best = SemanticHit(response, similarity)
        if namespace in self._semantic:
            self._semantic[namespace] = live  # prune expired lazily
        return best
