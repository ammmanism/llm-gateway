"""Distributed two-tier semantic cache verification (PR #7).

Offline via fakeredis + the in-memory backend: L1 exact hits, L2
semantic hits, strict org:team isolation, SSE store + replay ending in
[DONE], multi-replica shared state, and hard-negative non-collision.
"""

import hashlib
import json
import math

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis

from gateway.cache import (
    CachedResponse,
    InMemorySemanticCache,
    RedisSemanticCache,
    StreamingCacheWriter,
    aclose_shared_http_client,
    exact_hash,
    get_shared_http_client,
    normalize_embedding,
    replay_sse,
    temperature_bucket,
)
from gateway.cache.backend import cosine

NS_A = "org-acme:team-platform"
NS_B = "org-globex:team-platform"
PROMPT = "summarize the refund policy for annual plans"
MESSAGES = [{"role": "user", "content": PROMPT}]


def embed_for(text: str, dim: int = 32):
    """Same deterministic token-hashing scheme as the bench."""
    vec = [0.0] * dim
    for token in text.lower().split():
        digest = hashlib.sha256(token.encode()).digest()
        vec[int.from_bytes(digest[:2], "little") % dim] += 1.0
    return normalize_embedding(vec)


@pytest_asyncio.fixture
async def redis_client():
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def response():
    return CachedResponse(
        content="refund policy: 30 days",
        model="mock-model",
        prompt_tokens=7,
        completion_tokens=4,
    )


def test_exact_hash_canonicalization():
    assert temperature_bucket(0.7) == temperature_bucket(0.74) == "0.7"
    h1 = exact_hash("mock-model", 0.7, MESSAGES)
    h2 = exact_hash("mock-model", 0.74, MESSAGES)  # same bucket
    h3 = exact_hash(
        "mock-model", 0.7, [{"role": "user", "content": PROMPT, "name": "ignored"}]
    )  # extra keys dropped
    h4 = exact_hash("mock-model", 0.9, MESSAGES)  # different bucket
    h5 = exact_hash("other-model", 0.7, MESSAGES)
    assert h1 == h2 == h3
    assert h1 != h4 and h1 != h5


@pytest.mark.asyncio
async def test_redis_l1_exact_hit_and_namespacing(redis_client, response):
    cache = RedisSemanticCache(redis_client)
    key = exact_hash("mock-model", 0.7, MESSAGES)
    assert await cache.get_exact(NS_A, key) is None
    await cache.set_exact(NS_A, key, response)
    hit = await cache.get_exact(NS_A, key)
    assert hit is not None and hit.content == response.content
    # Raw storage is namespaced by org:team.
    keys = await redis_client.keys("*")
    assert any(k.startswith(f"cache:v2:l1:{NS_A}:") for k in keys)


@pytest.mark.asyncio
async def test_cross_tenant_isolation_l1_and_l2(redis_client, response):
    cache = RedisSemanticCache(redis_client)
    key = exact_hash("mock-model", 0.7, MESSAGES)
    emb = embed_for(PROMPT)
    await cache.set_exact(NS_A, key, response)
    await cache.store_semantic(NS_A, emb, response)

    # Org B with the identical prompt/embedding gets nothing.
    assert await cache.get_exact(NS_B, key) is None
    assert await cache.search_semantic(NS_B, emb, threshold=0.5) is None
    # Org A still hits both tiers.
    assert await cache.get_exact(NS_A, key) is not None
    assert await cache.search_semantic(NS_A, emb, threshold=0.5) is not None


@pytest.mark.asyncio
async def test_redis_l2_semantic_hit_and_hard_negative(redis_client, response):
    cache = RedisSemanticCache(redis_client)
    await cache.store_semantic(NS_A, embed_for(PROMPT), response)
    paraphrase = "summarize the refund policy for yearly plans"
    hit = await cache.search_semantic(NS_A, embed_for(paraphrase), threshold=0.80)
    assert hit is not None and hit.similarity >= 0.80
    hard_negative = "annual revenue report summary"
    assert (
        await cache.search_semantic(NS_A, embed_for(hard_negative), threshold=0.90)
        is None
    )


