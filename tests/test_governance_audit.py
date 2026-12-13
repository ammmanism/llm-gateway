"""Hierarchical FinOps + HMAC audit verification (PR #8).

Offline: fakeredis for governance Lua, tmp-path SQLite for ledger/audit.
Proves zero overspend under a 50-way concurrent race on a tight team
budget, org-revocation cascade, exact ledger aggregates, and audit
chain tamper/deletion detection.
"""

import asyncio
import csv
import hashlib
import io

import aiosqlite
import httpx
import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI

from gateway.governance import (
    AuditLog,
    ChargebackLedger,
    HierarchyStore,
    LedgerEntry,
    build_finops_router,
    verify_audit_chain,
)
from gateway.governance.cli import main as cli_main

SECRET = "test-audit-secret"


@pytest_asyncio.fixture
async def redis_client():
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


async def make_hierarchy(
    redis_client,
    team_budget=1.0,
    key_budget=100.0,
    org_budget=100.0,
    rpm=100_000,
    tpm=10_000_000,
):
    store = HierarchyStore(redis_client)
    await store.create_org("org-acme", "Acme", org_budget)
    await store.create_team("org-acme", "team-eng", "Eng", team_budget)
    raw, record = await store.create_key(
        "org-acme", "team-eng", ("mock-model",), rpm, tpm, key_budget
    )
    return store, raw, record


@pytest.mark.asyncio
async def test_concurrent_team_budget_zero_overspend(redis_client):
    store, raw, record = await make_hierarchy(redis_client, team_budget=1.00)
    decisions = await asyncio.gather(
        *(
            store.authorize(raw, estimated_cost_usd=0.03, estimated_tokens=10)
            for _ in range(50)
        )
    )
    allowed = [d for d in decisions if d.allowed]
    denied = [d for d in decisions if not d.allowed]
    assert len(allowed) == 33  # floor(1.00 / 0.03) = 33
    assert len(denied) == 17
    assert all(d.status_code == 402 and d.scope == "team_budget" for d in denied)
    assert all(d.to_payload()["error"]["scope"] == "team_budget" for d in denied)
    team_key = f"gov:spend:team:org-acme:team-eng:{store._day()}"
    spent = await store.get_spend(team_key)
    assert spent == pytest.approx(0.99)
    assert spent <= 1.00  # zero overspend under the race
    assert allowed[0].team_remaining_usd >= 0


@pytest.mark.asyncio
async def test_rate_scope_429_and_budget_scopes(redis_client):
    store, raw, _ = await make_hierarchy(redis_client, rpm=5)
    decisions = await asyncio.gather(
        *(
            store.authorize(raw, estimated_cost_usd=0.0001, estimated_tokens=1)
            for _ in range(8)
        )
    )
    allowed = [d for d in decisions if d.allowed]
    denied = [d for d in decisions if not d.allowed]
    assert len(allowed) == 5
    assert all(d.status_code == 429 and d.scope == "key_rpm" for d in denied)
    assert all(d.retry_after > 0 for d in denied)


@pytest.mark.asyncio
async def test_revoke_org_blocks_teams_and_keys(redis_client):
    store, raw, _ = await make_hierarchy(redis_client)
    assert (await store.authorize(raw, 0.01, 1)).allowed
    await store.revoke_org("org-acme")
    assert await store.get_key(raw) is None
    after = await store.authorize(raw, 0.01, 1)
    assert not after.allowed and after.status_code == 401

    store2, raw2, _ = await make_hierarchy(redis_client, team_budget=5.0)
    await store2.revoke_team("org-acme", "team-eng")
    assert await store2.get_key(raw2) is None


@pytest.mark.asyncio
async def test_reconcile_spend_adjusts_all_levels(redis_client):
    store, raw, record = await make_hierarchy(redis_client)
    assert (await store.authorize(raw, 0.50, 1)).allowed
    await store.reconcile_spend(raw, estimated_cost_usd=0.50, actual_cost_usd=0.20)
    day = store._day()
    key_spend = await store.get_spend(
        f"gov:spend:key:{hashlib.sha256(raw.encode()).hexdigest()}:{day}"
    )
    team_spend = await store.get_spend(f"gov:spend:team:org-acme:team-eng:{day}")
    org_spend = await store.get_spend(f"gov:spend:org:org-acme:{day}")
    assert key_spend == pytest.approx(0.20)
    assert team_spend == pytest.approx(0.20)
    assert org_spend == pytest.approx(0.20)


@pytest_asyncio.fixture
async def ledger(tmp_path):
    led = ChargebackLedger(sqlite_path=str(tmp_path / "ledger.sqlite3"))
    yield led
    await led.close()


def entry(
    org="org-acme",
    team="team-eng",
    model="mock-model",
    status="miss",
    cost=0.10,
    saved=0.0,
):
    return LedgerEntry(
        request_id="r",
        org_id=org,
        team_id=team,
        key_hash="abc123",
        model=model,
        provider="mock-primary",
        cache_status=status,
        input_tokens=100,
        cached_input_tokens=0,
        output_tokens=50,
        cost_usd=cost,
        cost_saved_usd=saved,
        latency_ms=12.5,
        status_code=200,
    )


