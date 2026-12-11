"""Pure-Python load-test runner (no k6 required): `make loadtest` equivalent.

Reproduces the k6 scenario mix (benchmarks/loadtest_k6.js) against an
in-process harness composed from the real gateway modules — Lua token
bucket limiter, circuit-breaker router, semantic cache — fronting mock
upstreams. Use ``--base-url http://localhost:8000`` to run the same
scenarios against a live stack (`docker compose up`) instead.

Writes benchmarks/results/loadtest_summary.json + loadtest_timeseries.csv.
Gateway overhead is measured as handler time excluding upstream mock
latency, so the <5ms SLO line in the plot is an honest subtraction,
not total RTT.
"""

import argparse
import asyncio
import contextvars
import csv
import json
import time
from dataclasses import dataclass
from pathlib import Path

from fakeredis.aioredis import FakeRedis

from gateway.middleware.rate_limit import LuaTokenBucketLimiter
from gateway.resilience.router import ProviderRouter

SEEDED = "Summarize the refund policy for annual plans"
PARAPHRASES = [
    "Summarize the refund policy for yearly plans",
    "Please summarize the refund policy for annual plans",
    "Summarize our refund policy for annual plans",
]
PRICE_PER_COMPLETION_USD = 0.002
_BACKOFF_MS: contextvars.ContextVar[list[float]] = contextvars.ContextVar(
    "backoff_ms", default=[]
)
MOCK_LATENCY_MS = {"mock-primary": 25.0, "mock-secondary": 40.0}
OVERHEAD_SLO_MS = 5.0


class Upstream503Error(Exception):
    status_code = 503


@dataclass
class ReqRecord:
    scenario: str
    t_end_s: float
    latency_ms: float
    overhead_ms: float
    status: int
    cache_hit: bool = False
    failover: bool = False
    cost_saved_usd: float = 0.0


def _words(text: str) -> set[str]:
    return set(
        "".join(c if c.isalnum() or c.isspace() else " " for c in text.lower()).split()
    )


class SemanticCacheHarness:
    """Exact + Jaccard-similarity cache (deterministic paraphrase hits)."""

    def __init__(self, threshold: float = 0.7):
        self.threshold = threshold
        self._entries: list[tuple[set[str], str]] = []

    def get(self, prompt: str) -> str | None:
        words = _words(prompt)
        for cached_words, response in self._entries:
            inter = len(words & cached_words)
            union = len(words | cached_words) or 1
            if inter / union >= self.threshold:
                return response
        return None

    def put(self, prompt: str, response: str) -> None:
        self._entries.append((_words(prompt), response))


class Harness:
    def __init__(self, seed: int = 7):
        self.redis_client = FakeRedis(decode_responses=True)
        self.limiter = LuaTokenBucketLimiter(
            self.redis_client, rpm_limit=600_000, tpm_limit=600_000_000
        )
        self.burst_limiter = LuaTokenBucketLimiter(
            self.redis_client, rpm_limit=10, tpm_limit=1_000_000
        )
        self.router = ProviderRouter(
            max_retries_per_provider=1,
            backoff_base_seconds=0.01,
            sleep=self._record_sleep,
        )
        self.cache = SemanticCacheHarness()
        self.records: list[ReqRecord] = []
        self._sem = asyncio.Semaphore(10)
        self._rng = __import__("random").Random(seed)

    async def _record_sleep(self, delay: float) -> None:
        started = time.perf_counter()
        await asyncio.sleep(delay)
        _BACKOFF_MS.get().append((time.perf_counter() - started) * 1000.0)

    async def close(self) -> None:
        await self.redis_client.aclose()

    async def _mock_call(
        self, provider: str, prompt: str, fail_rate: float
    ) -> tuple[str, float]:
        started = time.perf_counter()
        await asyncio.sleep(MOCK_LATENCY_MS[provider] / 1000.0)
        if (
            provider == "mock-primary"
            and fail_rate > 0
            and self._rng.random() < fail_rate
        ):
            raise Upstream503Error(f"{provider} injected 503")
        return f"[{provider}] mock response to: {prompt}", (
            time.perf_counter() - started
        ) * 1000.0

    async def handle(
        self,
        scenario: str,
        prompt: str,
        *,
        stream: bool = False,
        fail_rate: float = 0.0,
        use_cache: bool = False,
        limiter: LuaTokenBucketLimiter | None = None,
    ) -> None:
        _BACKOFF_MS.set([])
        started = time.perf_counter()
        upstream_ms = 0.0
        cache_hit = False
        failover = False
        status = 200
        try:
            if use_cache and self.cache.get(prompt) is not None:
                cache_hit = True
            else:
                limit = await (limiter or self.limiter).check(
                    f"key:{scenario}", estimated_tokens=16
                )
                if not limit.allowed:
                    status = 429
                else:
                    # Accumulate every attempt's upstream time so retry waits
                    # are not misclassified as gateway overhead.
                    acc = {"upstream_ms": 0.0, "failover": False}

                    async def call(provider: str):
                        attempt_started = time.perf_counter()
                        try:
                            content, ms = await self._mock_call(
                                provider, prompt, fail_rate
                            )
                        except BaseException:
                            acc["upstream_ms"] += (
                                time.perf_counter() - attempt_started
                            ) * 1000.0
                            raise
                        acc["upstream_ms"] += ms
                        acc["failover"] = provider != "mock-primary"
                        return content

                    content = await self.router.execute(
                        call, ["mock-primary", "mock-secondary"]
                    )
                    upstream_ms = acc["upstream_ms"]
                    failover = acc["failover"]
                    if use_cache:
                        self.cache.put(prompt, content)
                    if stream:
                        stream_started = time.perf_counter()
                        await asyncio.sleep(0.001 * max(1, len(content.split())))
                        upstream_ms += (time.perf_counter() - stream_started) * 1000.0
        except Upstream503Error:
            status = 503
        ended = time.perf_counter()
        latency_ms = (ended - started) * 1000.0
        overhead_ms = max(0.0, latency_ms - upstream_ms - sum(_BACKOFF_MS.get()))
        self.records.append(
            ReqRecord(
                scenario=scenario,
                t_end_s=ended - _T0[0],
                latency_ms=latency_ms,
                overhead_ms=overhead_ms,
                status=status,
                cache_hit=cache_hit,
                failover=failover,
                cost_saved_usd=PRICE_PER_COMPLETION_USD if cache_hit else 0.0,
            )
        )

    async def run_scenario(self, name: str, prompts: list[str], **kw) -> None:
        async def one(prompt: str):
            async with self._sem:
                await self.handle(name, prompt, **kw)

        await asyncio.gather(*(one(p) for p in prompts))


