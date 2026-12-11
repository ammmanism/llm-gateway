"""Atomic Redis Lua token-bucket limiter: RPM + TPM in one round-trip.

The Lua script is loaded once via ``SCRIPT LOAD`` and invoked with
``EVALSHA``; a ``NOSCRIPT`` reply (script cache flushed / Redis restarted)
triggers exactly one reload-and-retry. USD/token floats are returned as
strings because Redis truncates Lua number replies to integers.

Failure policy comes from constructor args or the ``RATE_LIMIT_FAIL_MODE``
environment variable (``open`` = allow, ``closed`` = deny/503 when Redis is
unreachable while Redis otherwise enforces normally).
"""

import asyncio
import hashlib
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

logger = logging.getLogger(__name__)

# KEYS[1]=request bucket, KEYS[2]=token bucket (hashes: tokens, ts).
# ARGV: req_cap req_rate tok_cap tok_rate tok_cost ttl now
# Returns: {allowed, req_remaining, tok_remaining, retry_after(str), reset(str)}
TOKEN_BUCKET_LUA = """
local function refill(key, cap, rate, now)
  local t = redis.call('HMGET', key, 'tokens', 'ts')
  local tokens = tonumber(t[1]) or cap
  local ts = tonumber(t[2]) or now
  return math.min(cap, tokens + math.max(0, now - ts) * rate)
end
local rcap, rrate = tonumber(ARGV[1]), tonumber(ARGV[2])
local tcap, trate = tonumber(ARGV[3]), tonumber(ARGV[4])
local cost, ttl, now = tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local rtokens = refill(KEYS[1], rcap, rrate, now)
local ttokens = refill(KEYS[2], tcap, trate, now)
local function wait_for(have, need, rate)
  if rate <= 0 then return ttl end
  return math.max(0, (need - have) / rate)
end
local retry = 0
if rtokens < 1 then retry = math.max(retry, wait_for(rtokens, 1, rrate)) end
if ttokens < cost then retry = math.max(retry, wait_for(ttokens, cost, trate)) end
local allowed = (retry == 0) and 1 or 0
if allowed == 1 then
  rtokens, ttokens = rtokens - 1, ttokens - cost
  redis.call('HMSET', KEYS[1], 'tokens', rtokens, 'ts', now)
  redis.call('HMSET', KEYS[2], 'tokens', ttokens, 'ts', now)
  redis.call('EXPIRE', KEYS[1], ttl)
  redis.call('EXPIRE', KEYS[2], ttl)
end
local reset = now + math.max(wait_for(rtokens, rcap, rrate),
                             wait_for(ttokens, tcap, trate))
return {allowed, math.floor(rtokens), math.floor(ttokens),
        tostring(retry), tostring(reset)}
"""


class RedisFailurePolicy(Enum):
    FAIL_OPEN = "open"
    FAIL_CLOSED = "closed"


def fail_mode_from_env() -> RedisFailurePolicy:
    mode = os.environ.get("RATE_LIMIT_FAIL_MODE", "open").strip().lower()
    return (
        RedisFailurePolicy(mode)
        if mode in ("open", "closed")
        else RedisFailurePolicy.FAIL_OPEN
    )


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit_requests: int
    remaining_requests: int
    limit_tokens: int
    remaining_tokens: int
    retry_after: float = 0.0
    reset_at: float = 0.0
    limit_exceeded: str = ""  # rpm | tpm | redis_unavailable | ""


def _is_noscript(exc: BaseException) -> bool:
    return exc.__class__.__name__ == "NoScriptError" or "NOSCRIPT" in str(exc)


