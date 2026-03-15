"""Proxy routes aggregating unified LLM operations."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from src.server.security import AuthenticatedUser, get_current_user
from src.server.strategy import StrategyServiceResponseError, StrategyServiceUnavailable

from .strategy import _get_strategy_client, _handle_response_error, _watchlist_fallback_request

router = APIRouter(prefix="/llm", tags=["llm"])


class LlmProviderConfigRequest(BaseModel):
    url: str = Field(default="")
    token: str = Field(default="")
    model: str = Field(default="gpt-4o-mini")
    timeout_seconds: int = Field(default=90, ge=1, le=600)
    is_new_session: bool = Field(default=True)


class LlmProviderConfigUpdateRequest(BaseModel):
    config: LlmProviderConfigRequest


class LlmPromptTemplateRequest(BaseModel):
    id: str
    module: str
    group: str = Field(default="default")
    name: str
    template: str
    description: str | None = None
    output_schema_hint: str | None = None
    enabled: bool = True
    updated_at: str | None = None


class LlmPromptTemplateUpdateRequest(BaseModel):
    templates: list[LlmPromptTemplateRequest] = Field(default_factory=list)


class LlmRunRequest(BaseModel):
    module: str
    template_id: str | None = None
    variables: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


@router.get("/config", summary="Fetch unified LLM provider configuration")
async def get_llm_config(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        payload = await client.get_llm_config()
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError:
        payload = await _watchlist_fallback_request(
            client, method="GET", path="/strategies/llm/config"
        )
    if not isinstance(payload, Mapping):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Strategy service returned invalid LLM config payload",
        )
    return dict(payload)


@router.put("/config", summary="Update unified LLM provider configuration")
async def update_llm_config(
    payload: LlmProviderConfigUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    body = payload.model_dump()
    try:
        result = await client.update_llm_config(body)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError:
        result = await _watchlist_fallback_request(
            client,
            method="PUT",
            path="/strategies/llm/config",
            body=body,
        )
    return dict(result)


@router.get("/templates", summary="List unified LLM templates")
async def list_llm_templates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        payload = await client.list_llm_templates()
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError:
        payload = await _watchlist_fallback_request(
            client, method="GET", path="/strategies/llm/templates"
        )
    if not isinstance(payload, Mapping):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Strategy service returned invalid LLM templates payload",
        )
    return dict(payload)


@router.put("/templates", summary="Update unified LLM templates")
async def update_llm_templates(
    payload: LlmPromptTemplateUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    body = payload.model_dump()
    try:
        result = await client.update_llm_templates(body)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError:
        result = await _watchlist_fallback_request(
            client,
            method="PUT",
            path="/strategies/llm/templates",
            body=body,
        )
    return dict(result)


@router.get("/logs", summary="List unified LLM logs")
async def list_llm_logs(
    request: Request,
    limit: int = Query(20, ge=1, le=200),
    day: str | None = Query(default=None),
    module: str | None = Query(default=None),
    template_id: str | None = Query(default=None),
    group: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        payload = await client.list_llm_logs(
            limit=limit,
            day=day,
            module=module,
            group=group,
            template_id=template_id,
        )
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError:
        query = f"?limit={int(limit)}"
        if day:
            query += f"&day={day}"
        if module:
            query += f"&module={module}"
        if group:
            query += f"&group={group}"
        if template_id:
            query += f"&template_id={template_id}"
        payload = await _watchlist_fallback_request(
            client, method="GET", path=f"/strategies/llm/logs{query}"
        )
    if not isinstance(payload, Mapping):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Strategy service returned invalid LLM logs payload",
        )
    return dict(payload)


@router.post("/run", summary="Run unified LLM template")
async def run_llm_template(
    payload: LlmRunRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    body = payload.model_dump()
    try:
        result = await client.run_llm(body)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError:
        result = await _watchlist_fallback_request(
            client,
            method="POST",
            path="/strategies/llm/run",
            body=body,
        )
    return dict(result)