_T0 = [0.0]


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(len(ordered) * q))
    return ordered[idx]


def _stats(records: list[ReqRecord]) -> dict:
    lat = [r.latency_ms for r in records]
    over = [r.overhead_ms for r in records]
    ok = sum(1 for r in records if r.status == 200)
    return {
        "requests": len(records),
        "ok": ok,
        "errors": len(records) - ok - sum(1 for r in records if r.status == 429),
        "rate_limited": sum(1 for r in records if r.status == 429),
        "failovers": sum(1 for r in records if r.failover),
        "cache_hits": sum(1 for r in records if r.cache_hit),
        "cost_saved_usd": round(sum(r.cost_saved_usd for r in records), 6),
        "latency_ms": {
            "p50": round(_pct(lat, 0.50), 3),
            "p95": round(_pct(lat, 0.95), 3),
            "p99": round(_pct(lat, 0.99), 3),
        },
        "overhead_ms": {
            "p50": round(_pct(over, 0.50), 3),
            "p95": round(_pct(over, 0.95), 3),
            "p99": round(_pct(over, 0.99), 3),
        },
    }


async def run_inprocess(scale: float) -> tuple[list[ReqRecord], float]:
    harness = Harness()
    _T0[0] = time.perf_counter()
    try:
        n = lambda base: max(1, int(base * scale))  # noqa: E731
        # Warm the cache (excluded from records by clearing afterwards).
        await harness.handle("warmup", SEEDED, use_cache=True)
        harness.records.clear()
        _T0[0] = time.perf_counter()

        cache_prompts = [SEEDED] * int(n(36) * 0.75) + [
            PARAPHRASES[i % len(PARAPHRASES)] for i in range(n(12))
        ]
        # Scenarios run concurrently (shared semaphore) so the timeseries
        # shows a sustained mixed workload rather than sequential phases.
        await asyncio.gather(
            harness.run_scenario("semantic_cache", cache_prompts, use_cache=True),
            harness.run_scenario(
                "passthrough", [f"unique passthrough prompt {i}" for i in range(n(60))]
            ),
            harness.run_scenario(
                "streaming_sse",
                [f"stream prompt {i}" for i in range(n(20))],
                stream=True,
            ),
            harness.run_scenario(
                "burst_rpm",
                ["burst identical probe"] * n(40),
                limiter=harness.burst_limiter,
            ),
            harness.run_scenario(
                "fault_failover",
                [f"failover probe {i}" for i in range(n(30))],
                fail_rate=1.0,
            ),
        )
        duration = time.perf_counter() - _T0[0]
        return harness.records, duration
    finally:
        await harness.close()


