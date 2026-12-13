"""Cache-v2 sweep: thresholds × precision/FP × L1/L2 latency × replicas.

Reproducible hard-negative sweep over the distributed Redis backend
(shared FakeRedis plays the role of one Redis serving two replicas):
exact-hash L1 latency, cosine-scan L2 latency, precision and
false-positive collision rate per threshold, and multi-replica hit
consistency. Writes benchmarks/results/semantic_cache_v2.csv.

Run: python benchmarks/bench_cache_v2.py
"""

import argparse
import asyncio
import csv
import re
import time
from pathlib import Path

from fakeredis.aioredis import FakeRedis

from gateway.cache.backend import CachedResponse, exact_hash, normalize_embedding
from gateway.cache.redis_vector_cache import RedisSemanticCache

PROTOTYPE = "summarize the refund policy for annual plans"
PARAPHRASES = [
    "summarize the refund policy for yearly plans",
    "please summarize the refund policy for annual plans",
    "summarize our refund policy for annual plans",
    "summarize the yearly refund policy for plans",
]
HARD_NEGATIVES = [
    "summarize the refund policy for monthly plans",
    "cancel my annual plan subscription",
    "annual revenue report summary",
    "refund status for order 4821",
    "summarize the shipping policy for annual plans",
]
THRESHOLDS = [0.80, 0.85, 0.90, 0.95]
NS = "org-acme:team-platform"


_VOCAB = sorted(
    {
        token
        for text in [PROTOTYPE, *PARAPHRASES, *HARD_NEGATIVES]
        for token in re.findall(r"[a-z0-9]+", text.lower())
    }
)
_VOCAB_INDEX = {token: i for i, token in enumerate(_VOCAB)}


def embed(text: str) -> tuple[float, ...]:
    """Deterministic bag-of-words embedder over the sweep vocabulary.

    Cosine then equals token-overlap similarity, which makes the
    threshold sweep interpretable (and mirrors what a real embedding
    model's hard-negative behaviour looks like at each operating point).
    """
    vec = [0.0] * len(_VOCAB)
    for token in re.findall(r"[a-z0-9]+", text.lower()):
        idx = _VOCAB_INDEX.get(token)
        if idx is not None:
            vec[idx] += 1.0
    return normalize_embedding(vec)


def _p99(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]


async def timeit_ms(fn, iterations: int) -> float:
    for _ in range(20):  # warmup: interpreter/JIT/first-touch effects excluded
        await fn()
    samples = []
    for _ in range(iterations):
        started = time.perf_counter_ns()
        await fn()
        samples.append((time.perf_counter_ns() - started) / 1e6)
    return _p99(samples)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="benchmarks/results/semantic_cache_v2.csv")
    parser.add_argument("--thresholds", default=",".join(str(t) for t in THRESHOLDS))
    args = parser.parse_args()
    thresholds = [float(t) for t in args.thresholds.split(",") if t.strip()]

    redis_client = FakeRedis(decode_responses=True)
    try:
        replica_a = RedisSemanticCache(redis_client)
        replica_b = RedisSemanticCache(redis_client)  # second gateway instance
        messages = [{"role": "user", "content": PROTOTYPE}]
        key = exact_hash("mock-model", 0.7, messages)
        response = CachedResponse(
            content="refund policy summary", model="mock-model", completion_tokens=4
        )
        await replica_a.set_exact(NS, key, response)
        await replica_a.store_semantic(NS, embed(PROTOTYPE), response)

        # Multi-replica consistency: B reads everything A wrote.
        exact_hit = await replica_b.get_exact(NS, key) is not None
        semantic_hit = (
            await replica_b.search_semantic(NS, embed(PARAPHRASES[0]), 0.80) is not None
        )
        replica_rate = (int(exact_hit) + int(semantic_hit)) / 2

        l1_p99 = await timeit_ms(lambda: replica_a.get_exact(NS, key), 1000)
        l2_p99 = await timeit_ms(
            lambda: replica_a.search_semantic(NS, embed(PARAPHRASES[0]), 0.85), 300
        )

        async def count_hits(texts, threshold):
            hits = 0
            for text in texts:
                if (
                    await replica_a.search_semantic(NS, embed(text), threshold)
                    is not None
                ):
                    hits += 1
            return hits

        rows = []
        for threshold in thresholds:
            tp = await count_hits(PARAPHRASES, threshold)
            fp = await count_hits(HARD_NEGATIVES, threshold)
            precision = tp / (tp + fp) if (tp + fp) else 1.0
            rows.append(
                {
                    "threshold": threshold,
                    "precision": round(precision, 4),
                    "recall": round(tp / len(PARAPHRASES), 4),
                    "fp_collision_rate": round(fp / len(HARD_NEGATIVES), 4),
                    "l1_p99_ms": round(l1_p99, 4),
                    "l2_p99_ms": round(l2_p99, 4),
                    "replica_hit_rate": replica_rate,
                }
            )
            print(rows[-1])
    finally:
        await redis_client.aclose()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {out}")


if __name__ == "__main__":
    asyncio.run(main())
