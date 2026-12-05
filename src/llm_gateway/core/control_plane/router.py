from fastapi import APIRouter

router = APIRouter(prefix="/admin", tags=["admin"])

_cache_manager = None
_quota_manager = None
_budget_enforcer = None
_health_checker = None


def init_admin_deps(cache_manager, quota_manager, budget_enforcer, health_checker):
    """Wire admin dependencies (idempotent)."""
    global _cache_manager, _quota_manager, _budget_enforcer, _health_checker
    _cache_manager = cache_manager
    _quota_manager = quota_manager
    _budget_enforcer = budget_enforcer
    _health_checker = health_checker


@router.get("/status")
async def get_system_status():
    return {
        "status": "operational",
        "dependencies_wired": {
            "cache_manager": _cache_manager is not None,
            "quota_manager": _quota_manager is not None,
            "budget_enforcer": _budget_enforcer is not None,
            "health_checker": _health_checker is not None,
        },
    }
