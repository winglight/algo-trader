"""Local compatibility routes for business LLM operations.

Provider configuration lives in Strategy Spec Service. Business templates stay
in Strategy Service, whose inference adapter calls the single local provider.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from src.server.license import require_service_license
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from src.server.strategy import StrategyServiceClient, StrategyServiceResponseError

router = APIRouter(prefix="/llm", tags=["llm"])


async def _proxy_request(request: Request, path: str, user: AuthenticatedUser) -> Response:
    del user
    require_service_license(request, "agents", label="agents")
    client = _strategy_client(request)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy service is unavailable",
        )

    normalized = path.strip("/")
    if normalized in {"config", "healthz", "providers"} or normalized.startswith("providers/"):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Configure the single AI Provider from Dashboard > SPEC Strategies",
        )
    try:
        if normalized == "templates" and request.method.upper() == "GET":
            return _json_response(await client.list_llm_templates())
        if normalized == "templates" and request.method.upper() == "PUT":
            return _json_response(await client.update_llm_templates(await request.json()))
        if normalized == "run" and request.method.upper() == "POST":
            return _json_response(await client.run_llm(await request.json()))
        if normalized.startswith("logs") and request.method.upper() == "GET":
            fallback = await _strategy_llm_logs_fallback(request, normalized)
            if fallback is not None:
                return fallback
    except StrategyServiceResponseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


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