@pytest.mark.asyncio
async def test_multi_replica_shared_state(redis_client, response):
    replica_a = RedisSemanticCache(redis_client)
    replica_b = RedisSemanticCache(redis_client)
    key = exact_hash("mock-model", 0.7, MESSAGES)
    emb = embed_for(PROMPT)
    await replica_a.set_exact(NS_A, key, response)
    await replica_a.store_semantic(NS_A, emb, response)
    # Replica B (separate instance, same Redis) sees both tiers.
    assert (await replica_b.get_exact(NS_A, key)).content == response.content
    hit = await replica_b.search_semantic(NS_A, emb, threshold=0.9)
    assert hit is not None and hit.response.content == response.content


@pytest.mark.asyncio
async def test_memory_backend_isolation_and_ttl(response):
    clock = [100.0]
    cache = InMemorySemanticCache(clock=lambda: clock[0])
    key = exact_hash("mock-model", 0.7, MESSAGES)
    emb = embed_for(PROMPT)
    await cache.set_exact(NS_A, key, response, ttl_seconds=10)
    await cache.store_semantic(NS_A, emb, response, ttl_seconds=10)
    assert await cache.get_exact(NS_A, key) is not None
    assert await cache.get_exact(NS_B, key) is None
    assert await cache.search_semantic(NS_B, emb, threshold=0.5) is None
    clock[0] += 11  # TTL expiry
    assert await cache.get_exact(NS_A, key) is None
    assert await cache.search_semantic(NS_A, emb, threshold=0.5) is None


@pytest.mark.asyncio
async def test_streaming_store_and_sse_replay(redis_client):
    cache = RedisSemanticCache(redis_client)
    key = exact_hash("mock-model", 0.7, MESSAGES)
    full = "hello brave new world"

    def chunk(text, finish=None):
        payload = {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}
        return f"data: {json.dumps(payload)}\n\n"

    async def upstream():
        yield chunk("hello ")
        yield chunk("brave ")
        yield chunk("new world")
        yield chunk("", "stop")
        yield "data: [DONE]\n\n"

    writer = StreamingCacheWriter(
        cache, NS_A, key, embedding=embed_for(PROMPT), model="mock-model"
    )
    delivered = [c async for c in writer.wrap(upstream())]
    assert delivered[-1].startswith("data: [DONE]")
    assert writer.stored
    stored = await cache.get_exact(NS_A, key)
    assert stored is not None and stored.content == full

    replayed = [c async for c in replay_sse(stored, model="mock-model")]
    assert replayed[-1] == "data: [DONE]\n\n"
    joined = "".join(
        json.loads(line[6:])["choices"][0]["delta"].get("content", "")
        for chunk_text in replayed
        if chunk_text.startswith("data: {")
        for line in [chunk_text.strip()]
    )
    assert joined == full
    usage_chunks = [c for c in replayed if '"usage"' in c]
    assert len(usage_chunks) == 1


@pytest.mark.asyncio
async def test_aborted_stream_is_not_cached(redis_client):
    cache = RedisSemanticCache(redis_client)
    key = exact_hash("mock-model", 0.7, MESSAGES)

    async def upstream():
        yield 'data: {"choices": [{"delta": {"content": "partial"}}]}\n\n'
        yield "more"  # pragma: no cover - client leaves first

    writer = StreamingCacheWriter(cache, NS_A, key, model="mock-model")
    stream = writer.wrap(upstream())
    await anext(stream)
    await stream.aclose()
    assert not writer.stored
    assert await cache.get_exact(NS_A, key) is None


@pytest.mark.asyncio
async def test_shared_http_client_pooling():
    try:
        first = get_shared_http_client()
        second = get_shared_http_client()
        assert first is second  # one pooled client, reused
        limits = first._transport._pool._max_connections  # type: ignore[attr-defined]
        assert limits == 100
    finally:
        await aclose_shared_http_client()
    assert get_shared_http_client() is not first
    await aclose_shared_http_client()


def test_cosine_basics():
    assert cosine((1.0, 0.0), (1.0, 0.0)) == pytest.approx(1.0)
    assert cosine(normalize_embedding((3.0, 4.0)), (1.0, 0.0)) == pytest.approx(0.6)
    assert math.isfinite(cosine((0.0, 0.0), (1.0, 0.0)))
