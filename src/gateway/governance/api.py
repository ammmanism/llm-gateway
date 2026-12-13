"""Admin FinOps API: orgs/teams/keys provisioning, summary, CSV export.

Every endpoint is protected by a constant-time admin-key comparison
(``hmac.compare_digest`` against ``ADMIN_API_KEY`` or the injected
token). Every mutation and every failed admin auth is written to the
HMAC-chained audit log with redacted metadata only.
"""

import hashlib
import hmac
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from gateway.governance.audit_log import AuditLog, key_prefix
from gateway.governance.hierarchy import HierarchyStore
from gateway.governance.ledger import ChargebackLedger


class CreateOrgRequest(BaseModel):
    org_id: str
    name: str = ""
    budget_usd: float


class CreateTeamRequest(BaseModel):
    org_id: str
    team_id: str
    name: str = ""
    budget_usd: float


class CreateKeyRequest(BaseModel):
    org_id: str
    team_id: str
    allowed_models: list[str] = ["*"]
    rpm_limit: int = 100
    tpm_limit: int = 50_000
    daily_budget_usd: float = 10.0


def build_finops_router(
    store: HierarchyStore,
    ledger: ChargebackLedger,
    audit: AuditLog,
    admin_token: str | None = None,
) -> APIRouter:
    token = (
        admin_token if admin_token is not None else os.environ.get("ADMIN_API_KEY", "")
    )
    router = APIRouter(prefix="/admin", tags=["finops-admin"])

    async def require_admin(request: Request) -> None:
        if not token:
            raise HTTPException(503, detail={"error": {"type": "admin_not_configured"}})
        auth = request.headers.get("Authorization", "")
        presented = (
            auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        ) or request.headers.get("X-Admin-Key", "")
        if not hmac.compare_digest(presented, token):
            await audit.record_security_event(
                "security.admin_auth_failed",
                {"path": request.url.path, "method": request.method},
            )
            raise HTTPException(401, detail={"error": {"type": "unauthorized"}})

    @router.post("/orgs", status_code=201, dependencies=[Depends(require_admin)])
    async def create_org(body: CreateOrgRequest):
        await store.create_org(body.org_id, body.name or body.org_id, body.budget_usd)
        await audit.record(
            "admin",
            "org.created",
            {"org_id": body.org_id, "budget_usd": body.budget_usd},
        )
        return {"org_id": body.org_id, "budget_usd": body.budget_usd}

    @router.post("/orgs/{org_id}/revoke", dependencies=[Depends(require_admin)])
    async def revoke_org(org_id: str):
        existed = await store.revoke_org(org_id)
        await audit.record("admin", "org.revoked", {"org_id": org_id})
        return {"org_id": org_id, "revoked": bool(existed)}

    @router.post("/teams", status_code=201, dependencies=[Depends(require_admin)])
    async def create_team(body: CreateTeamRequest):
        await store.create_team(
            body.org_id, body.team_id, body.name or body.team_id, body.budget_usd
        )
        await audit.record(
            "admin",
            "team.created",
            {
                "org_id": body.org_id,
                "team_id": body.team_id,
                "budget_usd": body.budget_usd,
            },
        )
        return {
            "org_id": body.org_id,
            "team_id": body.team_id,
            "budget_usd": body.budget_usd,
        }

    @router.post("/keys", status_code=201, dependencies=[Depends(require_admin)])
    async def create_key(body: CreateKeyRequest):
        raw_key, record = await store.create_key(
            body.org_id,
            body.team_id,
            tuple(body.allowed_models),
            body.rpm_limit,
            body.tpm_limit,
            body.daily_budget_usd,
        )
        await audit.record(
            "admin",
            "key.created",
            {
                "org_id": record.org_id,
                "team_id": record.team_id,
                "key_id": record.key_id,
                "key_hash": hashlib.sha256(raw_key.encode()).hexdigest(),
                "key_prefix": key_prefix(raw_key),
                "daily_budget_usd": record.daily_budget_usd,
            },
        )
        return {
            "key_id": record.key_id,
            "api_key": raw_key,  # shown once
            "org_id": record.org_id,
            "team_id": record.team_id,
            "allowed_models": list(record.allowed_models),
            "rpm_limit": record.rpm_limit,
            "tpm_limit": record.tpm_limit,
            "daily_budget_usd": record.daily_budget_usd,
        }

    @router.get("/finops/summary", dependencies=[Depends(require_admin)])
    async def finops_summary():
        aggregates = await ledger.aggregate()
        totals = {
            "requests": sum(int(r["requests"] or 0) for r in aggregates),
            "cost_usd": sum(float(r["cost_usd"] or 0) for r in aggregates),
            "cost_saved_usd": sum(float(r["cost_saved_usd"] or 0) for r in aggregates),
        }
        return {"totals": totals, "by_org_team_model": [_clean(r) for r in aggregates]}

    @router.get("/finops/export", dependencies=[Depends(require_admin)])
    async def finops_export(format: str = "csv"):
        if format != "csv":
            raise HTTPException(
                400,
                detail={
                    "error": {
                        "type": "invalid_request",
                        "message": "format must be csv",
                    }
                },
            )
        body = await ledger.export_csv()
        return PlainTextResponse(
            body,
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=chargeback_ledger.csv"
            },
        )

    return router


def _clean(row: dict[str, Any]) -> dict[str, Any]:
    return {k: (float(v) if isinstance(v, float) else v) for k, v in dict(row).items()}
