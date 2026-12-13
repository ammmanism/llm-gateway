"""Distributed Redis L1 + L2 semantic cache backend.

L1: exact-hash string keys with TTL — a single GET on the hit path.
L2: embeddings + responses in per-tenant Redis hashes indexed by a
sorted set. When ``use_vector_search`` is set and Redis Stack is present
the backend attempts a RediSearch KNN query; any failure (module absent,
index missing, parse error) falls back to a partitioned cosine scan over
the tenant's recent entries, so stock ``redis:7-alpine`` works unchanged
and multiple replicas share identical state through the one Redis.

Keys are always ``cache:v2:{l1|l2}:{namespace}:...`` where namespace is
``org_id:team_id`` — cross-tenant reads are structurally impossible.
"""

import time
import uuid

from gateway.cache.backend import (
    CachedResponse,
    Embedding,
    SemanticHit,
    cosine,
    normalize_embedding,
)
from gateway.cache.serde import dumps_canonical, loads


class RedisSemanticCache:
    def __init__(
        self,
        redis_client,
        default_ttl_seconds: int = 3600,
        max_scan: int = 200,
        use_vector_search: bool = False,
    ):
        self.redis = redis_client
        self.default_ttl_seconds = default_ttl_seconds
        self.max_scan = max_scan
        self.use_vector_search = use_vector_search

    # --------------------------------------------------------------- keys
    @staticmethod
    def _l1_key(namespace: str, key: str) -> str:
        return f"cache:v2:l1:{namespace}:{key}"

    @staticmethod
    def _index_key(namespace: str) -> str:
        return f"cache:v2:l2:{namespace}:idx"

    @staticmethod
    def _entry_key(namespace: str, entry_id: str) -> str:
        return f"cache:v2:l2:{namespace}:entry:{entry_id}"

    # ---------------------------------------------------------------- L1
    async def get_exact(self, namespace: str, key: str) -> CachedResponse | None:
        raw = await self.redis.get(self._l1_key(namespace, key))
        if raw is None:
            return None
        return CachedResponse.from_dict(loads(raw))

    async def set_exact(
        self,
        namespace: str,
        key: str,
        value: CachedResponse,
        ttl_seconds: int | None = None,
    ) -> None:
        ttl = self.default_ttl_seconds if ttl_seconds is None else ttl_seconds
        await self.redis.set(
            self._l1_key(namespace, key),
            dumps_canonical(value.to_dict()).decode("utf-8"),
            ex=ttl,
        )

    # ---------------------------------------------------------------- L2
    async def store_semantic(
        self,
        namespace: str,
        embedding: Embedding,
        value: CachedResponse,
        ttl_seconds: int | None = None,
    ) -> None:
        ttl = self.default_ttl_seconds if ttl_seconds is None else ttl_seconds
        entry_id = uuid.uuid4().hex
        entry_key = self._entry_key(namespace, entry_id)
        await self.redis.hset(
            entry_key,
            mapping={
                "embedding": dumps_canonical(
                    list(normalize_embedding(embedding))
                ).decode("utf-8"),
                "value": dumps_canonical(value.to_dict()).decode("utf-8"),
            },
        )
        await self.redis.zadd(self._index_key(namespace), {entry_id: time.time()})
        await self.redis.expire(entry_key, ttl)
        await self.redis.expire(self._index_key(namespace), ttl * 2)

    async def search_semantic(
        self, namespace: str, embedding: Embedding, threshold: float = 0.85
    ) -> SemanticHit | None:
        if self.use_vector_search:
            hit = await self._ft_search(namespace, embedding, threshold)
            if hit is not None:
                return hit
        return await self._cosine_scan(namespace, embedding, threshold)

    async def _cosine_scan(
        self, namespace: str, embedding: Embedding, threshold: float
    ) -> SemanticHit | None:
        query = normalize_embedding(embedding)
        ids = await self.redis.zrevrange(
            self._index_key(namespace), 0, self.max_scan - 1
        )
        if not ids:
            return None
        pipe = self.redis.pipeline()
        for entry_id in ids:
            entry_id = entry_id.decode() if isinstance(entry_id, bytes) else entry_id
            pipe.hgetall(self._entry_key(namespace, str(entry_id)))
        best: SemanticHit | None = None
        for raw_entry in await pipe.execute():
            if not raw_entry:
                continue
            vec = loads(raw_entry["embedding"])
            if len(vec) != len(query):
                continue
            similarity = cosine(query, normalize_embedding(vec))
            if similarity >= threshold and (
                best is None or similarity > best.similarity
            ):
                best = SemanticHit(
                    CachedResponse.from_dict(loads(raw_entry["value"])), similarity
                )
        return best

    async def _ft_search(
        self, namespace: str, embedding: Embedding, threshold: float
    ) -> SemanticHit | None:
        """Best-effort RediSearch KNN; any error falls back to cosine scan."""
        try:
            index = "cache-v2-" + namespace.replace(":", "-")
            try:
                await self.redis.execute_command("FT.INFO", index)
            except Exception:  # noqa: BLE001 - create-or-fallback below
                prefix = f"cache:v2:l2:{namespace}:entry:"
                await self.redis.execute_command(
                    "FT.CREATE",
                    index,
                    "ON",
                    "HASH",
                    "PREFIX",
                    "1",
                    prefix,
                    "SCHEMA",
                    "embedding",
                    "VECTOR",
                    "HNSW",
                    "6",
                    "TYPE",
                    "FLOAT32",
                    "DIM",
                    str(len(embedding)),
                    "DISTANCE_METRIC",
                    "COSINE",
                )
            blob = b"".join(
                int(x * 10**6).to_bytes(4, "little", signed=True)
                for x in normalize_embedding(embedding)
            )
            result = await self.redis.execute_command(
                "FT.SEARCH",
                index,
                "*=>[KNN 10 @embedding $BLOB AS dist]",
                "RETURN",
                "2",
                "value",
                "dist",
                "DIALECT",
                "2",
                "PARAMS",
                "2",
                "BLOB",
                blob,
            )
            # Result shape: [count, key, [field, value, ...], ...]
            for i in range(1, len(result) - 1, 2):
                fields = result[i + 1]
                field_map = {
                    fields[j]: fields[j + 1] for j in range(0, len(fields) - 1, 2)
                }
                dist = float(field_map.get("dist", 1.0))
                similarity = 1.0 - dist
                if similarity >= threshold:
                    return SemanticHit(
                        CachedResponse.from_dict(loads(field_map["value"])), similarity
                    )
            return None
        except Exception:  # noqa: BLE001 - RediSearch absent -> scan fallback
            return None
