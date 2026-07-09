from __future__ import annotations

import logging
import time as time_module
from typing import Mapping
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from src.server.discovery import ServiceDiscoveryError
from src.server.license import require_service_license
from src.server.security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["strategy-studio"])
compat_router = APIRouter(prefix="/api", tags=["strategy-studio"], include_in_schema=False)

LOGGER = logging.getLogger(__name__)
_GET_CACHE_TTL_SECONDS = 30.0
_GET_CACHE: dict[tuple[str, str], tuple[float, int, bytes, str | None]] = {}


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


async def _resolve_service_url(request: Request) -> tuple[str | None, float, str | None]:
    settings = getattr(request.app.state, "settings", None)
    timeout = getattr(settings, "strategy_studio_request_timeout", 10.0)
    base_url = _normalize_base_url(getattr(settings, "strategy_studio_service_url", None))
    if base_url and not _is_localhost_url(base_url):
        return base_url, timeout, None

    registry = getattr(request.app.state, "service_registry", None)
    if registry is not None:
        try:
            service = registry.get("strategy-studio")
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
        return None, timeout, "Strategy Studio service discovery is not configured"

    last_error: str | None = None
    for name in ("strategy-studio", "strategy_studio"):
        try:
            instance = await discovery.get_service(name)
        except ServiceDiscoveryError as exc:
            last_error = str(exc)
            continue
        if instance is not None and instance.url:
            resolved = _normalize_base_url(instance.url)
            if resolved:
                return resolved, timeout, None

    if last_error:
        if base_url:
            return base_url, timeout, None
        return None, timeout, last_error
    if base_url:
        return base_url, timeout, None
    return None, timeout, "Strategy Studio service endpoint is not registered"


def _filter_headers(headers: Mapping[str, str]) -> dict[str, str]:
    allowed = {"content-type", "accept", "x-request-id"}
    filtered: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in allowed:
            filtered[key] = value
    return filtered


async def _proxy_request(request: Request, path: str) -> Response:
    require_service_license(request, "strategy_studio", label="studio")
    base_url, timeout, warning = await _resolve_service_url(request)
    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=warning or "Strategy Studio service is unavailable",
        )

    normalized = path.strip("/")
    if normalized.startswith("strategy-studio"):
        upstream_path = f"/{normalized}"
    elif normalized:
        upstream_path = f"/strategy-studio/{normalized}"
    else:
        upstream_path = "/strategy-studio/workflows"
    payload = await request.body()
    headers = _filter_headers(request.headers)
    cache_key = (upstream_path, str(request.query_params))
    cacheable_get = request.method.upper() == "GET" and upstream_path == "/strategy-studio/spec/summary"
    if cacheable_get:
        cached = _GET_CACHE.get(cache_key)
        now = time_module.monotonic()
        if cached is not None and cached[0] > now:
            _, status_code, content, content_type = cached
            response_headers = {"content-type": content_type} if content_type else None
            return Response(content=content, status_code=status_code, headers=response_headers)
    elif request.method.upper() != "GET":
        _GET_CACHE.clear()

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            response = await client.request(
                request.method,
                upstream_path,
                params=request.query_params,
                content=payload,
                headers=headers or None,
            )
    except httpx.RequestError as exc:
        detail = str(exc).strip()
        if not detail:
            detail = f"Strategy Studio service request failed via {base_url}{upstream_path}"
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        ) from exc

    content_type = response.headers.get("content-type")
    if cacheable_get and response.status_code == 200:
        _GET_CACHE[cache_key] = (
            time_module.monotonic() + _GET_CACHE_TTL_SECONDS,
            response.status_code,
            response.content,
            content_type,
        )
    response_headers = {"content-type": content_type} if content_type else None
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers=response_headers,
    )


@router.api_route(
    "/strategy-studio/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Studio service requests",
)
async def proxy_strategy_studio(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, path)


@router.api_route(
    "/strategy-studio",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Studio service root requests",
)
async def proxy_strategy_studio_root(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "strategy-studio/workflows")


@compat_router.api_route(
    "/strategy-studio/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Studio service requests",
)
async def proxy_strategy_studio_compat(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, path)


@compat_router.api_route(
    "/strategy-studio",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Studio service root requests",
)
async def proxy_strategy_studio_root_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "strategy-studio/workflows")
