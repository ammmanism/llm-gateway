"""Hierarchical governance: Organization → Team → VirtualKey, atomic budgets.

One Lua round-trip checks **all five dimensions** — key/team/org daily
USD budgets and the key's RPM/TPM token buckets — and deducts only when
every dimension affords the request, so concurrent bursts cannot
overspend any level. Denials identify the exact breached scope
(``team_budget``, ``key_rpm``, …) with zero partial deduction.

Redis layout (raw keys hashed, never stored)::

    gov:org:{org_id}                 hash {name, budget_usd, revoked}
    gov:team:{org_id}:{team_id}      hash {name, budget_usd, revoked}
    gov:key:{sha256(raw)}            hash {key_id, org_id, team_id,
                                     allowed_models, rpm_limit, tpm_limit,
                                     daily_budget_usd, revoked}
    gov:keyid:{key_id}               string sha256(raw)
    gov:spend:{key|team|org}:...:{utc-date}   INCRBYFLOAT counters/day
"""

import hashlib
import json
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

UTC = timezone.utc  # datetime.UTC exists only on Python 3.11+

# KEYS: key_spend team_spend org_spend req_bucket tok_bucket
# ARGV: key_limit team_limit org_limit cost req_cap req_rate tok_cap tok_rate
#       tok_cost now ttl
# Returns strings for floats (Redis truncates Lua numbers to integers):
# {status(200|402|429), scope, key_rem, team_rem, org_rem,
#  req_rem, tok_rem, retry_after}
GOVERNANCE_LUA = """
local function refill(key, cap, rate, now)
  local t = redis.call('HMGET', key, 'tokens', 'ts')
  local tokens = tonumber(t[1]) or cap
  local ts = tonumber(t[2]) or now
  return math.min(cap, tokens + math.max(0, now - ts) * rate)
end
local function rem(limit, spend)
  return tostring(math.max(0, limit - spend))
end
local klimit, tlimit, olimit = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local rcap, rrate = tonumber(ARGV[5]), tonumber(ARGV[6])
local tcap, trate = tonumber(ARGV[7]), tonumber(ARGV[8])
local tokcost, now, ttl = tonumber(ARGV[9]), tonumber(ARGV[10]), tonumber(ARGV[11])
local kspend = tonumber(redis.call('GET', KEYS[1]) or '0')
local tspend = tonumber(redis.call('GET', KEYS[2]) or '0')
local ospend = tonumber(redis.call('GET', KEYS[3]) or '0')
local rtokens = refill(KEYS[4], rcap, rrate, now)
local ttokens = refill(KEYS[5], tcap, trate, now)
local function deny(code, scope, retry)
  return {code, scope, rem(klimit, kspend), rem(tlimit, tspend),
          rem(olimit, ospend), math.floor(rtokens), math.floor(ttokens),
          tostring(retry or 0)}
end
if kspend + cost > klimit then return deny(402, 'key_budget') end
if tspend + cost > tlimit then return deny(402, 'team_budget') end
if ospend + cost > olimit then return deny(402, 'org_budget') end
if rtokens < 1 then
  return deny(429, 'key_rpm', math.max(0, (1 - rtokens) / rrate))
end
if ttokens < tokcost then
  return deny(429, 'key_tpm', math.max(0, (tokcost - ttokens) / trate))
end
redis.call('INCRBYFLOAT', KEYS[1], cost)
redis.call('INCRBYFLOAT', KEYS[2], cost)
redis.call('INCRBYFLOAT', KEYS[3], cost)
redis.call('HMSET', KEYS[4], 'tokens', rtokens - 1, 'ts', now)
redis.call('HMSET', KEYS[5], 'tokens', ttokens - tokcost, 'ts', now)
redis.call('EXPIRE', KEYS[1], ttl)
redis.call('EXPIRE', KEYS[2], ttl)
redis.call('EXPIRE', KEYS[3], ttl)
redis.call('EXPIRE', KEYS[4], ttl)
redis.call('EXPIRE', KEYS[5], ttl)
return {200, '', rem(klimit, kspend + cost), rem(tlimit, tspend + cost),
        rem(olimit, ospend + cost), math.floor(rtokens - 1),
        math.floor(ttokens - tokcost), '0'}
"""


