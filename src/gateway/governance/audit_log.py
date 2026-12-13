"""Tamper-evident HMAC-SHA256 chained audit log.

Each entry's hash commits to its predecessor:

    entry_hash = HMAC-SHA256(audit_secret,
                             prev_hash || canonical_payload)

so altering any historical row breaks verification at that row, and
deleting a row breaks the sequence linkage — ``verify_audit_chain``
reports the exact corrupted entry IDs. Metadata is sanitized before
storage: raw keys/secrets/PII fields are redacted, key material is
referenced by SHA-256 prefix only. Appends are serialized with an
asyncio lock (single-writer chain); storage is SQLite via aiosqlite.
"""

import asyncio
import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from gateway.cache.serde import dumps_canonical, loads

UTC = timezone.utc
GENESIS_HASH = "0" * 64
_REDACT_MARKERS = (
    "raw_key",
    "api_key",
    "secret",
    "password",
    "token",
    "prompt",
    "content",
    "authorization",
)
_ALLOWED_KEY_FIELDS = {"key_hash", "key_prefix", "key_id"}


def sanitize_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Strip secrets/PII: redact marked fields, truncate long strings."""
    clean: dict[str, Any] = {}
    for key, value in metadata.items():
        lowered = str(key).lower()
        if lowered in _ALLOWED_KEY_FIELDS:
            clean[key] = str(value)[:64]
        elif any(marker in lowered for marker in _REDACT_MARKERS):
            clean[key] = "[REDACTED]"
        elif isinstance(value, str):
            clean[key] = value[:200]
        else:
            clean[key] = value
    return clean


def key_prefix(raw_key: str) -> str:
    """Safe identifier for logs/audit: first 12 chars of the SHA-256."""
    return hashlib.sha256(raw_key.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    timestamp: str
    actor: str
    action: str
    metadata: dict[str, Any]
    prev_hash: str
    entry_hash: str


@dataclass(frozen=True)
class ChainVerification:
    ok: bool
    entries_checked: int
    corrupted_ids: list[int]
    reason: str = ""


class AuditLog:
    """Append-only HMAC-chained audit log on SQLite."""

    def __init__(self, db_path: str | None = None, secret: str | None = None):
        self._db_path = db_path or os.environ.get(
            "AUDIT_LOG_PATH", "data/audit_log.sqlite3"
        )
        self._secret = (
            secret or os.environ.get("AUDIT_SECRET") or "dev-insecure-audit-secret"
        ).encode()
        self._conn: Any = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> None:
        if self._conn is not None:
            return
        import aiosqlite

        parent = os.path.dirname(os.path.abspath(self._db_path))
        os.makedirs(parent, exist_ok=True)
        self._conn = await aiosqlite.connect(self._db_path)
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS audit_entries ("
            "seq INTEGER PRIMARY KEY, timestamp TEXT, actor TEXT, "
            "action TEXT, metadata_json TEXT, prev_hash TEXT, "
            "entry_hash TEXT)"
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _compute_hash(self, prev_hash: str, payload: dict[str, Any]) -> str:
        canonical = dumps_canonical(payload)
        return hmac.new(
            self._secret, prev_hash.encode() + canonical, hashlib.sha256
        ).hexdigest()

    async def record(
        self, actor: str, action: str, metadata: dict[str, Any] | None = None
    ) -> AuditEntry:
        await self._ensure()
        clean = sanitize_metadata(metadata or {})
        async with self._lock:
            cursor = await self._conn.execute(
                "SELECT seq, entry_hash FROM audit_entries ORDER BY seq DESC LIMIT 1"
            )
            last = await cursor.fetchone()
            seq = (last[0] + 1) if last else 1
            prev_hash = last[1] if last else GENESIS_HASH
            timestamp = datetime.now(UTC).isoformat()
            payload = {
                "seq": seq,
                "timestamp": timestamp,
                "actor": actor,
                "action": action,
                "metadata": clean,
            }
            entry_hash = self._compute_hash(prev_hash, payload)
            await self._conn.execute(
                "INSERT INTO audit_entries VALUES (?,?,?,?,?,?,?)",
                (
                    seq,
                    timestamp,
                    actor,
                    action,
                    dumps_canonical(clean).decode("utf-8"),
                    prev_hash,
                    entry_hash,
                ),
            )
            await self._conn.commit()
        return AuditEntry(seq, timestamp, actor, action, clean, prev_hash, entry_hash)

    async def record_security_event(
        self, action: str, metadata: dict[str, Any] | None = None
    ) -> AuditEntry:
        """Convenience for 401/403/injection/SSRF blocks (actor=system)."""
        return await self.record("system", action, metadata)

    async def entries(self) -> list[AuditEntry]:
        await self._ensure()
        cursor = await self._conn.execute(
            "SELECT seq, timestamp, actor, action, metadata_json, "
            "prev_hash, entry_hash FROM audit_entries ORDER BY seq"
        )
        return [
            AuditEntry(
                seq=r[0],
                timestamp=r[1],
                actor=r[2],
                action=r[3],
                metadata=loads(r[4]),
                prev_hash=r[5],
                entry_hash=r[6],
            )
            for r in await cursor.fetchall()
        ]

    async def verify_audit_chain(self) -> ChainVerification:
        entries = await self.entries()
        corrupted: list[int] = []
        reasons: list[str] = []
        expected_prev = GENESIS_HASH
        expected_seq = 1
        for entry in entries:
            problems = []
            if entry.seq != expected_seq:
                problems.append(f"sequence gap: expected {expected_seq}")
            if entry.prev_hash != expected_prev:
                problems.append("prev_hash linkage broken")
            payload = {
                "seq": entry.seq,
                "timestamp": entry.timestamp,
                "actor": entry.actor,
                "action": entry.action,
                "metadata": entry.metadata,
            }
            if self._compute_hash(entry.prev_hash, payload) != entry.entry_hash:
                problems.append("entry_hash mismatch (HMAC)")
            if problems:
                corrupted.append(entry.seq)
                reasons.append(f"entry {entry.seq}: {'; '.join(problems)}")
            expected_prev = entry.entry_hash
            expected_seq = entry.seq + 1
        return ChainVerification(
            ok=not corrupted,
            entries_checked=len(entries),
            corrupted_ids=corrupted,
            reason="; ".join(reasons[:3]),
        )


async def verify_audit_chain(
    db_path: str | None = None, secret: str | None = None
) -> ChainVerification:
    """Functional API: verify a stored chain end-to-end."""
    log = AuditLog(db_path=db_path, secret=secret)
    try:
        return await log.verify_audit_chain()
    finally:
        await log.close()
