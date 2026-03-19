from __future__ import annotations

import logging
from typing import Mapping
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from src.server.discovery import ServiceDiscoveryError
from src.server.security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["audit"])
compat_router = APIRouter(prefix="/api", tags=["audit"], include_in_schema=False)

LOGGER = logging.getLogger(__name__)


def _normalize_base_url(value: str | None) -> str | None:
    if not value:
        return None
    stripped = value.strip().rstrip("/")
    return stripped or None


def _is_localhost_url(value: str | None) -> bool:
    if not value:
        return False
    lowered = value.strip().lower()
    return (
        lowered.startswith("http://localhost")
        or lowered.startswith("https://localhost")
        or lowered.startswith("http://127.0.0.1")
        or lowered.startswith("https://127.0.0.1")
    )


def _base_url_from_health(health_url: str | None) -> str | None:
    if not health_url:
        return None
    parsed = urlparse(health_url)
    if not parsed.scheme or not parsed.netloc:
        return None
    path = parsed.path or ""
    if path.endswith("/healthz"):
        path = path[: -len("/healthz")]
    path = path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


async def _resolve_audit_service_url(request: Request) -> tuple[str | None, float, str | None]:
    settings = getattr(request.app.state, "settings", None)
    timeout = getattr(settings, "audit_request_timeout", 5.0)
    base_url = _normalize_base_url(getattr(settings, "audit_service_url", None))
    if base_url and not _is_localhost_url(base_url):
        return base_url, timeout, None

    registry = getattr(request.app.state, "service_registry", None)
    if registry is not None:
        try:
            service = registry.get("audit")
        except Exception:
            service = None
        if service is not None:
            registry_url = _base_url_from_health(getattr(service, "health_url", None))
            if registry_url and (not base_url or _is_localhost_url(base_url)):
                return registry_url, timeout, None

    discovery = getattr(request.app.state, "service_discovery", None)
    if discovery is None:
        if base_url:
            return base_url, timeout, None
        return None, timeout, "Audit service discovery is not configured"

    last_error: str | None = None
    for name in ("audit", "audit-service"):
        try:
            instance = await discovery.get_service(name)
        except ServiceDiscoveryError as exc:
            last_error = str(exc)
            continue
        if instance is not None and instance.url:
            resolved = _normalize_base_url(instance.url)
            if resolved and (not base_url or not _is_localhost_url(base_url)):
                return resolved, timeout, None
            if resolved and _is_localhost_url(base_url):
                return resolved, timeout, None

    if last_error:
        if base_url:
            return base_url, timeout, None
        return None, timeout, last_error
    if base_url:
        return base_url, timeout, None
    return None, timeout, "Audit service endpoint is not registered"


def _filter_headers(headers: Mapping[str, str]) -> dict[str, str]:
    allowed = {"content-type", "accept", "x-request-id", "authorization", "cookie"}
    filtered: dict[str, str] = {}
    for key, value in headers.items():
        lowered = key.lower()
        if lowered in allowed:
            filtered[key] = value
    return filtered


async def _proxy_request(request: Request, path: str) -> Response:
    base_url, timeout, warning = await _resolve_audit_service_url(request)
    if not base_url:
        detail = warning or "Audit service is unavailable"
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)

    normalized_path = path.strip("/")
    upstream_path = f"/audit/{normalized_path}" if normalized_path else "/audit"
    params = request.query_params
    payload = await request.body()
    headers = _filter_headers(request.headers)

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            response = await client.request(
                request.method,
                upstream_path,
                params=params,
                content=payload,
                headers=headers or None,
            )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Audit service request failed",
        ) from exc

    content_type = response.headers.get("content-type")
    response_headers = {"content-type": content_type} if content_type else None
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers=response_headers,
    )


@router.api_route(
    "/audit",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy audit service root requests",
)
async def proxy_audit_root(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "")


@router.api_route(
    "/audit/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy audit service requests",
)
async def proxy_audit(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, path)


@compat_router.api_route(
    "/audit",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy audit service root requests",
)
async def proxy_audit_root_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "")


@compat_router.api_route(
    "/audit/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy audit service requests",
)
async def proxy_audit_compat(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, path)
