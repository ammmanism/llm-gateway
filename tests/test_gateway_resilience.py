"""Offline verification for src/gateway/{middleware,auth,resilience}.

fakeredis (real Lua via lupa) stands in for Redis; no live services or
paid keys required. Covers burst exhaustion, refill, SCRIPT LOAD caching
with NOSCRIPT auto-reload, fail-open vs fail-closed (parameter and
RATE_LIMIT_FAIL_MODE env), 402 USD caps + admin endpoints, the full
circuit-breaker state machine, 503 fallback, and non-blocking shadow
mirroring while the shadow provider hangs.
"""

import asyncio
import random
import time

import httpx
import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI, Request

from gateway.auth.virtual_keys import (
    RedisVirtualKeyStore,
    VirtualKeyAuthMiddleware,
    build_admin_router,
)
from gateway.middleware.rate_limit import (
    LuaTokenBucketLimiter,
    RateLimitMiddleware,
)
from gateway.resilience.router import (
    AllProvidersFailedError,
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    ProviderRouter,
)


class UpstreamError(Exception):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"upstream {status_code}")


@pytest_asyncio.fixture
async def redis_client():
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


def make_clock(start: float = 1_000.0):
    state = [start]
    return state, (lambda: state[0])


async def call_app(app: FastAPI, method: str, path: str, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


# ------------------------------------------------------------- rate limit


@pytest.mark.asyncio
async def test_burst_exhaustion_and_refill(redis_client):
    state, clock = make_clock()
    limiter = LuaTokenBucketLimiter(
        redis_client, rpm_limit=2, tpm_limit=10, clock=clock
    )
    assert (await limiter.check("k", estimated_tokens=6)).remaining_tokens == 4
    assert (await limiter.check("k", estimated_tokens=4)).allowed
    denied = await limiter.check("k")
    assert denied.allowed is False and denied.limit_exceeded == "rpm"
    assert denied.retry_after > 0 and denied.reset_at > state[0]

    state[0] += 30.0  # 2/min refill => exactly one request token back
    assert (await limiter.check("k")).allowed


@pytest.mark.asyncio
async def test_script_load_caching_and_noscript_recovery(redis_client):
    _, clock = make_clock()
    limiter = LuaTokenBucketLimiter(redis_client, rpm_limit=10, clock=clock)
    assert limiter.script_sha is None
    await limiter.check("k")
    first_sha = limiter.script_sha
    assert first_sha  # SCRIPT LOAD cached the SHA
    await limiter.check("k")
    assert limiter.script_sha == first_sha

    await redis_client.script_flush()  # engine-side cache cleared -> NOSCRIPT
    recovered = await limiter.check("k")
    assert recovered.allowed  # auto-reloaded and retried exactly once
    assert limiter.script_sha  # and cached again


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail_mode,expected_allowed", [("open", True), ("closed", False)]
)
async def test_redis_outage_fail_modes(
    redis_client, monkeypatch, fail_mode, expected_allowed
):
    class BrokenRedis:
        async def script_load(self, *args, **kwargs):
            raise ConnectionError("redis down")

        async def evalsha(self, *args, **kwargs):  # pragma: no cover
            raise ConnectionError("redis down")

    broken = BrokenRedis()
    by_param = LuaTokenBucketLimiter(broken, fail_policy=fail_mode)
    assert (await by_param.check("k")).allowed is expected_allowed

    monkeypatch.setenv("RATE_LIMIT_FAIL_MODE", fail_mode)
    by_env = LuaTokenBucketLimiter(broken)  # reads env at construction
    result = await by_env.check("k")
    assert result.allowed is expected_allowed
    if not expected_allowed:
        assert result.limit_exceeded == "redis_unavailable"


@pytest.mark.asyncio
async def test_middleware_headers_and_429(redis_client):
    app = FastAPI()
    app.add_middleware(
        RateLimitMiddleware, redis_client=redis_client, rpm_limit=2, tpm_limit=1_000
    )

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    first = await call_app(app, "GET", "/ping")
    assert first.headers["X-RateLimit-Limit-Requests"] == "2"
    assert first.headers["X-RateLimit-Remaining-Requests"] == "1"
    assert "X-RateLimit-Reset" in first.headers
    assert (await call_app(app, "GET", "/ping")).status_code == 200
    denied = await call_app(app, "GET", "/ping")
    assert denied.status_code == 429
    assert denied.headers["X-RateLimit-Remaining-Requests"] == "0"
    assert int(denied.headers["Retry-After"]) >= 1