class LuaTokenBucketLimiter:
    """Dual RPM/TPM token buckets enforced by one cached Lua script."""

    def __init__(
        self,
        redis_client=None,
        rpm_limit: int = 100,
        tpm_limit: int = 50_000,
        fail_policy: RedisFailurePolicy | str | None = None,
        clock: Callable[[], float] | None = None,
        ttl_seconds: int = 86_400,
    ):
        if rpm_limit <= 0 or tpm_limit <= 0:
            raise ValueError("rpm_limit and tpm_limit must be positive")
        self.redis = redis_client
        self.rpm_limit, self.tpm_limit = rpm_limit, tpm_limit
        if fail_policy is None:
            self.fail_policy = fail_mode_from_env()
        elif isinstance(fail_policy, str):
            self.fail_policy = RedisFailurePolicy(fail_policy.lower())
        else:
            self.fail_policy = fail_policy
        self.clock = clock or time.time
        self.ttl_seconds = ttl_seconds
        self._sha: str | None = None
        self._sha_lock = asyncio.Lock()

    async def _load_sha(self) -> str:
        async with self._sha_lock:
            if self._sha is None:
                self._sha = str(await self.redis.script_load(TOKEN_BUCKET_LUA))
            return self._sha

    def _args(self, req_key: str, tok_key: str, cost: int, now: float):
        return (
            2,
            req_key,
            tok_key,
            self.rpm_limit,
            self.rpm_limit / 60.0,
            self.tpm_limit,
            self.tpm_limit / 60.0,
            cost,
            self.ttl_seconds,
            now,
        )

    async def _eval(self, req_key: str, tok_key: str, cost: int, now: float):
        try:
            sha = await self._load_sha()
            return await self.redis.evalsha(
                sha, *self._args(req_key, tok_key, cost, now)
            )
        except Exception as exc:
            if not _is_noscript(exc):
                raise
            logger.info("Redis NOSCRIPT: reloading Lua script and retrying once")
            async with self._sha_lock:
                self._sha = None
            sha = await self._load_sha()
            return await self.redis.evalsha(
                sha, *self._args(req_key, tok_key, cost, now)
            )

    async def check(self, subject: str, estimated_tokens: int = 1) -> RateLimitResult:
        cost = max(1, int(estimated_tokens))
        now = float(self.clock())
        digest = hashlib.sha256(subject.encode()).hexdigest()[:32]
        try:
            if self.redis is None:
                raise ConnectionError("no redis client configured")
            result = await self._eval(f"rl:req:{digest}", f"rl:tok:{digest}", cost, now)
        except Exception as exc:  # noqa: BLE001 - policy decides, never crash caller
            logger.warning("rate limiter Redis unavailable: %s", exc)
            return self._on_failure(now)
        allowed = int(result[0]) == 1
        exceeded = "" if allowed else ("rpm" if int(result[1]) < 1 else "tpm")
        return RateLimitResult(
            allowed,
            self.rpm_limit,
            max(0, int(result[1])),
            self.tpm_limit,
            max(0, int(result[2])),
            max(0.0, float(result[3])),
            float(result[4]),
            exceeded,
        )

    async def acquire(self, subject: str, estimated_tokens: int = 1) -> RateLimitResult:
        return await self.check(subject, estimated_tokens)

    def _on_failure(self, now: float) -> RateLimitResult:
        if self.fail_policy is RedisFailurePolicy.FAIL_OPEN:
            return RateLimitResult(
                True,
                self.rpm_limit,
                self.rpm_limit,
                self.tpm_limit,
                self.tpm_limit,
                0.0,
                now,
            )
        return RateLimitResult(
            False, self.rpm_limit, 0, self.tpm_limit, 0, 1.0, now, "redis_unavailable"
        )

    @property
    def script_sha(self) -> str | None:
        return self._sha


class RateLimitMiddleware:
    """ASGI middleware factory: counters attach headers; 429/503 on deny.

    Implemented as a pure-ASGI wrapper (no BaseHTTPMiddleware) so streaming
    responses are never buffered by the rate limiter.
    """

    def __init__(
        self,
        app,
        redis_client=None,
        rpm_limit: int = 100,
        tpm_limit: int = 50_000,
        fail_policy: RedisFailurePolicy | str | None = None,
        limiter: LuaTokenBucketLimiter | None = None,
        exclude_paths: set[str] | None = None,
    ):
        self.app = app
        self.limiter = limiter or LuaTokenBucketLimiter(
            redis_client,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            fail_policy=fail_policy,
        )
        self.exclude_paths = exclude_paths or {"/health", "/metrics"}

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") in self.exclude_paths:
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        subject = (
            headers.get("x-api-key")
            or headers.get("authorization")
            or (scope.get("client") or ["unknown"])[0]
        )
        try:
            cost = max(1, int(headers.get("x-estimated-tokens", "1")))
        except ValueError:
            cost = 1
        result = await self.limiter.check(str(subject), cost)
        extra = self._headers(result)
        if not result.allowed:
            unavailable = result.limit_exceeded == "redis_unavailable"
            body = (
                b'{"error":"rate_limiter_unavailable"}'
                if unavailable
                else b'{"error":"rate_limit_exceeded","limit_exceeded":"'
                + result.limit_exceeded.encode()
                + b'"}'
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 503 if unavailable else 429,
                    "headers": [
                        (k.lower().encode(), v.encode()) for k, v in extra.items()
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                merged = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.decode("latin-1").lower() not in extra
                ]
                message = {
                    **message,
                    "headers": merged
                    + [(k.lower().encode(), v.encode()) for k, v in extra.items()],
                }
            await send(message)

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _headers(result: RateLimitResult) -> dict[str, str]:
        headers = {
            "X-RateLimit-Limit-Requests": str(result.limit_requests),
            "X-RateLimit-Remaining-Requests": str(result.remaining_requests),
            "X-RateLimit-Limit-Tokens": str(result.limit_tokens),
            "X-RateLimit-Remaining-Tokens": str(result.remaining_tokens),
            "X-RateLimit-Reset": str(int(result.reset_at)),
        }
        if not result.allowed:
            headers["Retry-After"] = str(max(1, int(result.retry_after + 0.999)))
        return headers
