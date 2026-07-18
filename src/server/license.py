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
]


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
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"{label or service_name} feature_not_licensed",
    )


def require_runtime_entitlement(request: Request, entitlement: str, *, label: str | None = None) -> None:
    """Enforce Pro-only local capabilities from the cloud-issued runtime lease."""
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
        detail={"code": "subscription_required", "feature": label or entitlement, "requiredPlan": "pro"},
    )
