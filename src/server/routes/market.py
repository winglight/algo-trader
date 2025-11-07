"""Routes aggregating Market Data service APIs for the main application."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from typing import Any, Mapping

from ..account import (
    AccountServiceClient,
    AccountServiceResponseError,
    AccountServiceUnavailable,
)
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
    MarketDataSubscriptionStream,
    MarketDataSubscriptionStreamSubscriber,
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
from .account import _get_account_client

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


class ActiveMarketSubscriptionSummary(BaseModel):
    """Aggregated subscription metadata including local coordinator details."""

    subscription_id: str
    symbol: str
    sec_type: str | None = None
    timeframe: str | None = None
    enable_dom: bool | None = None
    enable_ticker: bool | None = None
    enable_bars: bool | None = None
    started_at: datetime | None = None
    owner_count: int | None = None
    owners: list[str] | None = None
    metadata: dict[str, Any] | None = None
    sources: list[str] = Field(
        default_factory=list,
        description="Services contributing to this subscription record",
    )
    streams: list[MarketDataSubscriptionStream] = Field(
        default_factory=list,
        description="Per-stream subscriber breakdown",
    )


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
    "/subscription/active",
    response_model=list[ActiveMarketSubscriptionSummary],
    summary="List active streaming subscriptions with local coordinator metadata",
)
async def list_active_market_subscriptions(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[ActiveMarketSubscriptionSummary]:
    client = _get_market_client(request)
    try:
        configs = await client.list_subscriptions()
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    coordinator = getattr(request.app.state, "market_subscription_coordinator", None)
    summary_map: dict[str, ActiveMarketSubscriptionSummary] = {}
    subscription_order: list[str] = []

    for config in configs:
        started_at: datetime | None = None
        owner_count: int | None = None
        owners: list[str] | None = None
        timeframe: str | None = (
            config.timeframe.strip() if isinstance(config.timeframe, str) else None
        )
        if isinstance(coordinator, MarketSubscriptionCoordinator):
            record = await coordinator.get_subscription_record(config.subscription_id)
            if record is not None:
                started_at = record.started_at
                owner_count = len(record.owners)
                if record.owners:
                    try:
                        owners = sorted(record.owners.keys())
                    except Exception:
                        owners = list(record.owners.keys())
                timeframe = record.timeframe or timeframe
        streams: list[MarketDataSubscriptionStream] = []
        if config.streams:
            for stream in config.streams:
                stream_copy = stream.model_copy(deep=True)
                for subscriber in stream_copy.subscribers:
                    if not getattr(subscriber, "source", None):
                        subscriber.source = "market-data-service"
                streams.append(stream_copy)
            if owner_count is None:
                unique_owners: set[str] = set()
                for stream in streams:
                    for subscriber in stream.subscribers:
                        if subscriber.owner_id:
                            unique_owners.add(subscriber.owner_id)
                if unique_owners:
                    owner_count = len(unique_owners)
                    owners = sorted(unique_owners)
        timeframe_hint: str | None = None
        if isinstance(config.metadata, Mapping):
            tf_candidate = config.metadata.get("timeframe")
            if isinstance(tf_candidate, str) and tf_candidate.strip():
                timeframe_hint = tf_candidate.strip()
        if timeframe_hint is None and streams:
            for stream in streams:
                metadata = stream.metadata or {}
                if isinstance(metadata, Mapping):
                    tf_candidate = metadata.get("timeframe")
                    if isinstance(tf_candidate, str) and tf_candidate.strip():
                        timeframe_hint = tf_candidate.strip()
                        break
                for subscriber in stream.subscribers:
                    subscriber_metadata = subscriber.metadata or {}
                    if isinstance(subscriber_metadata, Mapping):
                        tf_candidate = subscriber_metadata.get("timeframe")
                        if isinstance(tf_candidate, str) and tf_candidate.strip():
                            timeframe_hint = tf_candidate.strip()
                            break
                if timeframe_hint:
                    break
        if timeframe is None and timeframe_hint:
            timeframe = timeframe_hint

        summary = ActiveMarketSubscriptionSummary(
            subscription_id=config.subscription_id,
            symbol=config.symbol,
            sec_type=config.sec_type,
            timeframe=timeframe,
            enable_dom=config.enable_dom,
            enable_ticker=config.enable_ticker,
            enable_bars=config.enable_bars,
            started_at=started_at,
            owner_count=owner_count,
            owners=owners,
            metadata=config.metadata if isinstance(config.metadata, dict) else None,
            sources=["market-data-service"],
            streams=streams,
        )
        summary_map[config.subscription_id] = summary
        subscription_order.append(config.subscription_id)

    account_client: AccountServiceClient | None = None
    try:
        account_client, _ = await _get_account_client(request)
    except Exception:  # pragma: no cover - defensive fallback
        account_client = None

    account_items = []
    if isinstance(account_client, AccountServiceClient):
        try:
            response = await account_client.fetch_market_subscriptions()
            account_items = response.items
        except AccountServiceUnavailable as exc:
            LOGGER.warning("Account service unavailable when listing subscriptions", exc_info=exc)
        except AccountServiceResponseError as exc:
            LOGGER.warning(
                "Account service responded with error when listing subscriptions",
                extra={
                    "account_service.status_code": exc.status_code,
                    "account_service.detail": exc.detail,
                },
            )

    for record in account_items:
        streams = [
            stream.strip().lower()
            for stream in record.streams
            if isinstance(stream, str) and stream.strip()
        ]
        if not streams:
            streams = ["ticker"]
        subscription_key = record.subscription_id or record.symbol or ""
        if not subscription_key:
            subscription_key = f"account::{record.symbol}" if record.symbol else "account::unknown"
        summary = summary_map.get(subscription_key)
        metadata = record.metadata or {}
        sanitized_metadata = dict(metadata)
        summary_symbol = record.symbol or (summary.symbol if summary else subscription_key)
        timeframe_hint: str | None = None
        tf_candidate = sanitized_metadata.get("timeframe")
        if isinstance(tf_candidate, str) and tf_candidate.strip():
            timeframe_hint = tf_candidate.strip()

        if summary is None:
            summary = ActiveMarketSubscriptionSummary(
                subscription_id=subscription_key,
                symbol=summary_symbol,
                sec_type=sanitized_metadata.get("sec_type"),
                timeframe=timeframe_hint,
                enable_dom=True if "dom" in streams else None,
                enable_ticker=True if "ticker" in streams else None,
                enable_bars=True if any(entry in {"bar", "bars"} for entry in streams) else None,
                started_at=None,
                owner_count=None,
                owners=None,
                metadata=sanitized_metadata or None,
                sources=["account-service"],
                streams=[],
            )
            summary_map[subscription_key] = summary
            subscription_order.append(subscription_key)
        else:
            summary.symbol = summary_symbol
            if summary.metadata is None and sanitized_metadata:
                summary.metadata = dict(sanitized_metadata)
            elif sanitized_metadata:
                merged = dict(summary.metadata or {})
                for key, value in sanitized_metadata.items():
                    merged.setdefault(key, value)
                summary.metadata = merged or None
            if summary.sec_type is None and sanitized_metadata.get("sec_type"):
                summary.sec_type = sanitized_metadata.get("sec_type")
            if summary.timeframe is None and timeframe_hint:
                summary.timeframe = timeframe_hint
            if "account-service" not in summary.sources:
                summary.sources.append("account-service")

        subscriber = None
        if record.owner_id:
            subscriber_metadata = dict(sanitized_metadata)
            subscriber_metadata.pop("source", None)
            subscriber_name: str | None = None
            for key in ("name", "display_name", "alias"):
                value = subscriber_metadata.get(key)
                if isinstance(value, str) and value.strip():
                    subscriber_name = value.strip()
                    subscriber_metadata.pop(key, None)
                    break
            subscribed_at_ms: int | None = None
            if record.requested_at:
                timestamp = record.requested_at
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                subscribed_at_ms = int(timestamp.timestamp() * 1000)
            subscriber = MarketDataSubscriptionStreamSubscriber(
                owner_id=record.owner_id,
                reference_count=1,
                metadata=subscriber_metadata or None,
                source="account-service",
                name=subscriber_name,
                subscribed_at=subscribed_at_ms,
            )

        for stream_name in streams:
            stream_type = "bars" if stream_name == "bar" else stream_name
            existing_stream = next(
                (stream for stream in summary.streams if stream.stream_type == stream_type),
                None,
            )
            if existing_stream is None:
                subscribers = [subscriber] if subscriber else []
                owner_count = len(subscribers)
                total_references = None
                if subscriber and subscriber.reference_count is not None:
                    total_references = subscriber.reference_count
                elif owner_count:
                    total_references = owner_count
                stream_metadata = dict(sanitized_metadata) if sanitized_metadata else None
                summary.streams.append(
                    MarketDataSubscriptionStream(
                        subscription_id=summary.subscription_id,
                        stream_type=stream_type,
                        enabled=True if subscriber else None,
                        owner_count=owner_count,
                        total_references=total_references,
                        metadata=stream_metadata,
                        subscribers=subscribers,
                    )
                )
            else:
                if subscriber and not any(
                    existing.owner_id == subscriber.owner_id
                    for existing in existing_stream.subscribers
                ):
                    existing_stream.subscribers.append(subscriber)
                    existing_stream.owner_count = len(existing_stream.subscribers)
                    if subscriber.reference_count is not None:
                        if existing_stream.total_references is None:
                            existing_stream.total_references = 0
                        existing_stream.total_references += subscriber.reference_count
                    elif existing_stream.total_references is not None:
                        existing_stream.total_references += 1
                if existing_stream.metadata is None and sanitized_metadata:
                    existing_stream.metadata = dict(sanitized_metadata)
                if existing_stream.enabled is None and subscriber:
                    existing_stream.enabled = True
            if stream_type == "dom" and summary.enable_dom is None:
                summary.enable_dom = True
            if stream_type == "ticker" and summary.enable_ticker is None:
                summary.enable_ticker = True
            if stream_type == "bars" and summary.enable_bars is None:
                summary.enable_bars = True

    for summary in summary_map.values():
        owner_ids: set[str] = set(summary.owners or [])
        for stream in summary.streams:
            for subscriber in stream.subscribers:
                if subscriber.owner_id:
                    owner_ids.add(subscriber.owner_id)
                if subscriber.source and subscriber.source not in summary.sources:
                    summary.sources.append(subscriber.source)
        owner_ids.discard("")
        if owner_ids:
            summary.owners = sorted(owner_ids)
            summary.owner_count = len(summary.owners)
        if summary.enable_dom is None:
            if any(
                stream.stream_type == "dom"
                and (stream.enabled or stream.owner_count > 0)
                for stream in summary.streams
            ):
                summary.enable_dom = True
        if summary.enable_ticker is None:
            if any(
                stream.stream_type == "ticker"
                and (stream.enabled or stream.owner_count > 0)
                for stream in summary.streams
            ):
                summary.enable_ticker = True
        if summary.enable_bars is None:
            if any(
                stream.stream_type == "bars"
                and (stream.enabled or stream.owner_count > 0)
                for stream in summary.streams
            ):
                summary.enable_bars = True
        if summary.sources:
            # Preserve insertion order while removing duplicates
            summary.sources = list(dict.fromkeys(summary.sources))

    return [summary_map[key] for key in subscription_order if key in summary_map]


@router.get(
    "/bar/latest",
    response_model=MarketLatestBarResponse,
    summary="Fetch the most recent bar for a subscription",
)
async def get_latest_bar(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    force_refresh: bool = Query(
        False, description="Force refresh from IB for the latest bar"
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketLatestBarResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_bar(subscription_id, force_refresh=force_refresh)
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
