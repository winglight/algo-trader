"""Account and position API routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status

from ..service import AccountDataUnavailable, AccountDataService

router = APIRouter(tags=["account"])


def _get_service(request: Request) -> AccountDataService:
    service = getattr(request.app.state, "account_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Account service unavailable",
        )
    return service


async def _fetch_account_summary(
    service: AccountDataService, *, refresh: bool
) -> dict[str, object]:
    try:
        snapshot = await service.get_account_snapshot(refresh=refresh)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return snapshot.to_dict()


@router.get("/account", summary="Retrieve the latest account snapshot")
async def get_account(
    request: Request,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_account_summary(service, refresh=refresh)


@router.get("/account/summary", summary="Retrieve the latest account snapshot")
async def get_account_summary(
    request: Request,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_account_summary(service, refresh=refresh)


async def _fetch_positions(
    service: AccountDataService, *, refresh: bool
) -> dict[str, object]:
    try:
        account, positions = await service.get_positions_snapshot(refresh=refresh)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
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
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_positions(service, refresh=refresh)


@router.get("/account/positions", summary="Return the latest positions snapshot")
async def get_account_positions(
    request: Request,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_positions(service, refresh=refresh)


@router.post("/account/subscribe", summary="Start account update publishing")
async def subscribe(request: Request) -> dict[str, object]:
    service = _get_service(request)
    try:
        return await service.subscribe()
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post("/account/unsubscribe", summary="Stop account update publishing")
async def unsubscribe(request: Request) -> dict[str, object]:
    service = _get_service(request)
    return await service.unsubscribe()

