"""Proxy routes aggregating unified LLM operations through Agents Service."""

from __future__ import annotations

import json
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from src.server.discovery import ServiceDiscoveryError
from src.server.license import require_service_license
from src.server.routes.cloud_gateway import (
    cloud_gateway_url_from_request,
    cloud_session_headers_from_request,
)
from src.server.security import AuthenticatedUser, get_current_user
from src.server.strategy import StrategyServiceClient, StrategyServiceResponseError
from ati_shared_sdk.common.user_preferences import get_user_preferences_repository

router = APIRouter(prefix="/llm", tags=["llm"])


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
    path = (parsed.path or "").rstrip("/")
    if path.endswith("/healthz"):
        path = path[:-len("/healthz")]
    return f"{parsed.scheme}://{parsed.netloc}{path}"


async def _resolve_service_url(request: Request) -> tuple[str | None, float, str | None, bool]:
    settings = getattr(request.app.state, "settings", None)
    timeout = getattr(settings, "agents_request_timeout", 10.0)
    base_url = _normalize_base_url(getattr(settings, "agents_service_url", None))
    if base_url and not _is_localhost_url(base_url):
        return base_url, timeout, None, False

    registry = getattr(request.app.state, "service_registry", None)
    if registry is not None:
        try:
            service = registry.get("agents")
        except Exception:
            service = None
        if service is not None:
            registry_url = _base_url_from_health(getattr(service, "health_url", None))
            if registry_url and (not base_url or _is_localhost_url(base_url)):
                return registry_url, timeout, None, False

    discovery = getattr(request.app.state, "service_discovery", None)
    if discovery is None:
        if base_url:
            return base_url, timeout, None, False
        cloud_url = _normalize_base_url(cloud_gateway_url_from_request(request))
        return cloud_url, timeout, None, True

    last_error: str | None = None
    for name in ("agents", "agents-service"):
        try:
            instance = await discovery.get_service(name)
        except ServiceDiscoveryError as exc:
            last_error = str(exc)
            continue
        if instance is not None and instance.url:
            resolved = _normalize_base_url(instance.url)
            if resolved:
                return resolved, timeout, None, False

    if last_error:
        if base_url:
            return base_url, timeout, None, False
        cloud_url = _normalize_base_url(cloud_gateway_url_from_request(request))
        return cloud_url, timeout, None, True
    if base_url:
        return base_url, timeout, None, False
    cloud_url = _normalize_base_url(cloud_gateway_url_from_request(request))
    return cloud_url, timeout, None, True


def _filter_headers(headers: Mapping[str, str]) -> dict[str, str]:
    allowed = {"content-type", "accept", "x-request-id"}
    return {key: value for key, value in headers.items() if key.lower() in allowed}


def _language_for_user(user: AuthenticatedUser) -> str:
    return get_user_preferences_repository().get(user.username).language or "en"


async def _proxy_request(request: Request, path: str, user: AuthenticatedUser) -> Response:
    require_service_license(request, "agents", label="agents")
    base_url, timeout, warning, via_cloud_gateway = await _resolve_service_url(request)
    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=warning or "Agents service is unavailable",
        )

    normalized = path.strip("/")
    upstream_path = f"/agents/llm/{normalized}" if normalized else "/agents/llm"
    payload = await request.body()
    headers = _filter_headers(request.headers)
    headers["X-Cloud-User-Language"] = _language_for_user(user)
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
        detail = str(exc).strip() or f"Agents LLM request failed via {base_url}{upstream_path}"
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc

    content_type = response.headers.get("content-type")
    if (
        request.method.upper() == "GET"
        and normalized.startswith("logs")
        and response.status_code == status.HTTP_404_NOT_FOUND
    ):
        fallback = await _strategy_llm_logs_fallback(request, normalized)
        if fallback is not None:
            return fallback
    response_headers = {"content-type": content_type} if content_type else None
    return Response(content=response.content, status_code=response.status_code, headers=response_headers)


def _strategy_client(request: Request) -> StrategyServiceClient | None:
    client = getattr(request.app.state, "strategy_client", None)
    return client if isinstance(client, StrategyServiceClient) else None


def _json_response(payload: Mapping[str, Any]) -> Response:
    return Response(
        content=json.dumps(dict(payload), ensure_ascii=False).encode("utf-8"),
        status_code=status.HTTP_200_OK,
        headers={"content-type": "application/json"},
    )


async def _strategy_llm_logs_fallback(request: Request, normalized_path: str) -> Response | None:
    client = _strategy_client(request)
    if client is None:
        return None
    parts = [item for item in normalized_path.split("/") if item]
    try:
        if len(parts) == 1 and parts[0] == "logs":
            payload = await client.list_llm_logs(
                limit=int(request.query_params.get("limit") or 20),
                day=request.query_params.get("day"),
                module=request.query_params.get("module"),
                group=request.query_params.get("group"),
                template_id=request.query_params.get("template_id"),
            )
            return _json_response(payload)
        if len(parts) == 2 and parts[0] == "logs":
            payload = await client.get_llm_log(parts[1])
            return _json_response(payload)
    except StrategyServiceResponseError as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            return None
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc) or "Strategy LLM logs are unavailable",
        ) from exc
    return None


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_llm(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, path, user)


@router.api_route("", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_llm_root(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "", user)
