from __future__ import annotations

import json
import logging
import re
import time as time_module
from types import SimpleNamespace
from typing import Mapping
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from src.server.spec_views import runtime_event_workspace_view

from src.server.discovery import ServiceDiscoveryError
from src.server.license import require_runtime_entitlement, require_service_license
from src.server.routes.cloud_gateway import cloud_context_headers_from_request
from ati_shared_sdk.common.http_security import AuthenticatedUser, create_access_token, get_current_user

router = APIRouter(tags=["strategy-spec"])
compat_router = APIRouter(prefix="/api", tags=["strategy-spec"], include_in_schema=False)

LOGGER = logging.getLogger(__name__)
_GET_CACHE_TTL_SECONDS = 30.0
_GET_CACHE: dict[tuple[str, str], tuple[float, int, bytes, str | None]] = {}
_LONG_REQUEST_PATHS = frozenset({"/spec/cloud/workflows/import"})


def _transport_failure_path(upstream_path: str) -> str:
    """Only log known route shapes, never arbitrary path or query data."""
    if upstream_path in {"/spec/deployments", "/spec/packages"}:
        return upstream_path
    if re.fullmatch(r"/spec/deployments/[0-9]+(?:/risk-ee/summary|/detail|/runtime-log-groups)?", upstream_path):
        return re.sub(r"/[0-9]+", "/{deployment_id}", upstream_path, count=1)
    return "other"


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
        path = path[: -len("/healthz")]
    return f"{parsed.scheme}://{parsed.netloc}{path}"


async def _resolve_service_url(request: Request) -> tuple[str | None, float, str | None]:
    settings = getattr(request.app.state, "settings", None)
    timeout = getattr(settings, "strategy_spec_request_timeout", 10.0)
    base_url = _normalize_base_url(getattr(settings, "strategy_spec_service_url", None))
    if base_url and not _is_localhost_url(base_url):
        return base_url, timeout, None

    registry = getattr(request.app.state, "service_registry", None)
    if registry is not None:
        try:
            service = registry.get("strategy-spec")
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
        return None, timeout, "Strategy Spec service discovery is not configured"

    last_error: str | None = None
    for name in ("strategy-spec", "strategy_spec"):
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
    return None, timeout, "Strategy Spec service endpoint is not registered"


def _filter_headers(headers: Mapping[str, str]) -> dict[str, str]:
    allowed = {"authorization", "content-type", "accept", "x-request-id", "idempotency-key", "if-match",
               "x-ati-studio-authorization", "mcp-protocol-version"}
    return {key: value for key, value in headers.items() if key.lower() in allowed}


def _strategy_spec_upstream_path(path: str) -> str:
    normalized = path.strip("/")
    if normalized == "specs":
        return "/spec/packages"
    if normalized.startswith("specs/"):
        return f"/spec/{normalized[len('specs/'):]}"
    if normalized == "spec":
        return "/spec/packages"
    if normalized.startswith("spec/"):
        return f"/{normalized}"
    return f"/spec/{normalized}" if normalized else "/spec/packages"


def _request_timeout(
    request: Request,
    upstream_path: str,
    default_timeout: float,
    payload: bytes = b"",
) -> float:
    if request.method.upper() not in {"POST", "PUT", "PATCH"}:
        return default_timeout
    settings = getattr(request.app.state, "settings", None)
    long_timeout = getattr(settings, "strategy_spec_long_request_timeout", 60.0)
    if upstream_path == "/spec/llm/provider/test":
        requested_timeout = 120
        if payload:
            try:
                parsed = json.loads(payload)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, Mapping):
                try:
                    requested_timeout = max(
                        1, min(int(parsed.get("timeoutSeconds") or 120), 300)
                    )
                except (TypeError, ValueError):
                    requested_timeout = 120
        return max(default_timeout, float(long_timeout), float(requested_timeout + 5))
    if re.fullmatch(r"/spec/reports/v2/combinations/[^/]+/(calculate|backfill)", upstream_path) or upstream_path == "/spec/reports/v2/combinations/compare":
        # Calculation prepares frozen historical evidence before committing the
        # idempotent receipt. It is not an ordinary small mutation.
        return max(default_timeout, float(long_timeout), 65.0)
    if upstream_path.startswith("/spec/reports/v2/optimization") or upstream_path == "/spec/reports/v2/mcp":
        return max(default_timeout, float(long_timeout), 65.0)
    if upstream_path not in _LONG_REQUEST_PATHS:
        return default_timeout
    return max(default_timeout, float(long_timeout))


