"""Routes aggregating Market Data service APIs for the main application."""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..market_data import (
    BackfillManager,
    MarketDataAvailability,
    MarketDataKlineResponse,
    MarketDataPriceResponse,
    MarketDataRangeResponse,
    MarketDataServiceClient,
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionStopResponse,
    MarketLatestBarResponse,
    MarketLatestDOMResponse,
    MarketLatestTickerResponse,
)
from ..market_subscriptions import MarketSubscriptionCoordinator
from ..security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/market", tags=["market-data"])
compat_router = APIRouter(prefix="/api", tags=["market-data"], include_in_schema=False)


def _get_market_client(request: Request) -> MarketDataServiceClient:
    client = getattr(request.app.state, "market_data_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service client is not configured",
        )
    return client


def _handle_response_error(exc: MarketDataServiceResponseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Market data service returned an error",
    )


def _get_backfill_manager(request: Request) -> BackfillManager | None:
    manager = getattr(request.app.state, "backfill_manager", None)
    if isinstance(manager, BackfillManager):
        return manager
    return None


@router.post(
    "/subscription/start",
    response_model=MarketDataSubscriptionResponse,
    summary="Start or update a streaming market data subscription",
)
async def start_market_subscription(
    request: Request,
    payload: MarketDataSubscriptionStartRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataSubscriptionResponse:
    client = _get_market_client(request)
    coordinator = getattr(request.app.state, "market_subscription_coordinator", None)
    if isinstance(coordinator, MarketSubscriptionCoordinator):
        try:
            await coordinator.ensure_symbol_supported(payload.symbol)
        except MarketDataServiceResponseError as exc:
            raise _handle_response_error(exc) from exc
    try:
        return await client.start_subscription(payload)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/subscription/stop",
    response_model=MarketDataSubscriptionStopResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Stop an existing streaming subscription",
)
async def stop_market_subscription(
    request: Request,
    payload: MarketDataSubscriptionStopRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataSubscriptionStopResponse:
    client = _get_market_client(request)
    try:
        return await client.stop_subscription(payload)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        LOGGER.warning(
            (
                "Downstream subscription stop failed "
                "(status=%s detail=%s subscription_id=%s owner_id=%s context=%s)"
            ),
            exc.status_code,
            exc.detail,
            payload.subscription_id,
            payload.owner_id,
            exc.context,
        )
        raise _handle_response_error(exc) from exc


@router.get(
    "/subscription",
    response_model=list[MarketDataSubscriptionConfig],
    summary="List active streaming subscriptions",
)
async def list_market_subscriptions(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[MarketDataSubscriptionConfig]:
    client = _get_market_client(request)
    try:
        return await client.list_subscriptions()
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/bar/latest",
    response_model=MarketLatestBarResponse,
    summary="Fetch the most recent bar for a subscription",
)
async def get_latest_bar(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketLatestBarResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_bar(subscription_id)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/ticker/latest",
    response_model=MarketLatestTickerResponse,
    summary="Fetch the most recent ticker snapshot for a subscription",
)
async def get_latest_ticker(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketLatestTickerResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_ticker(subscription_id)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/dom/latest",
    response_model=MarketLatestDOMResponse,
    summary="Fetch the most recent DOM snapshot for a subscription",
)
async def get_latest_dom(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketLatestDOMResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_dom(subscription_id)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/price",
    response_model=MarketDataPriceResponse,
    summary="Return a simplified price snapshot derived from the latest ticker",
)
async def get_latest_price(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataPriceResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_price(subscription_id)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/historical",
    response_model=MarketDataRangeResponse,
    summary="Get cached historical market data",
)
async def get_historical_market_data(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Source timeframe to query"),
    start: datetime | None = Query(None, description="Inclusive start timestamp"),
    end: datetime | None = Query(None, description="Inclusive end timestamp"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataRangeResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_historical(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
        )
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/kline",
    response_model=MarketDataKlineResponse,
    summary="Aggregate historical market data",
)
async def get_kline_market_data(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    interval_seconds: int = Query(..., gt=0, description="Aggregation interval in seconds"),
    duration_seconds: int = Query(..., gt=0, description="Total duration to cover in seconds"),
    timeframe: str | None = Query(None, description="Source timeframe to query"),
    end: datetime | None = Query(None, description="End timestamp for aggregation"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataKlineResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_kline(
            symbol=symbol,
            interval_seconds=interval_seconds,
            duration_seconds=duration_seconds,
            timeframe=timeframe,
            end=end,
        )
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/availability",
    response_model=MarketDataAvailability,
    summary="Get cached market data availability",
)
async def get_market_availability(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Source timeframe to query"),
    refresh: bool = Query(
        False,
        description="Force downstream index refresh before responding",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataAvailability:
    client = _get_market_client(request)
    try:
        availability = await client.fetch_availability(
            symbol=symbol,
            timeframe=timeframe,
            refresh=refresh,
        )
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    needs_backfill = (
        availability.status == "missing"
        and availability.suggested_start is not None
        and availability.suggested_end is not None
    )
    if needs_backfill:
        manager = _get_backfill_manager(request)
        if manager is not None:
            try:
                job = await manager.find_job(
                    symbol,
                    availability.data_type,
                    availability.suggested_start,
                    availability.suggested_end,
                )
                if job is None:
                    job = await manager.enqueue_backfill(
                        symbol,
                        availability.data_type,
                        availability.suggested_start,
                        availability.suggested_end,
                        metadata={"source": "market-availability"},
                    )
            except ValueError as exc:
                LOGGER.warning(
                    "Failed to enqueue backfill for %s (%s): %s",
                    symbol,
                    availability.data_type,
                    exc,
                )
            else:
                availability = availability.model_copy(
                    update={
                        "pending_backfill": True,
                        "backfill_job_id": job.id,
                    }
                )

    return availability


compat_router.include_router(router)