@pytest.mark.asyncio
async def test_ledger_aggregates_exact_by_org_team_model(ledger):
    await ledger.record(entry(cost=0.10, saved=0.0))
    await ledger.record(entry(cost=0.0, saved=0.05, status="hit"))
    await ledger.record(entry(model="other", cost=0.25))
    await ledger.record(entry(org="org-globex", team="team-ops", cost=1.00))
    aggregates = await ledger.aggregate()
    by_key = {(r["org_id"], r["team_id"], r["model"]): r for r in aggregates}
    acme = by_key[("org-acme", "team-eng", "mock-model")]
    assert acme["requests"] == 2
    assert acme["cost_usd"] == pytest.approx(0.10)
    assert acme["cost_saved_usd"] == pytest.approx(0.05)
    assert acme["input_tokens"] == 200 and acme["output_tokens"] == 100
    assert by_key[("org-acme", "team-eng", "other")]["cost_usd"] == pytest.approx(0.25)
    assert by_key[("org-globex", "team-ops", "mock-model")][
        "cost_usd"
    ] == pytest.approx(1.00)

    csv_text = await ledger.export_csv()
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 4
    assert sum(float(r["cost_usd"]) for r in rows) == pytest.approx(1.35)
    assert rows[0]["key_hash"] == "abc123"  # hash only, never raw keys


@pytest.mark.asyncio
async def test_audit_chain_valid_then_tamper_and_delete_detected(tmp_path):
    db = str(tmp_path / "audit.sqlite3")
    log = AuditLog(db_path=db, secret=SECRET)
    try:
        await log.record("admin", "org.created", {"org_id": "org-acme"})
        await log.record(
            "admin", "key.created", {"key_hash": "ab" * 32, "api_key_raw": "sk-leak-me"}
        )
        await log.record_security_event(
            "security.admin_auth_failed", {"path": "/admin/keys"}
        )
        result = await log.verify_audit_chain()
        assert result.ok and result.entries_checked == 3
        # Raw secret material never lands in the log.
        entries = await log.entries()
        assert entries[1].metadata["api_key_raw"] == "[REDACTED]"
    finally:
        await log.close()

    # Single-byte tamper of a stored row.
    conn = await aiosqlite.connect(db)
    await conn.execute(
        "UPDATE audit_entries SET metadata_json = "
        "replace(metadata_json, 'org-acme', 'org-acmf') WHERE seq = 1"
    )
    await conn.commit()
    await conn.close()
    result = await verify_audit_chain(db_path=db, secret=SECRET)
    assert not result.ok and 1 in result.corrupted_ids

    # Fresh chain: deletion of a middle row breaks sequence + linkage.
    db2 = str(tmp_path / "audit2.sqlite3")
    log2 = AuditLog(db_path=db2, secret=SECRET)
    for i in range(3):
        await log2.record("admin", "key.created", {"key_id": f"k{i}"})
    await log2.close()
    conn = await aiosqlite.connect(db2)
    await conn.execute("DELETE FROM audit_entries WHERE seq = 2")
    await conn.commit()
    await conn.close()
    result = await verify_audit_chain(db_path=db2, secret=SECRET)
    assert not result.ok
    assert 3 in result.corrupted_ids  # linkage break surfaces at next row


def test_cli_verify_audit_exit_codes(tmp_path, capsys):
    # Sync test: cli.main() drives its own event loop via asyncio.run.
    db = str(tmp_path / "audit.sqlite3")

    async def seed():
        log = AuditLog(db_path=db, secret=SECRET)
        await log.record("admin", "org.created", {"org_id": "org-acme"})
        await log.close()

    asyncio.run(seed())
    assert cli_main(["verify-audit", "--db", db, "--secret", SECRET]) == 0
    assert "OK" in capsys.readouterr().out

    async def tamper():
        conn = await aiosqlite.connect(db)
        await conn.execute("UPDATE audit_entries SET actor = 'mallory' WHERE seq = 1")
        await conn.commit()
        await conn.close()

    asyncio.run(tamper())
    assert cli_main(["verify-audit", "--db", db, "--secret", SECRET]) == 1
    assert "CORRUPTED" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_admin_finops_endpoints(redis_client, ledger, tmp_path):
    store = HierarchyStore(redis_client)
    audit = AuditLog(db_path=str(tmp_path / "audit.sqlite3"), secret=SECRET)
    app = FastAPI()
    app.include_router(
        build_finops_router(store, ledger, audit, admin_token="adm-secret")
    )
    admin = {"Authorization": "Bearer adm-secret"}

    async def call(method, path, **kw):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            return await client.request(method, path, **kw)

    try:
        assert (
            await call("POST", "/admin/orgs", json={"org_id": "o", "budget_usd": 1})
        ).status_code == 401
        created = await call(
            "POST",
            "/admin/orgs",
            headers=admin,
            json={"org_id": "org-acme", "name": "Acme", "budget_usd": 500.0},
        )
        assert created.status_code == 201
        await call(
            "POST",
            "/admin/teams",
            headers=admin,
            json={"org_id": "org-acme", "team_id": "team-eng", "budget_usd": 100.0},
        )
        key_resp = await call(
            "POST",
            "/admin/keys",
            headers=admin,
            json={
                "org_id": "org-acme",
                "team_id": "team-eng",
                "daily_budget_usd": 10.0,
            },
        )
        assert key_resp.status_code == 201
        assert key_resp.json()["api_key"].startswith("sk-")

        await ledger.record(entry(cost=0.42, saved=0.07))
        summary = await call("GET", "/admin/finops/summary", headers=admin)
        assert summary.status_code == 200
        body = summary.json()
        assert body["totals"]["requests"] == 1
        assert body["totals"]["cost_usd"] == pytest.approx(0.42)
        assert body["totals"]["cost_saved_usd"] == pytest.approx(0.07)

        export = await call("GET", "/admin/finops/export?format=csv", headers=admin)
        assert export.status_code == 200
        assert "chargeback_ledger.csv" in export.headers["content-disposition"]
        assert "0.42" in export.text
        # Mutations + failed auth were all chained into the audit log.
        assert (await audit.verify_audit_chain()).ok
    finally:
        await audit.close()