# ------------------------------------------------------------ virtual keys


@pytest.mark.asyncio
async def test_virtual_key_store_hashing_and_atomic_spend(redis_client):
    store = RedisVirtualKeyStore(redis_client)
    raw, record = await store.create_key(
        "tenant-a", allowed_models=("gpt-cheap",), daily_budget_usd=1.0
    )
    assert await store.get_key(raw) == record
    assert await store.get_by_key_id(record.key_id) == record
    assert await store.get_key("sk-nope") is None
    assert all(raw not in k for k in await redis_client.keys("*"))

    assert await store.record_spend(raw, 0.25) == pytest.approx(0.25)
    assert await store.record_spend(raw, 0.25) == pytest.approx(0.50)
    usage = await store.usage(record.key_id)
    assert usage["current_spend_usd"] == pytest.approx(0.50)
    assert usage["remaining_usd"] == pytest.approx(0.50)


@pytest.mark.asyncio
async def test_auth_middleware_402_allowlist_and_cost_recording(redis_client):
    store = RedisVirtualKeyStore(redis_client)
    app = FastAPI()
    app.add_middleware(VirtualKeyAuthMiddleware, store=store)

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        return {"tenant_id": request.state.tenant_id}

    raw, _ = await store.create_key(
        "tenant-a", allowed_models=("gpt-cheap",), daily_budget_usd=0.10
    )
    headers = {"Authorization": f"Bearer {raw}"}
    ok = await call_app(
        app,
        "POST",
        "/v1/chat/completions",
        headers=headers,
        json={"model": "gpt-cheap"},
    )
    assert ok.status_code == 200

    wrong = await call_app(
        app,
        "POST",
        "/v1/chat/completions",
        headers=headers,
        json={"model": "gpt-expensive"},
    )
    assert wrong.status_code == 403

    over = await call_app(
        app,
        "POST",
        "/v1/chat/completions",
        headers={**headers, "X-Estimated-Cost-Usd": "0.20"},
        json={"model": "gpt-cheap"},
    )
    assert over.status_code == 402
    assert over.json()["error"]["type"] == "budget_exceeded"
    assert over.json()["error"]["daily_budget_usd"] == 0.10


