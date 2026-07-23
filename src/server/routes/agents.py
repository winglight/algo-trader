from __future__ import annotations

from typing import Mapping

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status

from src.server.license import require_service_license
from src.server.routes.cloud_gateway import (
    cloud_gateway_service_url_from_request,
    cloud_session_headers_from_request,
)

router = APIRouter(tags=["agents"])
compat_router = APIRouter(prefix="/api", tags=["agents"], include_in_schema=False)


async def _resolve_service_url(request: Request) -> tuple[str | None, float, str | None, bool]:
    settings = getattr(request.app.state, "settings", None)
    timeout = getattr(settings, "agents_request_timeout", 10.0)
    return cloud_gateway_service_url_from_request(request), timeout, None, True


def _filter_headers(headers: Mapping[str, str]) -> dict[str, str]:
    allowed = {"content-type", "accept", "x-request-id"}
    return {key: value for key, value in headers.items() if key.lower() in allowed}


async def _proxy_request(request: Request, path: str) -> Response:
    require_service_license(request, "agents", label="agents")
    base_url, timeout, warning, via_cloud_gateway = await _resolve_service_url(request)
    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=warning or "Agents service is unavailable",
        )

    normalized = path.strip("/")
    upstream_path = f"/{normalized}" if normalized else "/agents"
    payload = await request.body()
    headers = _filter_headers(request.headers)
    if via_cloud_gateway:
        headers.update(cloud_session_headers_from_request(request))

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
        detail = str(exc).strip() or f"Agents service request failed via {base_url}{upstream_path}"
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc

    content_type = response.headers.get("content-type")
    response_headers = {"content-type": content_type} if content_type else None
    return Response(content=response.content, status_code=response.status_code, headers=response_headers)


@router.api_route("/agents/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_agents(
    path: str,
    request: Request,
) -> Response:
    return await _proxy_request(request, f"agents/{path}")


@router.api_route("/agents", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_agents_root(
    request: Request,
) -> Response:
    return await _proxy_request(request, "agents")


@compat_router.api_route("/agents/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_agents_compat(
    path: str,
    request: Request,
) -> Response:
    return await _proxy_request(request, f"agents/{path}")


@compat_router.api_route("/agents", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_agents_root_compat(
    request: Request,
) -> Response:
    return await _proxy_request(request, "agents")