async def run_live(
    base_url: str, api_key: str, scale: float
) -> tuple[list[ReqRecord], float]:
    import httpx

    _T0[0] = time.perf_counter()
    records: list[ReqRecord] = []
    sem = asyncio.Semaphore(25)

    async def one(client, scenario: str, prompt: str, headers: dict, stream: bool):
        async with sem:
            started = time.perf_counter()
            try:
                resp = await client.post(
                    f"{base_url}/v1/chat/completions",
                    json={
                        "model": "mock-model",
                        "messages": [{"role": "user", "content": prompt}],
                        "stream": stream,
                    },
                    headers={"Authorization": f"Bearer {api_key}", **headers},
                    timeout=30.0,
                )
                status = resp.status_code
                if stream:
                    _ = resp.text
            except Exception:  # noqa: BLE001 - recorded as 0/transport error below
                status = 0
            ended = time.perf_counter()
            latency_ms = (ended - started) * 1000.0
            delay = float(headers.get("X-Mock-Delay-Ms") or 0)
            records.append(
                ReqRecord(
                    scenario,
                    ended - _T0[0],
                    latency_ms,
                    max(0.0, latency_ms - delay),
                    status,
                )
            )

    n = lambda base: max(1, int(base * scale))  # noqa: E731
    async with httpx.AsyncClient() as client:
        await asyncio.gather(
            client.post(
                f"{base_url}/v1/chat/completions",
                json={"messages": [{"role": "user", "content": SEEDED}]},
                headers={"Authorization": f"Bearer {api_key}"},
            )
        )
        jobs = []
        for i in range(n(36)):
            jobs.append(one(client, "semantic_cache", SEEDED, {}, False))
        for i in range(n(12)):
            jobs.append(
                one(
                    client,
                    "semantic_cache",
                    PARAPHRASES[i % len(PARAPHRASES)],
                    {},
                    False,
                )
            )
        for i in range(n(60)):
            jobs.append(one(client, "passthrough", f"unique {i}", {}, False))
        for i in range(n(20)):
            jobs.append(one(client, "streaming_sse", f"stream {i}", {}, True))
        for _ in range(n(40)):
            jobs.append(one(client, "burst_rpm", "burst probe", {}, False))
        for i in range(n(30)):
            jobs.append(
                one(
                    client,
                    "fault_failover",
                    f"failover {i}",
                    {"X-Mock-Fail-Rate": "1.0"},
                    False,
                )
            )
        await asyncio.gather(*jobs)
    return records, time.perf_counter() - _T0[0]


def build_outputs(
    records: list[ReqRecord], duration: float, mode: str, scale: float = 1.0
) -> tuple[dict, list[dict]]:
    scenarios: dict[str, dict] = {}
    for name in sorted({r.scenario for r in records}):
        scenarios[name] = _stats([r for r in records if r.scenario == name])
    overall = _stats(records)
    hits = overall["cache_hits"]
    summary = {
        "tool": "run_loadtest.py (k6-equivalent scenario mix)",
        "mode": mode,
        "scale": scale,
        "duration_s": round(duration, 3),
        "total_requests": len(records),
        "sustained_rps": round(len(records) / duration, 2) if duration else 0.0,
        "error_rate": round(overall["errors"] / max(1, len(records)), 4),
        "rate_limited_total": overall["rate_limited"],
        "failovers_total": overall["failovers"],
        "cache_hit_ratio": round(hits / max(1, len(records)), 4),
        "cost_saved_usd": overall["cost_saved_usd"],
        "overhead_slo_ms": OVERHEAD_SLO_MS,
        "overhead_slo_met": overall["overhead_ms"]["p95"] < OVERHEAD_SLO_MS,
        "latency_ms": overall["latency_ms"],
        "overhead_ms": overall["overhead_ms"],
        "scenarios": scenarios,
    }
    buckets: dict[int, list[ReqRecord]] = {}
    for record in records:
        buckets.setdefault(int(record.t_end_s), []).append(record)
    timeseries = []
    for second in sorted(buckets):
        group = buckets[second]
        stats = _stats(group)
        timeseries.append(
            {
                "second": second,
                "requests": len(group),
                "rps": len(group),
                "errors": stats["errors"],
                "error_rate": round(stats["errors"] / max(1, len(group)), 4),
                "rate_limited": stats["rate_limited"],
                "cache_hits": stats["cache_hits"],
                "cost_saved_usd": stats["cost_saved_usd"],
                "p50_ms": stats["latency_ms"]["p50"],
                "p95_ms": stats["latency_ms"]["p95"],
                "p99_ms": stats["latency_ms"]["p99"],
                "overhead_p95_ms": stats["overhead_ms"]["p95"],
            }
        )
    return summary, timeseries


async def _main(args) -> None:
    if args.base_url:
        records, duration = await run_live(args.base_url, args.api_key, args.scale)
        mode = f"live:{args.base_url}"
    else:
        records, duration = await run_inprocess(args.scale)
        mode = "inprocess"
    summary, timeseries = build_outputs(records, duration, mode, args.scale)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "loadtest_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    with (out_dir / "loadtest_timeseries.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=list(timeseries[0].keys())
            if timeseries
            else ["second", "requests", "rps"],
        )
        writer.writeheader()
        writer.writerows(timeseries)
    print(json.dumps(summary, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scale",
        type=float,
        default=4.0,
        help="request-volume multiplier (default 4x ~= 750 requests)",
    )
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key", default="sk-loadtest")
    parser.add_argument("--out-dir", default="benchmarks/results")
    args = parser.parse_args()
    asyncio.run(_main(args))


if __name__ == "__main__":
    main()