@pytest.mark.asyncio
async def test_admin_endpoints_require_admin_key_and_report_usage(redis_client):
    store = RedisVirtualKeyStore(redis_client)
    app = FastAPI()
    app.include_router(build_admin_router(store, admin_token="adm-secret"))
    admin = {"Authorization": "Bearer adm-secret"}

    denied = await call_app(app, "POST", "/admin/keys", json={"tenant_id": "tenant-a"})
    assert denied.status_code == 401

    created = await call_app(
        app,
        "POST",
        "/admin/keys",
        headers=admin,
        json={
            "tenant_id": "tenant-a",
            "allowed_models": ["gpt-cheap"],
            "daily_budget_usd": 2.0,
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert body["api_key"].startswith("sk-")
    assert body["current_spend_usd"] == 0.0

    await store.record_spend(body["api_key"], 0.75)
    usage = await call_app(
        app, "GET", f"/admin/keys/{body['key_id']}/usage", headers=admin
    )
    assert usage.status_code == 200
    assert usage.json()["current_spend_usd"] == pytest.approx(0.75)
    assert usage.json()["remaining_usd"] == pytest.approx(1.25)

    missing = await call_app(app, "GET", "/admin/keys/nope/usage", headers=admin)
    assert missing.status_code == 404


# --------------------------------------------------------- circuit breaker


def make_breaker(state, **kw):
    kw.setdefault("error_rate_threshold", 0.5)
    kw.setdefault("minimum_requests", 4)
    kw.setdefault("recovery_timeout", 10.0)
    return CircuitBreaker(name="primary", clock=lambda: state[0], **kw)


@pytest.mark.asyncio
async def test_circuit_breaker_full_state_machine():
    state, _ = make_clock(0.0)
    cb = make_breaker(state)
    assert cb.state is CircuitState.CLOSED
    await cb.record_failure()
    assert cb.state is CircuitState.CLOSED  # below minimum_requests
    for _ in range(3):
        await cb.record_failure()
    assert cb.state is CircuitState.OPEN
    with pytest.raises(CircuitOpenError):
        await cb.acquire()
    state[0] += 10.0
    assert cb.state is CircuitState.HALF_OPEN
    await cb.acquire()
    await cb.record_success()
    assert cb.state is CircuitState.CLOSED

    for _ in range(4):  # trip again, probe fails -> OPEN again
        await cb.record_failure()
    state[0] += 11.0
    await cb.acquire()
    await cb.record_failure()
    assert cb.state is CircuitState.OPEN


# ------------------------------------------------------------------- router


def make_router(**kw):
    kw.setdefault("max_retries_per_provider", 1)
    kw.setdefault("backoff_base_seconds", 0.01)
    kw.setdefault("rng", random.Random(0))
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    kw.setdefault("sleep", fake_sleep)
    return ProviderRouter(**kw), sleeps


@pytest.mark.asyncio
async def test_fallback_on_503_and_no_retry_on_client_errors():
    router, sleeps = make_router()
    calls: list[str] = []

    async def flaky(provider: str):
        calls.append(provider)
        if provider == "primary":
            raise UpstreamError(503)
        return f"ok-{provider}"

    assert (
        await router.execute(flaky, ["primary", "secondary", "local-miniserve"])
        == "ok-secondary"
    )
    assert calls == ["primary", "primary", "secondary"]
    assert len(sleeps) == 1

    calls.clear()

    async def bad_request(provider: str):
        calls.append(provider)
        raise UpstreamError(400)

    with pytest.raises(UpstreamError):
        await router.execute(bad_request, ["primary", "secondary"])
    assert calls == ["primary"]  # 400: no retry, no failover


@pytest.mark.asyncio
async def test_shadow_mirror_does_not_block_when_shadow_hangs():
    router, _ = make_router(max_retries_per_provider=0, shadow_timeout_seconds=0.05)

    async def primary(provider: str):
        return "primary-result"

    async def hanging_shadow(provider: str):
        await asyncio.sleep(30)  # would hang for 30s if awaited inline
        return "never"  # pragma: no cover

    started = time.perf_counter()
    result = await router.execute(
        primary,
        ["primary"],
        shadow_fn=hanging_shadow,
        shadow_provider="local-miniserve",
        shadow_sample_rate=1.0,
    )
    elapsed = time.perf_counter() - started
    assert result == "primary-result"
    assert elapsed < 1.0  # primary answer not delayed by the hanging shadow

    await router.drain_shadow()  # bounded: shadow times out at 0.05s
    assert len(router.shadow_results) == 1
    entry = router.shadow_results[0]
    assert entry["provider"] == "local-miniserve"
    assert entry["ok"] is False
    assert entry["error"] == "shadow_timeout"


@pytest.mark.asyncio
async def test_shadow_mirror_records_success_and_open_circuit_skips():
    router, _ = make_router(max_retries_per_provider=0)
    events: list[dict] = []

    async def primary(provider: str):
        return "ok"

    async def shadow(provider: str):
        return "shadow-ok"

    assert (
        await router.execute(
            primary,
            ["p"],
            shadow_fn=shadow,
            shadow_provider="s",
            shadow_sample_rate=1.0,
            on_shadow_result=events.append,
        )
        == "ok"
    )
    await router.drain_shadow()
    assert events and events[0]["ok"] is True

    state, _ = make_clock(0.0)
    open_cb = make_breaker(state, minimum_requests=1, error_rate_threshold=0.1)
    await open_cb.record_failure()
    router2, _ = make_router(breakers={"primary": open_cb}, max_retries_per_provider=0)

    async def fail_all(provider: str):
        raise UpstreamError(503)

    with pytest.raises(AllProvidersFailedError) as exc_info:
        await router2.execute(fail_all, ["primary", "secondary"])
    assert isinstance(exc_info.value.attempts[0][1], CircuitOpenError)
