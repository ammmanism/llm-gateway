"""Persistent FinOps chargeback ledger (SQLite default, Postgres via env).

One row per request with full attribution (org/team/key-hash/model/
provider/cache status/tokens/costs/latency/status). SQLite via aiosqlite
is the zero-config default; when ``DATABASE_URL`` starts with
``postgres`` the same schema is served by asyncpg. Only key **hashes**
are stored — never raw keys.
"""

import csv
import io
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

UTC = timezone.utc  # datetime.UTC exists only on Python 3.11+

COLUMNS = [
    "request_id",
    "timestamp",
    "org_id",
    "team_id",
    "key_hash",
    "model",
    "provider",
    "cache_status",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "cost_usd",
    "cost_saved_usd",
    "latency_ms",
    "status_code",
]

_CREATE_SQLITE = """
CREATE TABLE IF NOT EXISTS chargeback_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT, timestamp TEXT, org_id TEXT, team_id TEXT,
    key_hash TEXT, model TEXT, provider TEXT, cache_status TEXT,
    input_tokens INTEGER, cached_input_tokens INTEGER, output_tokens INTEGER,
    cost_usd REAL, cost_saved_usd REAL, latency_ms REAL, status_code INTEGER
)"""

_CREATE_PG = """
CREATE TABLE IF NOT EXISTS chargeback_ledger (
    id BIGSERIAL PRIMARY KEY,
    request_id TEXT, timestamp TEXT, org_id TEXT, team_id TEXT,
    key_hash TEXT, model TEXT, provider TEXT, cache_status TEXT,
    input_tokens INTEGER, cached_input_tokens INTEGER, output_tokens INTEGER,
    cost_usd DOUBLE PRECISION, cost_saved_usd DOUBLE PRECISION,
    latency_ms DOUBLE PRECISION, status_code INTEGER
)"""


@dataclass
class LedgerEntry:
    request_id: str
    org_id: str
    team_id: str
    key_hash: str
    model: str
    provider: str
    cache_status: str  # hit | miss | bypass
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cost_saved_usd: float = 0.0
    latency_ms: float = 0.0
    status_code: int = 200
    timestamp: str = ""

    def as_row(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "timestamp": self.timestamp or datetime.now(UTC).isoformat(),
            "org_id": self.org_id,
            "team_id": self.team_id,
            "key_hash": self.key_hash,
            "model": self.model,
            "provider": self.provider,
            "cache_status": self.cache_status,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "cost_saved_usd": self.cost_saved_usd,
            "latency_ms": self.latency_ms,
            "status_code": self.status_code,
        }


class ChargebackLedger:
    """Async chargeback ledger over SQLite (default) or PostgreSQL."""

    def __init__(self, sqlite_path: str | None = None, database_url: str | None = None):
        url = (
            database_url
            if database_url is not None
            else os.environ.get("DATABASE_URL", "")
        )
        self._is_pg = url.startswith(("postgres://", "postgresql://"))
        self._database_url = url
        self._sqlite_path = sqlite_path or os.environ.get(
            "LEDGER_SQLITE_PATH", "data/chargeback_ledger.sqlite3"
        )
        self._conn: Any = None
        self._pool: Any = None

    async def init(self) -> None:
        if self._conn is not None or self._pool is not None:
            return
        if self._is_pg:
            import asyncpg

            self._pool = await asyncpg.create_pool(self._database_url)
            async with self._pool.acquire() as conn:
                await conn.execute(_CREATE_PG)
        else:
            import aiosqlite

            parent = os.path.dirname(os.path.abspath(self._sqlite_path))
            os.makedirs(parent, exist_ok=True)
            self._conn = await aiosqlite.connect(self._sqlite_path)
            await self._conn.execute(_CREATE_SQLITE)
            await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def record(self, entry: LedgerEntry) -> None:
        await self.init()
        row = entry.as_row()
        placeholders = ",".join(
            "?" if not self._is_pg else f"${i + 1}" for i in range(len(COLUMNS))
        )
        columns = ",".join(COLUMNS)
        sql = f"INSERT INTO chargeback_ledger ({columns}) VALUES ({placeholders})"
        values = [row[c] for c in COLUMNS]
        if self._is_pg:
            async with self._pool.acquire() as conn:
                await conn.execute(sql, *values)
        else:
            await self._conn.execute(sql, values)
            await self._conn.commit()

    async def aggregate(self) -> list[dict[str, Any]]:
        """Exact USD totals grouped by org/team/model."""
        await self.init()
        sql = (
            "SELECT org_id, team_id, model, COUNT(*) AS requests, "
            "SUM(input_tokens) AS input_tokens, "
            "SUM(cached_input_tokens) AS cached_input_tokens, "
            "SUM(output_tokens) AS output_tokens, "
            "SUM(cost_usd) AS cost_usd, SUM(cost_saved_usd) AS cost_saved_usd "
            "FROM chargeback_ledger GROUP BY org_id, team_id, model "
            "ORDER BY org_id, team_id, model"
        )
        if self._is_pg:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(sql)
            return [dict(r) for r in rows]
        cursor = await self._conn.execute(sql)
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in await cursor.fetchall()]

    async def export_csv(self) -> str:
        await self.init()
        sql = f"SELECT {','.join(COLUMNS)} FROM chargeback_ledger ORDER BY id"
        if self._is_pg:
            async with self._pool.acquire() as conn:
                rows = [dict(r) for r in await conn.fetch(sql)]
        else:
            cursor = await self._conn.execute(sql)
            names = [d[0] for d in cursor.description]
            rows = [dict(zip(names, r)) for r in await cursor.fetchall()]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
        return buffer.getvalue()
