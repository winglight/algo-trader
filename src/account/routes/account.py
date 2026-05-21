"""Account and position API routes."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from src.account.service import AccountDataUnavailable, AccountDataService

router = APIRouter(tags=["account"])


class AccountSubscriptionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    client_id: str = Field(..., min_length=1)


def _get_service(request: Request) -> AccountDataService:
    service = getattr(request.app.state, "account_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Account service unavailable",
        )
    return service


async def _fetch_account_summary(
    service: AccountDataService,
    response: Response,
    *,
    refresh: bool,
) -> dict[str, object]:
    try:
        snapshot = await service.get_account_snapshot(refresh=refresh)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    warning = service.pop_refresh_warning()
    if warning:
        response.headers["X-Account-Refresh-Warning"] = warning
    return snapshot.to_dict()


@router.get("/account", summary="Retrieve the latest account snapshot")
async def get_account(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_account_summary(service, response, refresh=refresh)


@router.get("/account/summary", summary="Retrieve the latest account snapshot")
async def get_account_summary(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_account_summary(service, response, refresh=refresh)


async def _fetch_positions(
    service: AccountDataService,
    response: Response,
    *,
    refresh: bool,
) -> dict[str, object]:
    try:
        account, positions = await service.get_positions_snapshot(refresh=refresh)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    warning = service.pop_refresh_warning()
    if warning:
        response.headers["X-Account-Refresh-Warning"] = warning
    return {
        "account": account.account,
        "currency": account.currency,
        "updated_at": account.updated_at.isoformat(),
        "positions": [position.to_dict() for position in positions],
        "count": len(positions),
    }


@router.get("/positions", summary="Return the latest positions snapshot")
async def get_positions(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_positions(service, response, refresh=refresh)


@router.get("/account/positions", summary="Return the latest positions snapshot")
async def get_account_positions(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_positions(service, response, refresh=refresh)


@router.post("/account/subscribe", summary="Start account update publishing")
async def subscribe(
    request: Request,
    response: Response,
    payload: AccountSubscriptionRequest,
) -> dict[str, object]:
    service = _get_service(request)
    try:
        result = await service.subscribe(client_id=payload.client_id)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    warning = service.pop_refresh_warning()
    if warning:
        response.headers["X-Account-Refresh-Warning"] = warning
    return result


@router.post("/account/unsubscribe", summary="Stop account update publishing")
async def unsubscribe(
    request: Request,
    payload: AccountSubscriptionRequest,
) -> dict[str, object]:
    service = _get_service(request)
    return await service.unsubscribe(client_id=payload.client_id)


@router.get(
    "/market/subscriptions",
    summary="List active market data subscriptions ensured by the account service",
)
async def list_market_data_subscriptions(request: Request) -> dict[str, object]:
    service = _get_service(request)
    return service.get_market_data_subscriptions()
