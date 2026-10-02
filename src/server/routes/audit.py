from __future__ import annotations

import asyncio
import logging
from typing import Mapping
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from src.server.discovery import ServiceDiscoveryError
from src.server.license import require_runtime_entitlement, require_service_license
from ati_shared_sdk.common.service_client_retry import request_with_retry
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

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
    allowed = {
        "content-type",
        "accept",
        "x-request-id",
        "x-correlation-id",
        "authorization",
        "cookie",
    }
    filtered: dict[str, str] = {}
    for key, value in headers.items():
        lowered = key.lower()
        if lowered in allowed:
            filtered[key] = value
    return filtered


def _effective_retry_attempts(method: str) -> int:
    normalized = method.upper().strip()
    if normalized in {"GET", "HEAD", "OPTIONS"}:
        return 2
    return 0


async def _get_proxy_client(request: Request, *, base_url: str, timeout: float) -> httpx.AsyncClient:
    state = request.app.state
    lock = getattr(state, "audit_proxy_client_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        state.audit_proxy_client_lock = lock
    async with lock:
        current_base_url = getattr(state, "audit_proxy_client_base_url", None)
        current_timeout = getattr(state, "audit_proxy_client_timeout", None)
        client = getattr(state, "audit_proxy_client", None)
        needs_rebuild = (
            client is None
            or current_base_url != base_url
            or current_timeout != timeout
        )
        if needs_rebuild:
            if client is not None:
                await client.aclose()
            client = httpx.AsyncClient(base_url=base_url, timeout=timeout)
            state.audit_proxy_client = client
            state.audit_proxy_client_base_url = base_url
            state.audit_proxy_client_timeout = timeout
        return client


async def _proxy_request(request: Request, path: str) -> Response:
    require_service_license(request, "audit", label="audit")
    require_runtime_entitlement(request, "local_trading.audit.enabled", label="Audit analysis")
    base_url, timeout, warning = await _resolve_audit_service_url(request)
    if not base_url:
        detail = warning or "Audit service is unavailable"
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)

    normalized_path = path.strip("/")
    upstream_path = f"/audit/{normalized_path}" if normalized_path else "/audit"
    params = request.query_params
    payload = await request.body()
    headers = _filter_headers(request.headers)
    request_id = getattr(request.state, "request_id", None)
    if request_id and "x-request-id" not in {key.lower() for key in headers}:
        headers["X-Request-ID"] = str(request_id)
    client = await _get_proxy_client(request, base_url=base_url, timeout=timeout)
    retry_attempts = _effective_retry_attempts(request.method)

    try:
        response = await request_with_retry(
            send_request=lambda: client.request(
                request.method,
                upstream_path,
                params=params,
                content=payload,
                headers=headers or None,
            ),
            refresh_base_url=lambda: _resolve_audit_service_url(request),
            retry_attempts=retry_attempts,
            retry_backoff=0.2,
            retry_max_backoff=1.0,
        )
    except httpx.TimeoutException as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Audit service request timed out",
        ) from exc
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


def _require_signal_monitor(request: Request):
    monitor = getattr(request.app.state, "audit_signal_monitor", None)
    if monitor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Audit signal monitor is unavailable",
        )
    return monitor


@router.post("/audit/signal-monitor/start", summary="Start audit signal monitor task")
async def start_audit_signal_monitor(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    require_service_license(request, "audit", label="audit")
    require_runtime_entitlement(request, "local_trading.audit.enabled", label="Audit analysis")
    payload = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    strategy_filter = "active"
    if isinstance(payload, Mapping):
        candidate = payload.get("strategy_filter")
        if isinstance(candidate, str) and candidate.strip():
            strategy_filter = candidate.strip()
    monitor = _require_signal_monitor(request)
    snapshot = await monitor.start(strategy_filter=strategy_filter)
    return {"ok": True, "data": snapshot}


@router.post("/audit/signal-monitor/stop", summary="Stop audit signal monitor task")
async def stop_audit_signal_monitor(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    require_service_license(request, "audit", label="audit")
    require_runtime_entitlement(request, "local_trading.audit.enabled", label="Audit analysis")
    monitor = _require_signal_monitor(request)
    snapshot = await monitor.stop()
    return {"ok": True, "data": snapshot}


@router.get("/audit/signal-monitor/status", summary="Get audit signal monitor status")
async def get_audit_signal_monitor_status(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    require_service_license(request, "audit", label="audit")
    require_runtime_entitlement(request, "local_trading.audit.enabled", label="Audit analysis")
    monitor = _require_signal_monitor(request)
    snapshot = await monitor.snapshot()
    return {"ok": True, "data": snapshot}


@compat_router.post("/audit/signal-monitor/start", summary="Start audit signal monitor task")
async def start_audit_signal_monitor_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return await start_audit_signal_monitor(request, user)


@compat_router.post("/audit/signal-monitor/stop", summary="Stop audit signal monitor task")
async def stop_audit_signal_monitor_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return await stop_audit_signal_monitor(request, user)


@compat_router.get("/audit/signal-monitor/status", summary="Get audit signal monitor status")
async def get_audit_signal_monitor_status_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return await get_audit_signal_monitor_status(request, user)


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
