"""Chaos engineering suite: five production failure modes, fault-injected.

1. Redis drop mid-flight -> fail-open/fail-closed, never an unhandled 500.
2. SCRIPT FLUSH / NOSCRIPT eviction during active traffic -> auto-reload.
3. Primary upstream hang storm -> bounded timeout -> breaker + failover.
4. Malformed/truncated SSE + abrupt disconnect -> slot released, no leaks.
5. Thundering herd on identical prompts -> exact atomic rate-limit counts,
   deterministic cache/guardrail behaviour under concurrency.

All deterministic and offline (fakeredis + in-process faults); the
"5-second hang" is simulated with a 0.3s dispatch timeout so the suite
stays fast while exercising the identical code path.
"""

import asyncio
import random

import httpx
import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI

from gateway.guardrails import GuardrailPipeline
from gateway.middleware.rate_limit import (
    LuaTokenBucketLimiter,
    RateLimitMiddleware,
    RedisFailurePolicy,
)
from gateway.resilience.router import (
    CircuitBreaker,
    CircuitState,
    ProviderRouter,
)
from gateway.streaming import ConcurrencyGate, SSEMeter


class Upstream503Error(Exception):
    status_code = 503


@pytest_asyncio.fixture
async def redis_client():
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


async def call_app(app, method, path, **kwargs):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


# ------------------------------------------------- 1. Redis drop mid-flight


class DroppingRedis:
    """Wraps fakeredis; raises ConnectionError once `dropped` is set."""

    def __init__(self, inner):
        self.inner = inner
        self.dropped = False

    async def script_load(self, *args, **kwargs):
        if self.dropped:
            raise ConnectionError("redis connection dropped")
        return await self.inner.script_load(*args, **kwargs)

    async def evalsha(self, *args, **kwargs):
        if self.dropped:
            raise ConnectionError("redis connection dropped")
        return await self.inner.evalsha(*args, **kwargs)

    async def aclose(self):
        await self.inner.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy,expected",
    [
        (RedisFailurePolicy.FAIL_OPEN, True),
        (RedisFailurePolicy.FAIL_CLOSED, False),
    ],
)
async def test_redis_drop_mid_flight_graceful_policies(redis_client, policy, expected):
    dropping = DroppingRedis(redis_client)
    limiter = LuaTokenBucketLimiter(dropping, rpm_limit=100, fail_policy=policy)
    assert (await limiter.check("k")).allowed  # healthy before the drop
    dropping.dropped = True  # connection lost mid-flight
    result = await limiter.check("k")  # must not raise / 500
    assert result.allowed is expected
    if not expected:
        assert result.limit_exceeded == "redis_unavailable"


@pytest.mark.asyncio
async def test_redis_drop_middleware_returns_503_not_500(redis_client):
    class BrokenRedis:
        async def script_load(self, *a, **k):
            raise ConnectionError("down")

        async def evalsha(self, *a, **k):  # pragma: no cover
            raise ConnectionError("down")

    app = FastAPI()
    app.add_middleware(
        RateLimitMiddleware,
        redis_client=BrokenRedis(),
        rpm_limit=10,
        fail_policy=RedisFailurePolicy.FAIL_CLOSED,
    )

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    resp = await call_app(app, "GET", "/ping")
    assert resp.status_code == 503  # controlled degradation, not a crash
    assert resp.json()["error"] == "rate_limiter_unavailable"


# ------------------------------------------- 2. NOSCRIPT eviction in-flight


@pytest.mark.asyncio
async def test_script_flush_during_active_traffic_recovers(redis_client):
    limiter = LuaTokenBucketLimiter(
        redis_client, rpm_limit=10_000, tpm_limit=10_000_000
    )
    assert (await limiter.check("k")).allowed  # SHA cached

    async def traffic(n):
        return [await limiter.check("k") for _ in range(n)]

    first = asyncio.create_task(traffic(10))
    await asyncio.sleep(0)
    await redis_client.script_flush()  # evict every loaded script mid-traffic
    results = await first
    assert all(r.allowed for r in results)  # no exceptions, no NOSCRIPT leaks
    assert limiter.script_sha  # reloaded and cached again
    # And traffic keeps flowing afterwards.
    assert (await limiter.check("k")).allowed