def _requires_local_admin(method: str, normalized_path: str) -> bool:
    path = normalized_path.removeprefix("spec/")
    if path.startswith("llm/provider"):
        return True
    if method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    return (
        path.startswith("reports/v2/combinations")
        or path.startswith("copilot/plans")
        or path.startswith("reports/v2/optimization")
        or path == "reports/v2/mcp"
        or path.startswith("screener-bindings")
        or path.startswith("deployments")
        or path == "cloud/workflows/import"
        or (path.startswith("packages/") and path.endswith("/install-update"))
    )


async def _proxy_request(
    request: Request,
    path: str,
    user: AuthenticatedUser,
) -> Response:
    normalized_path = path.strip("/")
    normalized_provider_path = normalized_path.removeprefix("spec/")
    if normalized_provider_path == "llm/provider/run":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if normalized_provider_path in {"llm/provider", "llm/provider/test"}:
        from .ai import provider_request
        return await provider_request(request, user, "test" if normalized_provider_path.endswith("/test") else "")
    require_service_license(request, "strategy_spec", label="strategy spec")
    if _requires_local_admin(request.method, normalized_path) and "admin" not in user.roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="admin role required",
        )
    if (
        normalized_provider_path.startswith("reports/v2")
        or normalized_provider_path.startswith("runtime/report-catalog")
        or normalized_path.startswith("runtime/reports")
        or normalized_path.startswith("runtime/evaluation/reports")
        or normalized_path.startswith("spec/runtime/reports")
        or normalized_path.startswith("spec/runtime/evaluation/reports")
    ):
        require_runtime_entitlement(request, "local_trading.reports.enabled", label="Strategy reports")
    base_url, timeout, warning = await _resolve_service_url(request)
    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=warning or "Strategy Spec service is unavailable",
        )

    upstream_path = _strategy_spec_upstream_path(path)
    payload = await request.body()
    timeout = _request_timeout(request, upstream_path, timeout, payload)
    headers = _filter_headers(request.headers)
    browser_claims = getattr(request.state, "browser_access_claims", None)
    if browser_claims:
        # Browser credentials are audience-separated. Exchange only after gateway
        # family validation, on the existing trusted service route, for 60s maximum.
        headers = {key: value for key, value in headers.items() if key.lower() != "authorization"}
        remaining = min(60, int(browser_claims["exp"]) - int(time_module.time()))
        if remaining <= 0:
            raise HTTPException(status_code=401, detail="Token expired")
        headers["Authorization"] = "Bearer " + create_access_token(
            browser_claims["sub"], secret=request.app.state.settings.jwt_secret,
            expire_minutes=remaining / 60, roles=browser_claims["roles"],
        )
    headers.update(cloud_context_headers_from_request(request))
    cache_key = (upstream_path, str(request.query_params))
    if request.method.upper() == "GET" and upstream_path == "/spec/packages":
        cached = _GET_CACHE.get(cache_key)
        now = time_module.monotonic()
        if cached is not None and cached[0] > now:
            _, status_code, content, content_type = cached
            response_headers = {"content-type": content_type} if content_type else None
            return Response(content=content, status_code=status_code, headers=response_headers)
    elif request.method.upper() != "GET":
        _GET_CACHE.clear()

    started_at = time_module.monotonic()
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
        # Exception messages can be empty (e.g. ReadTimeout) or contain secrets
        # from a URL. Record bounded classifications, not exception text/headers.
        request_id = getattr(request.state, "request_id", None)
        safe_request_id = (
            request_id if isinstance(request_id, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id) else None
        )
        LOGGER.warning(
            "Strategy Spec upstream transport failure",
            extra={
                "event": "strategy_spec.proxy.transport_failure",
                "upstream_route": _transport_failure_path(upstream_path),
                "method": request.method.upper() if request.method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"} else "other",
                "exception_type": type(exc).__name__,
                "timeout_seconds": timeout,
                "elapsed_ms": round((time_module.monotonic() - started_at) * 1000.0, 3),
                "upstream_request_id": safe_request_id,
            },
        )
        timeout_failure = isinstance(exc, httpx.TimeoutException)
        detail = {
            "code": "STRATEGY_SPEC_UPSTREAM_TIMEOUT" if timeout_failure else "STRATEGY_SPEC_UPSTREAM_UNAVAILABLE",
            "message": "等待策略服务响应超时；请求结果尚不确定，请使用原请求编号恢复。" if timeout_failure else "暂时无法连接策略服务；请保留原请求编号后重试。",
            "outcome": "UNKNOWN", "requestId": safe_request_id,
        }
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc

    content_type = response.headers.get("content-type")
    if (request.method.upper() == "GET" and upstream_path == "/spec/runtime/events"
            and request.query_params.get("view") == "workspace" and response.status_code == 200):
        return JSONResponse(content=runtime_event_workspace_view(response.json()))
    if request.method.upper() == "GET" and upstream_path == "/spec/packages" and response.status_code == 200:
        _GET_CACHE[cache_key] = (
            time_module.monotonic() + _GET_CACHE_TTL_SECONDS,
            response.status_code,
            response.content,
            content_type,
        )
    response_headers = {"content-type": content_type} if content_type else {}
    if request.method == "GET" and upstream_path == "/spec/screener-bindings":
        if timing := response.headers.get("server-timing"):
            response_headers["server-timing"] = timing
    return Response(content=response.content, status_code=response.status_code, headers=response_headers)


