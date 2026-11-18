"""Membership-authorized Gateway routes for the discovery-only Screeners service."""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

from ati_shared_sdk.shared.service_config import ServiceConfigResolver

from src.server.license import require_screeners_access
from src.server.screeners import (
    ScreenersServiceClient,
    ScreenersServiceResponseError,
    ScreenersServiceUnavailable,
)
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["screeners"])
compat_router = APIRouter(prefix="/api", tags=["screeners"], include_in_schema=False)


async def _resolve_discovered_url(app: object) -> str | None:
    discovery = getattr(app.state, "service_discovery", None)
    if discovery is None:
        return None
    resolver = getattr(app.state, "screeners_service_resolver", None)
    if not isinstance(resolver, ServiceConfigResolver):
        resolver = ServiceConfigResolver("screeners", discovery=discovery)
        app.state.screeners_service_resolver = resolver
    return (await resolver.resolve()).base_url


def screeners_client_for_app(app: object) -> ScreenersServiceClient:
    injected = getattr(app.state, "screeners_client", None)
    if isinstance(injected, ScreenersServiceClient) or callable(
        getattr(injected, "request", None)
    ):
        return injected
    settings = getattr(app.state, "settings", None)

    async def resolve() -> str | None:
        return await _resolve_discovered_url(app)

    client = ScreenersServiceClient(
        base_url_resolver=resolve,
        timeout=float(getattr(settings, "screeners_request_timeout", 10.0)),
        gateway_secret=getattr(settings, "screeners_gateway_shared_secret", None),
    )
    app.state.screeners_client = client
    return client


def _forward_headers(request: Request, user: AuthenticatedUser) -> dict[str, str]:
    allowed = {"accept", "content-type", "if-match", "x-request-id"}
    headers = {
        key: value for key, value in request.headers.items() if key.lower() in allowed
    }
    snapshot = getattr(request.app.state, "license_manager").snapshot()
    lease = snapshot.get("runtime_lease")
    actor = (
        str(lease.get("user_id") or "").strip()
        if isinstance(lease, Mapping)
        else ""
    ) or user.username
    headers["X-Actor-ID"] = actor
    headers["X-ATI-Actor"] = actor
    return headers


async def _proxy(
    path: str,
    request: Request,
    user: AuthenticatedUser,
) -> Response:
    require_screeners_access(request)
    upstream_path = "/screeners"
    normalized = path.strip("/")
    if normalized:
        upstream_path = f"{upstream_path}/{normalized}"
    try:
        upstream = await screeners_client_for_app(request.app).request(
            request.method,
            upstream_path,
            params=request.query_params,
            content=await request.body(),
            headers=_forward_headers(request, user),
        )
    except ScreenersServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "screeners_service_unavailable", "message": str(exc)},
        ) from exc
    response_headers = {}
    content_type = upstream.headers.get("content-type")
    if content_type:
        response_headers["content-type"] = content_type
    if request.method == "GET" and upstream_path.endswith("/runtime/dashboard"):
        if timing := upstream.headers.get("server-timing"):
            response_headers["server-timing"] = timing
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=response_headers,
    )


async def _dashboard_summary(request: Request) -> Response:
    """Return definitions and optional runtime state through one browser call."""

    require_screeners_access(request)
    try:
        items = await screeners_client_for_app(request.app).summary_items()
    except ScreenersServiceResponseError as exc:
        return Response(
            content=exc.content,
            status_code=exc.status_code,
            media_type=exc.content_type,
        )
    except ScreenersServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "screeners_service_unavailable", "message": str(exc)},
        ) from exc
    payload = [item.model_dump(mode="json") for item in items]
    if request.query_params.get("view") == "mobile":
        payload = [_mobile_summary_item(item) for item in payload]
    return JSONResponse({"items": payload})


def _mobile_summary_item(item: dict) -> dict:
    """Return selector/status fields, never full definitions or cycle trace bodies."""
    definition = item.get("definition") or {}
    result = {"definition": {key: value for key, value in definition.items()
                              if key in {"id", "name", "timezone", "enabled", "status"}},
              "runtime": None}
    binding = definition.get("adapterBinding")
    if isinstance(binding, Mapping):
        result["definition"]["adapterBinding"] = {
            key: value for key, value in binding.items() if key in {"provider", "environment"}
        }
    runtime = item.get("runtime")
    if isinstance(runtime, Mapping):
        result["runtime"] = {key: value for key, value in runtime.items()
                             if key in {"screener_id", "state", "enabled", "heartbeat_at", "updated_at"}}
        summary = runtime.get("summary") or {}
        result["runtime"]["summary"] = {key: value for key, value in summary.items() if key in {
            "candidateCount", "eventCount", "eventsToday", "qualifiedCount", "qualified", "watchingCount", "watching",
        }}
        cycle = summary.get("lastCycleResult")
        if isinstance(cycle, Mapping):
            result["runtime"]["summary"]["lastCycleResult"] = {
                key: value for key, value in cycle.items() if key in {"cycleId", "cycleAt"}
            }
    return result


@router.get(
    "/screeners/summary",
    summary="Load the licensed Screeners dashboard summary",
)
async def screeners_dashboard_summary(
    request: Request,
    _user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _dashboard_summary(request)


@router.api_route(
    "/screeners/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Access the licensed Screeners service",
)
async def proxy_screeners(
    path: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy(path, request, user)


@router.api_route(
    "/screeners",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Access the licensed Screeners service root",
)
async def proxy_screeners_root(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _proxy("", request, user)


compat_router.include_router(router)

__all__ = ["compat_router", "router", "screeners_client_for_app"]
