"""Historical market data API routes."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from ..query import MarketDataQueryError, MarketDataQueryService

router = APIRouter(prefix="/market", tags=["market-data"])


def _get_query_service(request: Request) -> MarketDataQueryService:
    service = getattr(request.app.state, "market_data_query", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data query service unavailable",
        )
    return service


def _get_default_timeframe(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    return getattr(settings, "default_timeframe", "bar_1s")


@router.get("/historical", summary="Fetch cached historical bars")
async def get_historical(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Timeframe identifier (e.g. bar_1s)"),
    start: datetime | None = Query(None, description="Inclusive start timestamp"),
    end: datetime | None = Query(None, description="Inclusive end timestamp"),
    service: MarketDataQueryService = Depends(_get_query_service),
    default_timeframe: str = Depends(_get_default_timeframe),
) -> dict[str, object]:
    if start and end and end < start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end must be greater than or equal to start",
        )

    try:
        items = await service.fetch_range(
            symbol,
            timeframe=timeframe or default_timeframe,
            start=start,
            end=end,
        )
    except MarketDataQueryError as exc:
        detail: dict[str, object] = {"message": str(exc)}
        if exc.reason:
            detail["reason"] = exc.reason
        if exc.hint:
            detail["hint"] = exc.hint
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc
    return {
        "symbol": symbol,
        "timeframe": timeframe or default_timeframe,
        "count": len(items),
        "items": items,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }


@router.get("/kline", summary="Aggregate historical bars into higher intervals")
async def get_kline(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(
        None, description="Source timeframe for aggregation"
    ),
    interval_seconds: int = Query(
        ..., gt=0, description="Aggregation interval in seconds"
    ),
    duration_seconds: int = Query(
        ..., gt=0, description="Total duration to cover in seconds"
    ),
    end: datetime | None = Query(
        None, description="End timestamp for aggregation (defaults to now)"
    ),
    service: MarketDataQueryService = Depends(_get_query_service),
    default_timeframe: str = Depends(_get_default_timeframe),
) -> dict[str, object]:
    try:
        items = await service.aggregate(
            symbol,
            interval=timedelta(seconds=interval_seconds),
            duration=timedelta(seconds=duration_seconds),
            timeframe=timeframe or default_timeframe,
            end=end,
        )
    except MarketDataQueryError as exc:
        detail: dict[str, object] = {"message": str(exc)}
        if exc.reason:
            detail["reason"] = exc.reason
        if exc.hint:
            detail["hint"] = exc.hint
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc

    return {
        "symbol": symbol,
        "timeframe": timeframe or default_timeframe,
        "interval_seconds": interval_seconds,
        "duration_seconds": duration_seconds,
        "count": len(items),
        "items": items,
        "end": end.isoformat() if end else None,
    }


@router.get("/availability", summary="Return cached data availability for a symbol")
async def get_availability(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Timeframe identifier (e.g. bar_1s)"),
    refresh: bool = Query(
        False, description="Force refresh from the local index before responding"
    ),
    service: MarketDataQueryService = Depends(_get_query_service),
    default_timeframe: str = Depends(_get_default_timeframe),
) -> dict[str, object]:
    availability = await service.availability(
        symbol,
        timeframe=timeframe or default_timeframe,
        refresh=refresh,
    )

    if availability is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Availability index is not configured",
        )

    return availability