async def warm_strategy_spec_package_proxy_cache(app: object) -> None:
    request = SimpleNamespace(app=app)
    base_url, timeout, warning = await _resolve_service_url(request)  # type: ignore[arg-type]
    if not base_url:
        LOGGER.debug("Skipping Strategy Spec package proxy cache warm: %s", warning)
        return
    upstream_path = "/spec/packages"
    cache_key = (upstream_path, "")
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            response = await client.get(upstream_path)
    except httpx.RequestError:
        LOGGER.debug("Failed to warm Strategy Spec package proxy cache", exc_info=True)
        return
    if response.status_code != 200:
        return
    _GET_CACHE[cache_key] = (
        time_module.monotonic() + _GET_CACHE_TTL_SECONDS,
        response.status_code,
        response.content,
        response.headers.get("content-type"),
    )


@router.api_route(
    "/spec/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service requests",
)
async def proxy_strategy_spec_singular(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, f"spec/{path}", user)


@router.api_route(
    "/spec",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service root requests",
)
async def proxy_strategy_spec_root_singular(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "spec/packages", user)


@router.api_route(
    "/specs/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service requests",
)
async def proxy_strategy_spec(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, path, user)


@router.api_route(
    "/specs",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service root requests",
)
async def proxy_strategy_spec_root(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "spec/packages", user)


@compat_router.api_route(
    "/spec/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service requests",
)
async def proxy_strategy_spec_singular_compat(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, f"spec/{path}", user)


@compat_router.api_route(
    "/spec",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service root requests",
)
async def proxy_strategy_spec_root_singular_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "spec/packages", user)


@compat_router.api_route(
    "/specs/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service requests",
)
async def proxy_strategy_spec_compat(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, path, user)


@compat_router.api_route(
    "/specs",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Proxy Strategy Spec service root requests",
)
async def proxy_strategy_spec_root_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy_request(request, "spec/packages", user)