def _sha(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


@dataclass(frozen=True)
class KeyRecord:
    key_id: str
    org_id: str
    team_id: str
    allowed_models: tuple[str, ...]
    rpm_limit: int
    tpm_limit: int
    daily_budget_usd: float


@dataclass(frozen=True)
class GovernanceDecision:
    allowed: bool
    status_code: int  # 200 | 401 | 402 | 429
    scope: str = ""
    key_remaining_usd: float = 0.0
    team_remaining_usd: float = 0.0
    org_remaining_usd: float = 0.0
    requests_remaining: int = 0
    tokens_remaining: int = 0
    retry_after: float = 0.0

    def to_payload(self) -> dict[str, Any]:
        err = {
            "type": "budget_exceeded"
            if self.status_code == 402
            else "rate_limited"
            if self.status_code == 429
            else "unauthorized",
            "scope": self.scope,
            "key_remaining_usd": self.key_remaining_usd,
            "team_remaining_usd": self.team_remaining_usd,
            "org_remaining_usd": self.org_remaining_usd,
        }
        if self.retry_after > 0:
            err["retry_after"] = self.retry_after
        return {"error": err}


class HierarchyStore:
    """Org→Team→Key registry + atomic multi-level budget enforcement."""

    def __init__(
        self,
        redis_client: Any,
        clock: Callable[[], datetime] | None = None,
        spend_ttl_seconds: int = 172_800,
    ):
        self.redis = redis_client
        self.clock = clock or (lambda: datetime.now(UTC))
        self.spend_ttl_seconds = spend_ttl_seconds

    def _day(self) -> str:
        return self.clock().astimezone(UTC).date().isoformat()

    # ------------------------------------------------------------ registry
    async def create_org(self, org_id: str, name: str, budget_usd: float) -> None:
        await self.redis.hset(
            f"gov:org:{org_id}",
            mapping={"name": name, "budget_usd": float(budget_usd), "revoked": "0"},
        )

    async def create_team(
        self, org_id: str, team_id: str, name: str, budget_usd: float
    ) -> None:
        await self.redis.hset(
            f"gov:team:{org_id}:{team_id}",
            mapping={"name": name, "budget_usd": float(budget_usd), "revoked": "0"},
        )

    async def revoke_org(self, org_id: str) -> bool:
        return bool(await self.redis.hset(f"gov:org:{org_id}", "revoked", "1"))

    async def revoke_team(self, org_id: str, team_id: str) -> bool:
        return bool(
            await self.redis.hset(f"gov:team:{org_id}:{team_id}", "revoked", "1")
        )

    async def revoke_key(self, raw_key: str) -> bool:
        return bool(await self.redis.hset(f"gov:key:{_sha(raw_key)}", "revoked", "1"))

    async def create_key(
        self,
        org_id: str,
        team_id: str,
        allowed_models: tuple[str, ...] = ("*",),
        rpm_limit: int = 100,
        tpm_limit: int = 50_000,
        daily_budget_usd: float = 10.0,
        key_id: str | None = None,
    ) -> tuple[str, KeyRecord]:
        if rpm_limit <= 0 or tpm_limit <= 0 or daily_budget_usd < 0:
            raise ValueError("rate limits must be positive, budget non-negative")
        raw_key = f"sk-{secrets.token_urlsafe(32)}"
        record = KeyRecord(
            key_id or str(uuid.uuid4()),
            org_id,
            team_id,
            tuple(allowed_models),
            rpm_limit,
            tpm_limit,
            float(daily_budget_usd),
        )
        await self.redis.hset(
            f"gov:key:{_sha(raw_key)}",
            mapping={
                "key_id": record.key_id,
                "org_id": org_id,
                "team_id": team_id,
                "allowed_models": json.dumps(list(record.allowed_models)),
                "rpm_limit": rpm_limit,
                "tpm_limit": tpm_limit,
                "daily_budget_usd": daily_budget_usd,
                "revoked": "0",
            },
        )
        await self.redis.set(f"gov:keyid:{record.key_id}", _sha(raw_key))
        return raw_key, record

    async def _hash(self, key: str) -> dict:
        data = await self.redis.hgetall(key)
        return {str(k): v for k, v in (data or {}).items()}

    async def get_key(self, raw_key: str) -> KeyRecord | None:
        """Resolve a key, honoring revocation at key, team, AND org level."""
        key_data = await self._hash(f"gov:key:{_sha(raw_key)}")
        if not key_data or str(key_data.get("revoked")) == "1":
            return None
        org_id, team_id = str(key_data["org_id"]), str(key_data["team_id"])
        org = await self._hash(f"gov:org:{org_id}")
        team = await self._hash(f"gov:team:{org_id}:{team_id}")
        if not org or not team:
            return None
        if str(org.get("revoked")) == "1" or str(team.get("revoked")) == "1":
            return None
        return KeyRecord(
            key_id=str(key_data["key_id"]),
            org_id=org_id,
            team_id=team_id,
            allowed_models=tuple(json.loads(key_data["allowed_models"])),
            rpm_limit=int(key_data["rpm_limit"]),
            tpm_limit=int(key_data["tpm_limit"]),
            daily_budget_usd=float(key_data["daily_budget_usd"]),
        )

    async def _budgets(self, record: KeyRecord) -> tuple[float, float, float]:
        org = await self._hash(f"gov:org:{record.org_id}")
        team = await self._hash(f"gov:team:{record.org_id}:{record.team_id}")
        return (
            record.daily_budget_usd,
            float(team.get("budget_usd", 0.0)),
            float(org.get("budget_usd", 0.0)),
        )

    def _spend_keys(self, record: KeyRecord, raw_key: str) -> tuple[str, str, str]:
        day = self._day()
        return (
            f"gov:spend:key:{_sha(raw_key)}:{day}",
            f"gov:spend:team:{record.org_id}:{record.team_id}:{day}",
            f"gov:spend:org:{record.org_id}:{day}",
        )

    async def get_spend(self, namespace_key: str) -> float:
        value = await self.redis.get(namespace_key)
        return float(value) if value else 0.0

    # ------------------------------------------------------------ enforce
    async def authorize(
        self,
        raw_key: str,
        estimated_cost_usd: float,
        estimated_tokens: int = 1,
    ) -> GovernanceDecision:
        """Atomically reserve estimated spend across all three levels."""
        record = await self.get_key(raw_key)
        if record is None:
            return GovernanceDecision(False, 401, "revoked_or_unknown_key")
        key_budget, team_budget, org_budget = await self._budgets(record)
        k_spend, t_spend, o_spend = self._spend_keys(record, raw_key)
        digest = _sha(raw_key)[:32]
        now = time.time()
        result = await self.redis.eval(
            GOVERNANCE_LUA,
            5,
            k_spend,
            t_spend,
            o_spend,
            f"gov:rl:req:{digest}",
            f"gov:rl:tok:{digest}",
            key_budget,
            team_budget,
            org_budget,
            float(estimated_cost_usd),
            record.rpm_limit,
            record.rpm_limit / 60.0,
            record.tpm_limit,
            record.tpm_limit / 60.0,
            max(1, int(estimated_tokens)),
            now,
            self.spend_ttl_seconds,
        )
        status = int(result[0])
        return GovernanceDecision(
            allowed=status == 200,
            status_code=status,
            scope=str(result[1]),
            key_remaining_usd=float(result[2]),
            team_remaining_usd=float(result[3]),
            org_remaining_usd=float(result[4]),
            requests_remaining=max(0, int(result[5])),
            tokens_remaining=max(0, int(result[6])),
            retry_after=float(result[7]),
        )

    async def reconcile_spend(
        self, raw_key: str, estimated_cost_usd: float, actual_cost_usd: float
    ) -> None:
        """Replace an estimated reservation with the actual (non-cached)
        cost by applying the delta to all three spend counters."""
        record = await self.get_key(raw_key)
        if record is None:
            return
        delta = float(actual_cost_usd) - float(estimated_cost_usd)
        if delta == 0.0:
            return
        for spend_key in self._spend_keys(record, raw_key):
            await self.redis.incrbyfloat(spend_key, delta)
            await self.redis.expire(spend_key, self.spend_ttl_seconds)
