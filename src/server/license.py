"""Helpers for local entitlement checks inside the gateway."""

from __future__ import annotations

from typing import Any
import asyncio
from copy import deepcopy
from time import perf_counter

from fastapi import HTTPException, Request, status

from ati_shared_sdk.common.license_state import LocalLicenseManager

__all__ = [
    "get_license_manager",
    "get_license_snapshot",
    "refresh_cloud_license",
    "is_service_licensed",
    "require_service_license",
    "require_runtime_entitlement",
    "require_screeners_access",
    "screeners_access_allowed",
    "subscription_upgrade_detail",
]

RESEARCH_ENTITLEMENTS = {
    "local_trading.enabled",
    "local_trading.exit_rules.enabled",
    "local_trading.logs.enabled",
    "local_trading.monitoring.enabled",
    "local_trading.risk.enabled",
}


def subscription_upgrade_detail(
    *,
    feature: str,
    entitlement: str | None = None,
    required_plan: str | None = None,
) -> dict[str, Any]:
    target_plan = required_plan or (
        "research" if entitlement in RESEARCH_ENTITLEMENTS else "pro"
    )
    return {
        "code": "cloud_subscription_upgrade_required",
        "message": f"{feature} is not included in your current membership. Choose a plan to continue.",
        "feature": feature,
        "requiredPlan": target_plan,
        "entitlement": entitlement,
    }


def get_license_manager(request: Request) -> LocalLicenseManager:
    manager = getattr(request.app.state, "license_manager", None)
    if isinstance(manager, LocalLicenseManager):
        return manager
    manager = LocalLicenseManager.default()
    request.app.state.license_manager = manager
    return manager


def get_license_snapshot(request: Request) -> dict[str, Any]:
    cached = getattr(request.state, "request_license_snapshot", None)
    if cached is not None:
        return deepcopy(cached)
    return get_license_manager(request).snapshot()


async def load_request_license_snapshot(request: Request, manager=None) -> dict[str, Any]:
    """One current authorization read per request; synchronous I/O runs off-loop."""
    cached = getattr(request.state, "request_license_snapshot", None)
    if cached is None:
        started = perf_counter()
        manager = manager if manager is not None else get_license_manager(request)
        cached = await asyncio.to_thread(manager.snapshot)
        request.state.request_license_snapshot = deepcopy(cached)
        request.state.license_read_ms = (perf_counter() - started) * 1000
    return deepcopy(cached)


def refresh_cloud_license(manager: LocalLicenseManager) -> dict[str, Any]:
    """Let Cloud renew a bound lease even when its local deadline has elapsed."""
    state = manager.revalidate_cloud_binding()
    lease = state.get("runtime_lease")
    if (
        state.get("environment_id")
        and state.get("license_state") != "revoked"
        and isinstance(lease, dict)
        and lease.get("cloud_lease_id")
        and lease.get("license_status", "active") == "active"
    ):
        # Cloud still checks authentication, binding and membership. Local
        # expiry must not prevent a valid online grant from being refreshed.
        return manager.renew_runtime_lease()
    return state


def is_service_licensed(request: Request, service_name: str) -> bool:
    manager = get_license_manager(request)
    if manager.is_service_allowed(service_name):
        return True
    snapshot = manager.snapshot()
    cloud_authorization = snapshot.get("cloud_authorization")
    if not isinstance(cloud_authorization, dict) or not cloud_authorization.get("enabled"):
        return False
    try:
        manager.heartbeat_runtime_lease()
    except Exception:
        return False
    return manager.is_service_allowed(service_name)


def require_service_license(request: Request, service_name: str, *, label: str | None = None) -> None:
    if is_service_licensed(request, service_name):
        return
    feature = label or service_name.replace("_", " ")
    required_plan = "pro" if service_name in {"audit", "strategy_spec"} else "research"
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=subscription_upgrade_detail(
            feature=feature,
            required_plan=required_plan,
        ),
    )


def require_runtime_entitlement(request: Request, entitlement: str, *, label: str | None = None) -> None:
    """Enforce a local capability from the cloud-issued runtime lease."""
    snapshot = get_license_snapshot(request)
    lease = snapshot.get("runtime_lease")
    if isinstance(lease, dict) and (
        lease.get("is_admin") is True
        or (lease.get("user_id") == "user_admin" and lease.get("tenant_id") == "tenant_admin")
    ):
        return
    entitlements = lease.get("entitlements") if isinstance(lease, dict) else None
    if isinstance(entitlements, dict) and entitlements.get(entitlement) is True:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=subscription_upgrade_detail(
            feature=label or entitlement,
            entitlement=entitlement,
        ),
    )


def screeners_access_allowed(app: Any) -> bool:
    """Return true for a current cloud-issued service and entitlement grant."""

    settings = getattr(app.state, "settings", None)
    if getattr(settings, "screeners_admin_preview_enabled", False) is not True:
        return False
    manager = getattr(app.state, "license_manager", None)
    if not isinstance(manager, LocalLicenseManager):
        return False
    snapshot = manager.snapshot()
    lease = snapshot.get("runtime_lease")
    if not isinstance(lease, dict):
        return False
    entitlements = lease.get("entitlements")
    return (
        manager.is_service_allowed("screeners")
        and isinstance(entitlements, dict)
        and entitlements.get("local_trading.screeners.enabled") is True
    )


def require_screeners_access(request: Request) -> None:
    """Enforce deployment availability and the active cloud-issued membership grant."""

    settings = getattr(request.app.state, "settings", None)
    if getattr(settings, "screeners_admin_preview_enabled", False) is not True:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    manager = get_license_manager(request)
    snapshot = manager.snapshot()
    lease = snapshot.get("runtime_lease")
    if not isinstance(lease, dict):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "screeners_runtime_lease_required"},
        )
    require_service_license(request, "screeners", label="Screeners")
    entitlements = lease.get("entitlements")
    if not isinstance(entitlements, dict) or entitlements.get(
        "local_trading.screeners.enabled"
    ) is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "screeners_entitlement_required"},
        )
