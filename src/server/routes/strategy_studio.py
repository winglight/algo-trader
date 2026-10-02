from __future__ import annotations

import time as time_module
from typing import Mapping

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from src.server.license import require_service_license
from src.server.routes.cloud_gateway import (
    cloud_gateway_service_url_from_request,
    cloud_session_headers_from_request,
)
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["strategy-studio"])
compat_router = APIRouter(prefix="/api", tags=["strategy-studio"], include_in_schema=False)

_GET_CACHE_TTL_SECONDS = 30.0
_GET_CACHE: dict[tuple[str, str], tuple[float, int, bytes, str | None]] = {}


async def _resolve_service_url(request: Request) -> tuple[str | None, float, str | None]:
    settings = getattr(request.app.state, "settings", None)
    timeout = getattr(settings, "strategy_studio_request_timeout", 10.0)
    return cloud_gateway_service_url_from_request(request), timeout, None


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
    headers.update(cloud_session_headers_from_request(request))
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
