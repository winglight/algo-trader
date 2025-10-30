"""Historical market data API routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from ..query import MarketDataQueryError, MarketDataQueryService
from ..service import (
    MarketDataService,
    MarketDataServiceError,
    SymbolSubscriptionError,
)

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


_FALLBACK_REASONS = {
    "dataset_missing",
    "dataset_empty",
    "window_empty",
    "index_out_of_date",
}


def _get_market_service(request: Request) -> MarketDataService | None:
    service = getattr(request.app.state, "market_data_service", None)
    return service


async def _fetch_ib_bars(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
) -> list[dict[str, Any]]:
    market_service = _get_market_service(request)
    if market_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service unavailable",
        )
    try:
        return await market_service.fetch_direct_bars(
            symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            use_rth=False,
        )
    except MarketDataServiceError as exc:
        cause = exc.__cause__
        if isinstance(cause, SymbolSubscriptionError):
            return []
        # Falling back to Interactive Brokers is a best-effort attempt. When the
        # upstream request fails we should not surface a 503 response to the
        # client because the cached data pipeline can still return an empty
        # result set. Returning an empty list keeps the response successful and
        # allows the UI to render without blocking on IB availability.
        return []


def _should_use_ib_fallback(exc: MarketDataQueryError) -> bool:
    return exc.status_code == status.HTTP_404_NOT_FOUND and exc.reason in _FALLBACK_REASONS


def _build_historical_response(
    *,
    symbol: str,
    timeframe: str,
    items: list[Mapping[str, Any]],
    start: datetime | None,
    end: datetime | None,
) -> dict[str, object]:
    timestamps: list[datetime] = []
    for record in items:
        parsed = _parse_record_timestamp(record)
        if parsed is not None:
            timestamps.append(parsed)
    if timestamps:
        timestamps.sort()
        start = timestamps[0]
        end = timestamps[-1]
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "count": len(items),
        "items": items,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }


async def _historical_ib_fallback(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
) -> dict[str, object]:
    fallback_items = await _fetch_ib_bars(
        request,
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
    )
    return _build_historical_response(
        symbol=symbol,
        timeframe=timeframe,
        items=fallback_items,
        start=start,
        end=end,
    )


def _build_kline_response(
    *,
    symbol: str,
    timeframe: str,
    interval_seconds: int,
    duration_seconds: int,
    items: list[Mapping[str, Any]],
    end: datetime | None,
) -> dict[str, object]:
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "interval_seconds": interval_seconds,
        "duration_seconds": duration_seconds,
        "count": len(items),
        "items": items,
        "end": end.isoformat() if end else None,
    }


async def _kline_ib_fallback(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    interval_seconds: int,
    duration_seconds: int,
    end: datetime | None,
) -> dict[str, object]:
    end_point = _ensure_utc_datetime(end) or datetime.now(UTC)
    start_point = end_point - timedelta(seconds=duration_seconds)
    fallback_items = await _fetch_ib_bars(
        request,
        symbol=symbol,
        timeframe=timeframe,
        start=start_point,
        end=end_point,
    )
    aggregated_items = _aggregate_fallback_records(
        fallback_items,
        interval_seconds=interval_seconds,
        start=start_point,
        end=end_point,
        symbol=symbol,
    )
    return _build_kline_response(
        symbol=symbol,
        timeframe=timeframe,
        interval_seconds=interval_seconds,
        duration_seconds=duration_seconds,
        items=aggregated_items,
        end=end_point,
    )


def _parse_record_timestamp(record: Mapping[str, Any]) -> datetime | None:
    timestamp = record.get("timestamp")
    if not isinstance(timestamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _ensure_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _floor_to_interval(value: datetime, interval_seconds: int) -> datetime:
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    total_seconds = int((value - epoch).total_seconds())
    floored = total_seconds - (total_seconds % max(1, interval_seconds))
    return epoch + timedelta(seconds=floored)


def _aggregate_fallback_records(
    records: list[Mapping[str, Any]],
    *,
    interval_seconds: int,
    start: datetime,
    end: datetime,
    symbol: str,
) -> list[dict[str, Any]]:
    bucket_seconds = max(interval_seconds, 1)
    buckets: dict[datetime, list[tuple[datetime, Mapping[str, Any]]]] = {}
    for record in records:
        timestamp = _parse_record_timestamp(record)
        if timestamp is None:
            continue
        if timestamp < start or timestamp > end:
            continue
        bucket_start = _floor_to_interval(timestamp, bucket_seconds)
        buckets.setdefault(bucket_start, []).append((timestamp, record))

    aggregated: list[dict[str, Any]] = []
    for bucket_start in sorted(buckets):
        entries = sorted(buckets[bucket_start], key=lambda item: item[0])
        if not entries:
            continue
        bar_records = [entry[1] for entry in entries]
        open_price = float(bar_records[0].get("open", 0.0))
        close_price = float(bar_records[-1].get("close", open_price))
        highs = [float(record.get("high", open_price)) for record in bar_records]
        lows = [float(record.get("low", open_price)) for record in bar_records]
        volume = sum(float(record.get("volume", 0.0)) for record in bar_records)
        aggregated.append(
            {
                "symbol": symbol,
                "timestamp": bucket_start.isoformat(),
                "open": open_price,
                "high": max(highs) if highs else open_price,
                "low": min(lows) if lows else open_price,
                "close": close_price,
                "volume": volume,
                "duration_seconds": float(bucket_seconds),
            }
        )

    return aggregated


@router.get("/historical", summary="Fetch cached historical bars")
async def get_historical(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Timeframe identifier (e.g. bar_1s)"),
    start: datetime | None = Query(None, description="Inclusive start timestamp"),
    end: datetime | None = Query(None, description="Inclusive end timestamp"),
    source: str | None = Query(None, description="Preferred data source (e.g. ib)"),
    service: MarketDataQueryService = Depends(_get_query_service),
    default_timeframe: str = Depends(_get_default_timeframe),
) -> dict[str, object]:
    if start and end and end < start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end must be greater than or equal to start",
        )

    timeframe_value = timeframe or default_timeframe
    source_value = (source or "").strip().lower() or None
    if source_value == "ib":
        items = await _fetch_ib_bars(
            request,
            symbol=symbol,
            timeframe=timeframe_value,
            start=start,
            end=end,
        )
        return _build_historical_response(
            symbol=symbol,
            timeframe=timeframe_value,
            items=items,
            start=start,
            end=end,
        )
    try:
        items = await service.fetch_range(
            symbol,
            timeframe=timeframe_value,
            start=start,
            end=end,
        )
    except MarketDataQueryError as exc:
        if _should_use_ib_fallback(exc):
            return await _historical_ib_fallback(
                request,
                symbol=symbol,
                timeframe=timeframe_value,
                start=start,
                end=end,
            )

        detail: dict[str, object] = {"message": str(exc)}
        if exc.reason:
            detail["reason"] = exc.reason
        if exc.hint:
            detail["hint"] = exc.hint
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc
    if not items:
        return await _historical_ib_fallback(
            request,
            symbol=symbol,
            timeframe=timeframe_value,
            start=start,
            end=end,
        )
    return _build_historical_response(
        symbol=symbol,
        timeframe=timeframe_value,
        items=items,
        start=start,
        end=end,
    )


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
    timeframe_value = timeframe or default_timeframe
    interval = timedelta(seconds=interval_seconds)
    duration = timedelta(seconds=duration_seconds)
    try:
        items = await service.aggregate(
            symbol,
            interval=interval,
            duration=duration,
            timeframe=timeframe_value,
            end=end,
        )
    except MarketDataQueryError as exc:
        if _should_use_ib_fallback(exc):
            return await _kline_ib_fallback(
                request,
                symbol=symbol,
                timeframe=timeframe_value,
                interval_seconds=interval_seconds,
                duration_seconds=duration_seconds,
                end=end,
            )

        detail: dict[str, object] = {"message": str(exc)}
        if exc.reason:
            detail["reason"] = exc.reason
        if exc.hint:
            detail["hint"] = exc.hint
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc

    if not items:
        return await _kline_ib_fallback(
            request,
            symbol=symbol,
            timeframe=timeframe_value,
            interval_seconds=interval_seconds,
            duration_seconds=duration_seconds,
            end=end,
        )

    return _build_kline_response(
        symbol=symbol,
        timeframe=timeframe_value,
        interval_seconds=interval_seconds,
        duration_seconds=duration_seconds,
        items=items,
        end=end,
    )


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