# --------------------------------------- 3. Upstream hang -> breaker+failover


@pytest.mark.asyncio
async def test_hanging_primary_times_out_and_fails_over_within_sla():
    state = [0.0]
    breaker = CircuitBreaker(
        name="primary",
        minimum_requests=2,
        error_rate_threshold=0.5,
        recovery_timeout=30.0,
        clock=lambda: state[0],
    )
    router = ProviderRouter(
        breakers={"primary": breaker},
        max_retries_per_provider=0,
        backoff_base_seconds=0.001,
        rng=random.Random(0),
    )

    async def dispatch(provider: str):
        if provider == "primary":
            # Simulate a 5s hang bounded by the dispatch timeout (0.3s).
            async def hang():
                await asyncio.sleep(5)
                return "too late"  # pragma: no cover

            return await asyncio.wait_for(hang(), timeout=0.3)
        return "secondary-ok"

    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await router.execute(dispatch, ["primary", "secondary"])
    elapsed = loop.time() - started
    assert result == "secondary-ok"
    assert elapsed < 2.0  # bounded SLA: the 5s hang did not stall the user
    assert breaker.state is CircuitState.CLOSED  # 1 failure < minimum_requests=2
    await breaker.record_failure(is_timeout=True)
    assert breaker.state is CircuitState.OPEN  # second timeout trips it


# ------------------------------- 4. Truncated SSE + abrupt client disconnect


@pytest.mark.asyncio
async def test_truncated_sse_and_abrupt_disconnect_leak_nothing():
    gate = ConcurrencyGate(max_inflight=2)
    meter = SSEMeter(token_counter=lambda t: len(t.split()))
    finals = []
    baseline_tasks = len(asyncio.all_tasks())

    async def truncated_stream():
        yield "partial-"
        yield "{malformed-json-chunk"
        raise RuntimeError("upstream truncated stream")

    with pytest.raises(RuntimeError, match="truncated"):
        async for _ in meter.meter_stream(
            truncated_stream(),
            model="m",
            prompt_text="hi",
            on_final=finals.append,
            gate=gate,
        ):
            pass
    assert gate.inflight == 0
    assert finals[-1].status == "error"

    async def healthy_stream():
        yield "one"
        yield "two"
        yield "three"  # pragma: no cover - client leaves before this

    stream = meter.meter_stream(
        healthy_stream(), model="m", prompt_text="hi", on_final=finals.append, gate=gate
    )
    assert await anext(stream) == "one"
    await stream.aclose()  # abrupt client disconnect mid-stream
    assert gate.inflight == 0
    assert finals[-1].status == "aborted"

    # Async-generator finalizer tasks (athrow from aclose) settle over a
    # few loop turns; allow a bounded settle, then require no extra tasks.
    for _ in range(20):
        pending = [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
        ]
        if len(pending) < baseline_tasks:
            break
        await asyncio.sleep(0)
    pending = [
        t
        for t in asyncio.all_tasks()
        if t is not asyncio.current_task() and not t.done()
    ]
    assert len(pending) < baseline_tasks, pending


# ------------------------------------------ 5. Thundering herd on one prompt


@pytest.mark.asyncio
async def test_thundering_herd_atomic_limit_and_deterministic_guards(redis_client):
    limiter = LuaTokenBucketLimiter(redis_client, rpm_limit=10, tpm_limit=1_000_000)
    results = await asyncio.gather(
        *(limiter.check("herd-key", estimated_tokens=5) for _ in range(50))
    )
    allowed = sum(1 for r in results if r.allowed)
    denied = sum(1 for r in results if not r.allowed)
    assert allowed == 10  # atomic Lua: exactly the bucket size, no overshoot
    assert denied == 40
    assert all(r.limit_exceeded == "rpm" for r in results if not r.allowed)

    pipe = GuardrailPipeline()
    text = "Contact jane@example.com about the refund"
    outputs = await asyncio.gather(
        *(asyncio.to_thread(_check, pipe, text) for _ in range(25))
    )
    assert len(set(outputs)) == 1  # deterministic under concurrency
    assert "[PII_EMAIL_1]" in outputs[0]


def _check(pipe, text):
    return pipe.check_input(text).text
