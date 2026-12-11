"""Virtual API keys in Redis hashes + atomic USD spend caps + admin API.

Layout (raw keys never stored or logged — SHA-256 only)::

    vkey:<sha256(raw)>            hash: key_id, tenant_id, allowed_models(JSON),
                                  rpm_limit, tpm_limit, daily_budget_usd, revoked
    vkey:id:<key_id>              string: sha256(raw)   (admin usage lookup)
    vkey:<sha256>:spend:<date>    string: INCRBYFLOAT spend counter (UTC day)

Budget reservation is an atomic Lua check-and-increment and actual spend
after a non-cached completion is recorded with ``INCRBYFLOAT``; breaching
the daily cap yields HTTP 402 with a structured JSON body. Model
allowlists yield 403.
"""

import hashlib
import json
import os
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

UTC = timezone.utc

BUDGET_RESERVE_LUA = """
local spent = tonumber(redis.call('GET', KEYS[1]) or '0')
local limit, amount, ttl = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
if spent + amount > limit then
  return {0, tostring(math.max(0, limit - spent)), tostring(spent)}
end
local updated = redis.call('INCRBYFLOAT', KEYS[1], amount)
redis.call('EXPIRE', KEYS[1], ttl)
return {1, tostring(math.max(0, limit - tonumber(updated))), tostring(updated)}
"""


