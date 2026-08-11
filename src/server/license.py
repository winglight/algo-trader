"""Helpers for local entitlement checks inside the gateway."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, status

from ati_shared_sdk.common.license_state import LocalLicenseManager

__all__ = [
    "get_license_manager",
    "get_license_snapshot",
    "is_service_licensed",
    "require_service_license",
    "require_runtime_entitlement",
    "require_screeners_admin_preview",
    "screeners_admin_preview_allowed",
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
    return get_license_manager(request).snapshot()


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
    required_plan = "pro" if service_name in {"audit", "simulation", "strategy_spec"} else "research"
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


def screeners_admin_preview_allowed(app: Any) -> bool:
    """Return true only for a current cloud-issued platform-admin lease."""

    settings = getattr(app.state, "settings", None)
    if getattr(settings, "screeners_admin_preview_enabled", False) is not True:
        return False
    manager = getattr(app.state, "license_manager", None)
    if not isinstance(manager, LocalLicenseManager):
        return False
    snapshot = manager.snapshot()
    lease = snapshot.get("runtime_lease")
    if not isinstance(lease, dict) or lease.get("is_admin") is not True:
        return False
    entitlements = lease.get("entitlements")
    return (
        manager.is_service_allowed("screeners")
        and isinstance(entitlements, dict)
        and entitlements.get("local_trading.screeners.enabled") is True
    )


def require_screeners_admin_preview(request: Request) -> None:
    """Enforce deployment flag, service grant, entitlement, and platform admin."""

    settings = getattr(request.app.state, "settings", None)
    if getattr(settings, "screeners_admin_preview_enabled", False) is not True:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    manager = get_license_manager(request)
    snapshot = manager.snapshot()
    lease = snapshot.get("runtime_lease")
    if not isinstance(lease, dict) or lease.get("is_admin") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "screeners_platform_admin_required"},
        )
    require_service_license(request, "screeners", label="Screeners admin preview")
    entitlements = lease.get("entitlements")
    if not isinstance(entitlements, dict) or entitlements.get(
        "local_trading.screeners.enabled"
    ) is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "screeners_entitlement_required"},
        )
