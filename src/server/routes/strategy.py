"""Proxy routes aggregating operations from the Strategy microservice."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from ..security import AuthenticatedUser, get_current_user
from ..strategy import (
    StrategyDetailResponse,
    StrategyFileList,
    StrategyListResponse,
    StrategyMetricsPayload,
    StrategyParametersResponse,
    StrategyPerformancePayload,
    StrategyScheduleConfig,
    StrategyScheduleWindow,
    StrategyServiceClient,
    StrategyServiceResponseError,
    StrategyServiceUnavailable,
    StrategyTemplateList,
)
from ..strategy_files import discover_strategy_files

__all__ = ["router", "compat_router"]


router = APIRouter(prefix="/strategy", tags=["strategy"])
compat_router = APIRouter(prefix="/api", tags=["strategy"], include_in_schema=False)


class StrategyCreateRequest(BaseModel):
    """Payload accepted when creating a new strategy instance."""

    strategy_id: str = Field(..., description="Unique identifier for the strategy instance")
    strategy_type: str = Field(..., description="Registered strategy template identifier")
    title: str = Field(..., description="Human readable strategy name")
    description: str | None = Field(None, description="Optional description for the strategy")
    symbol: str | None = Field(
        None, description="Primary trading contract or symbol associated with the strategy"
    )
    instrument: str | None = Field(
        None,
        description="Optional instrument identifier forwarded to downstream services",
    )
    enabled: bool = Field(True, description="Whether the strategy should start enabled")
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Initial parameter overrides to apply",
    )
    schedule: StrategyScheduleConfig | None = Field(
        None,
        description="Optional trading schedule configuration",
    )
    auto_start: bool = Field(False, description="Whether the strategy should start automatically")
    ignore_schedule: bool = Field(
        False,
        description="Start immediately even if outside the configured schedule",
    )

    def to_payload(self) -> dict[str, Any]:
        payload = {
            "strategy_id": self.strategy_id,
            "strategy_type": self.strategy_type,
            "title": self.title,
            "description": self.description,
            "symbol": self.symbol,
            "instrument": self.instrument,
            "enabled": self.enabled,
            "parameters": self.parameters,
            "auto_start": self.auto_start,
            "ignore_schedule": self.ignore_schedule,
        }
        if self.schedule is not None:
            payload["schedule"] = self.schedule.to_payload()
        return payload


class StrategyDeleteResponse(BaseModel):
    """Payload returned when a strategy is deleted."""

    model_config = ConfigDict(extra="ignore")

    status: str = Field(..., description="Deletion status returned by the service")


class StrategyParameterUpdateRequest(BaseModel):
    """Payload accepted when updating strategy parameters."""

    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Parameter overrides to apply",
    )


class StrategyScheduleUpdateRequest(BaseModel):
    """Payload accepted when updating strategy schedules."""

    skip_weekends: bool | None = Field(
        None, description="Optional flag to enable or disable weekend trading"
    )
    windows: list[StrategyScheduleWindow] | None = Field(
        None,
        description="Optional list of windows replacing the existing schedule",
    )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.skip_weekends is not None:
            payload["skip_weekends"] = self.skip_weekends
        if self.windows is not None:
            payload["windows"] = [window.to_payload() for window in self.windows]
        return payload


def _get_strategy_client(request: Request) -> StrategyServiceClient:
    client = getattr(request.app.state, "strategy_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy service client is not configured",
        )
    return client


def _handle_response_error(exc: StrategyServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _merge_strategy_files(
    primary: StrategyFileList, secondary: StrategyFileList
) -> StrategyFileList:
    seen = {entry.path for entry in primary.files}
    combined = list(primary.files)
    for entry in secondary.files:
        if entry.path in seen:
            continue
        combined.append(entry)
        seen.add(entry.path)
    combined.sort(key=lambda entry: entry.path)
    return StrategyFileList(files=combined)


@router.get(
    "/templates",
    response_model=StrategyTemplateList,
    summary="List available strategy templates",
)
async def list_strategy_templates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyTemplateList:
    client = _get_strategy_client(request)
    try:
        return await client.list_templates()
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/files",
    response_model=StrategyFileList,
    summary="List available strategy files",
)
async def list_strategy_files(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyFileList:
    local_listing = discover_strategy_files()
    client = getattr(request.app.state, "strategy_client", None)
    if not isinstance(client, StrategyServiceClient):
        return local_listing
    try:
        remote_listing = await client.list_strategy_files()
    except StrategyServiceUnavailable:
        return local_listing
    except StrategyServiceResponseError as exc:
        if exc.status_code >= 500:
            return local_listing
        raise _handle_response_error(exc) from exc
    if not remote_listing.files:
        return local_listing
    return _merge_strategy_files(remote_listing, local_listing)


@router.get(
    "",
    response_model=StrategyListResponse,
    summary="List registered strategies",
)
async def list_strategies(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyListResponse:
    client = _get_strategy_client(request)
    try:
        return await client.list_strategies()
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=StrategyDetailResponse,
    summary="Create a new strategy",
)
async def create_strategy(
    request: Request,
    payload: StrategyCreateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    try:
        record = await client.create_strategy(payload.to_payload())
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return StrategyDetailResponse(strategy=record)


@router.put(
    "/{strategy_id}",
    response_model=StrategyDetailResponse,
    summary="Update an existing strategy",
)
async def update_strategy(
    strategy_id: str,
    request: Request,
    payload: StrategyCreateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    try:
        record = await client.update_strategy(strategy_id, payload.to_payload())
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return StrategyDetailResponse(strategy=record)


@router.post(
    "/{strategy_id}/start",
    response_model=StrategyDetailResponse,
    summary="Start a registered strategy",
)
async def start_strategy(
    strategy_id: str,
    request: Request,
    ignore_schedule: bool = Query(
        False,
        description="Ignore the configured schedule when starting",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    try:
        record = await client.start_strategy(
            strategy_id, ignore_schedule=ignore_schedule
        )
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return StrategyDetailResponse(strategy=record)


@router.post(
    "/{strategy_id}/stop",
    response_model=StrategyDetailResponse,
    summary="Stop a running strategy",
)
async def stop_strategy(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    try:
        record = await client.stop_strategy(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return StrategyDetailResponse(strategy=record)


@router.delete(
    "/{strategy_id}",
    response_model=StrategyDeleteResponse,
    summary="Delete a strategy",
)
async def delete_strategy(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDeleteResponse:
    client = _get_strategy_client(request)
    try:
        payload = await client.delete_strategy(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    status_value = str(payload.get("status", "deleted"))
    return StrategyDeleteResponse(status=status_value)


@router.post(
    "/{strategy_id}/parameters",
    response_model=StrategyParametersResponse,
    summary="Update strategy parameters",
)
async def update_strategy_parameters(
    strategy_id: str,
    request: Request,
    payload: StrategyParameterUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyParametersResponse:
    client = _get_strategy_client(request)
    try:
        return await client.update_parameters(strategy_id, payload.model_dump())
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/{strategy_id}/schedule",
    response_model=StrategyDetailResponse,
    summary="Update strategy schedule",
)
async def update_strategy_schedule(
    strategy_id: str,
    request: Request,
    payload: StrategyScheduleUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    body = payload.to_payload()
    try:
        record = await client.update_schedule(strategy_id, body)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return StrategyDetailResponse(strategy=record)


@router.get(
    "/{strategy_id}/performance",
    response_model=StrategyPerformancePayload,
    summary="Retrieve strategy performance summary",
)
async def get_strategy_performance(
    strategy_id: str,
    request: Request,
    period: str = Query("day", description="Performance period to summarise"),
    page: int = Query(1, ge=1, description="Page number for order history"),
    page_size: int = Query(50, ge=1, le=500, description="Page size for order history"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyPerformancePayload:
    client = _get_strategy_client(request)
    try:
        return await client.get_performance(
            strategy_id,
            period=period,
            page=page,
            page_size=page_size,
        )
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/{strategy_id}/metrics",
    response_model=StrategyMetricsPayload,
    summary="Fetch latest realtime metrics",
)
async def get_strategy_metrics(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyMetricsPayload:
    client = _get_strategy_client(request)
    try:
        return await client.get_realtime_metrics(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


compat_router.include_router(router)