def _sha(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


@dataclass(frozen=True)
class VirtualKeyRecord:
    key_id: str
    tenant_id: str
    allowed_models: tuple[str, ...]
    rpm_limit: int
    tpm_limit: int
    daily_budget_usd: float


@dataclass(frozen=True)
class BudgetCheck:
    allowed: bool
    spent_usd: float
    remaining_usd: float
    limit_usd: float

    def to_payload(self) -> dict[str, Any]:
        return {
            "error": {
                "type": "budget_exceeded",
                "message": "Daily USD budget exceeded for this virtual key",
                "daily_budget_usd": self.limit_usd,
                "spent_usd": self.spent_usd,
                "remaining_usd": self.remaining_usd,
            }
        }


class RedisVirtualKeyStore:
    """Tenant virtual keys + per-day atomic spend, backed by Redis hashes."""

    def __init__(
        self,
        redis_client: Any,
        clock: Callable[[], datetime] | None = None,
        spend_ttl_seconds: int = 172_800,
    ):
        self.redis = redis_client
        self.clock = clock or (lambda: datetime.now(UTC))
        self.spend_ttl_seconds = spend_ttl_seconds

    def _hash_key(self, raw_key: str) -> str:
        return f"vkey:{_sha(raw_key)}"

    def _spend_key(self, sha: str) -> str:
        day = self.clock().astimezone(UTC).date().isoformat()
        return f"vkey:{sha}:spend:{day}"

    async def create_key(
        self,
        tenant_id: str,
        allowed_models: tuple[str, ...] = ("*",),
        rpm_limit: int = 100,
        tpm_limit: int = 50_000,
        daily_budget_usd: float = 10.0,
        key_id: str | None = None,
    ) -> tuple[str, VirtualKeyRecord]:
        if rpm_limit <= 0 or tpm_limit <= 0 or daily_budget_usd < 0:
            raise ValueError("rate limits must be positive, budget non-negative")
        raw_key = f"sk-{secrets.token_urlsafe(32)}"
        record = VirtualKeyRecord(
            key_id or str(uuid.uuid4()),
            tenant_id,
            tuple(allowed_models),
            rpm_limit,
            tpm_limit,
            float(daily_budget_usd),
        )
        await self.redis.hset(
            self._hash_key(raw_key),
            mapping={
                "key_id": record.key_id,
                "tenant_id": tenant_id,
                "allowed_models": json.dumps(list(record.allowed_models)),
                "rpm_limit": rpm_limit,
                "tpm_limit": tpm_limit,
                "daily_budget_usd": daily_budget_usd,
                "revoked": "0",
            },
        )
        await self.redis.set(f"vkey:id:{record.key_id}", _sha(raw_key))
        return raw_key, record

    @staticmethod
    def _to_record(data: dict[str, Any]) -> VirtualKeyRecord:
        return VirtualKeyRecord(
            str(data["key_id"]),
            str(data["tenant_id"]),
            tuple(json.loads(data["allowed_models"])),
            int(data["rpm_limit"]),
            int(data["tpm_limit"]),
            float(data["daily_budget_usd"]),
        )

    async def get_key(self, raw_key: str) -> VirtualKeyRecord | None:
        data = await self.redis.hgetall(self._hash_key(raw_key))
        if not data or str(data.get("revoked")) == "1":
            return None
        return self._to_record(data)

    async def get_by_key_id(self, key_id: str) -> VirtualKeyRecord | None:
        sha = await self.redis.get(f"vkey:id:{key_id}")
        if not sha:
            return None
        data = await self.redis.hgetall(f"vkey:{sha}")
        if not data or str(data.get("revoked")) == "1":
            return None
        return self._to_record(data)

    async def revoke_key(self, raw_key: str) -> bool:
        return bool(await self.redis.hset(self._hash_key(raw_key), "revoked", "1"))

    async def get_spend(self, raw_key: str) -> float:
        return await self._spend_for_sha(_sha(raw_key))

    async def _spend_for_sha(self, sha: str) -> float:
        value = await self.redis.get(self._spend_key(sha))
        return float(value) if value else 0.0

    async def get_spend_by_key_id(self, key_id: str) -> float:
        sha = await self.redis.get(f"vkey:id:{key_id}")
        return await self._spend_for_sha(str(sha)) if sha else 0.0

    async def check_budget(self, raw_key: str, record: VirtualKeyRecord) -> BudgetCheck:
        spent = await self.get_spend(raw_key)
        return BudgetCheck(
            spent <= record.daily_budget_usd,
            spent,
            max(0.0, record.daily_budget_usd - spent),
            record.daily_budget_usd,
        )

    async def reserve_spend(
        self, raw_key: str, estimated_cost_usd: float, limit_usd: float
    ) -> BudgetCheck:
        """Atomically reserve estimated spend; denied = over daily cap."""
        if estimated_cost_usd < 0:
            raise ValueError("estimated_cost_usd must be non-negative")
        result = await self.redis.eval(
            BUDGET_RESERVE_LUA,
            1,
            self._spend_key(_sha(raw_key)),
            float(limit_usd),
            float(estimated_cost_usd),
            self.spend_ttl_seconds,
        )
        return BudgetCheck(
            int(result[0]) == 1, float(result[2]), float(result[1]), float(limit_usd)
        )

    async def record_spend(self, raw_key: str, cost_usd: float) -> float:
        """Record actual non-cached spend via atomic INCRBYFLOAT."""
        if cost_usd < 0:
            raise ValueError("cost_usd must be non-negative")
        key = self._spend_key(_sha(raw_key))
        spent = await self.redis.incrbyfloat(key, float(cost_usd))
        await self.redis.expire(key, self.spend_ttl_seconds)
        return float(spent)

    async def usage(self, key_id: str) -> dict[str, Any] | None:
        record = await self.get_by_key_id(key_id)
        if record is None:
            return None
        spent = await self.get_spend_by_key_id(key_id)
        return {
            "key_id": record.key_id,
            "tenant_id": record.tenant_id,
            "allowed_models": list(record.allowed_models),
            "rpm_limit": record.rpm_limit,
            "tpm_limit": record.tpm_limit,
            "daily_budget_usd": record.daily_budget_usd,
            "current_spend_usd": spent,
            "remaining_usd": max(0.0, record.daily_budget_usd - spent),
        }


def _error(status: int, payload: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status, content=payload)


class VirtualKeyAuthMiddleware(BaseHTTPMiddleware):
    """Authenticates virtual keys; enforces allowlist (403) + budget (402).

    Pre-dispatch budget reservation uses the ``X-Estimated-Cost-Usd`` header
    when present. After a non-cached completion, a downstream
    ``X-Cost-Usd`` response header is recorded atomically via INCRBYFLOAT.
    """

    def __init__(
        self,
        app,
        redis_client=None,
        store: RedisVirtualKeyStore | None = None,
        exclude_paths: set[str] | None = None,
    ):
        super().__init__(app)
        self.store = store or (
            RedisVirtualKeyStore(redis_client) if redis_client is not None else None
        )
        self.exclude_paths = exclude_paths or {"/health", "/metrics", "/admin"}

    async def dispatch(self, request: Request, call_next: Callable):
        if request.url.path in self.exclude_paths or self.store is None:
            return await call_next(request)
        auth = request.headers.get("Authorization", "")
        raw_key = (
            auth[7:].strip() if auth.lower().startswith("bearer ") else None
        ) or request.headers.get("X-API-Key")
        if not raw_key:
            return _error(
                401, {"error": {"type": "unauthorized", "message": "Missing API key"}}
            )
        record = await self.store.get_key(raw_key)
        if record is None:
            return _error(
                401, {"error": {"type": "unauthorized", "message": "Invalid API key"}}
            )
        request.state.virtual_key = record
        request.state.tenant_id = record.tenant_id
        request.state.key_id = record.key_id
        request.state.allowed_models = record.allowed_models
        request.state.rpm_limit = record.rpm_limit
        request.state.tpm_limit = record.tpm_limit
        request.state.daily_budget_usd = record.daily_budget_usd
        request.state.raw_virtual_key = raw_key

        model = await self._requested_model(request)
        if (
            model
            and "*" not in record.allowed_models
            and model not in record.allowed_models
        ):
            return _error(
                403,
                {
                    "error": {
                        "type": "model_not_allowed",
                        "model": model,
                        "allowed_models": list(record.allowed_models),
                    }
                },
            )
        estimated = request.headers.get("X-Estimated-Cost-Usd")
        if estimated:
            try:
                cost = float(estimated)
            except ValueError:
                return _error(
                    400,
                    {
                        "error": {
                            "type": "invalid_request",
                            "message": "bad X-Estimated-Cost-Usd",
                        }
                    },
                )
            check = await self.store.reserve_spend(
                raw_key, cost, record.daily_budget_usd
            )
            if not check.allowed:
                return _error(402, check.to_payload())
        response = await call_next(request)
        actual = response.headers.get("X-Cost-Usd")
        if actual:
            try:
                await self.store.record_spend(raw_key, float(actual))
            except ValueError:
                pass  # malformed downstream header must not fail the response
        return response

    @staticmethod
    async def _requested_model(request: Request) -> str | None:
        if header := request.headers.get("X-Model"):
            return header
        if request.method.upper() != "POST":
            return None
        try:
            parsed = json.loads(await request.body() or b"{}")
        except (ValueError, UnicodeDecodeError):
            return None
        model = parsed.get("model") if isinstance(parsed, dict) else None
        return str(model) if model else None


class CreateKeyRequest(BaseModel):
    tenant_id: str
    allowed_models: list[str] = ["*"]
    rpm_limit: int = 100
    tpm_limit: int = 50_000
    daily_budget_usd: float = 10.0


def build_admin_router(
    store: RedisVirtualKeyStore, admin_token: str | None = None
) -> APIRouter:
    """Admin-key-protected management API: POST /admin/keys, GET usage."""
    token = (
        admin_token if admin_token is not None else os.environ.get("ADMIN_API_KEY", "")
    )
    router = APIRouter(prefix="/admin", tags=["admin-keys"])

    async def require_admin(request: Request) -> None:
        if not token:
            raise HTTPException(503, detail={"error": {"type": "admin_not_configured"}})
        auth = request.headers.get("Authorization", "")
        presented = (
            auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        ) or request.headers.get("X-Admin-Key", "")
        if not secrets.compare_digest(presented, token):
            raise HTTPException(401, detail={"error": {"type": "unauthorized"}})

    @router.post("/keys", status_code=201, dependencies=[Depends(require_admin)])
    async def create_key(body: CreateKeyRequest):
        raw_key, record = await store.create_key(
            body.tenant_id,
            tuple(body.allowed_models),
            body.rpm_limit,
            body.tpm_limit,
            body.daily_budget_usd,
        )
        return {
            "key_id": record.key_id,
            "tenant_id": record.tenant_id,
            "api_key": raw_key,  # returned once, at creation only
            "allowed_models": list(record.allowed_models),
            "rpm_limit": record.rpm_limit,
            "tpm_limit": record.tpm_limit,
            "daily_budget_usd": record.daily_budget_usd,
            "current_spend_usd": 0.0,
        }

    @router.get("/keys/{key_id}/usage", dependencies=[Depends(require_admin)])
    async def key_usage(key_id: str):
        usage = await store.usage(key_id)
        if usage is None:
            raise HTTPException(404, detail={"error": {"type": "not_found"}})
        return usage

    return router
