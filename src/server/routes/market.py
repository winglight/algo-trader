"""Routes aggregating Market Data service APIs for the main application."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, computed_field
from typing import Any, Mapping, Sequence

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
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionStopResponse,
    MarketDataSubscriptionSubscriber,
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
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Flattened subscribers across all streams",
    )

    @computed_field(return_type=list[MarketDataSubscriptionSubscriber])
    def dom_subscribers(self) -> list[MarketDataSubscriptionSubscriber]:
        return [
            subscriber
            for subscriber in self.subscribers
            if subscriber.stream == "dom"
        ]

    @computed_field(return_type=list[MarketDataSubscriptionSubscriber])
    def ticker_subscribers(self) -> list[MarketDataSubscriptionSubscriber]:
        return [
            subscriber
            for subscriber in self.subscribers
            if subscriber.stream == "ticker"
        ]

    @computed_field(return_type=list[MarketDataSubscriptionSubscriber])
    def bar_subscribers(self) -> list[MarketDataSubscriptionSubscriber]:
        return [
            subscriber
            for subscriber in self.subscribers
            if subscriber.stream == "bars"
        ]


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
    if (
        payload.stop_dom is None
        and payload.stop_ticker is None
        and payload.stop_bars is None
    ):
        payload = payload.model_copy(
            update={"stop_dom": True, "stop_ticker": True, "stop_bars": True}
        )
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

    def _extract_timeframe_from_entry(entry: Mapping[str, Any] | None) -> str | None:
        if not isinstance(entry, Mapping):
            return None
        candidates: list[Any] = []
        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            candidates.append(metadata)
        payload = entry.get("payload")
        if isinstance(payload, Mapping):
            candidates.append(payload)
        for candidate in candidates:
            value = candidate.get("timeframe") if isinstance(candidate, Mapping) else None
            if isinstance(value, str):
                normalized = value.strip()
                if normalized:
                    return normalized
        return None

    def _extract_timeframe_from_snapshots(
        snapshots: Mapping[str, Any] | None,
    ) -> str | None:
        if not isinstance(snapshots, Mapping):
            return None
        for key in ("bars", "historical", "ticker", "dom"):
            entry = snapshots.get(key)
            hint = _extract_timeframe_from_entry(entry)
            if hint:
                return hint
        return None

    for config in configs:
        timeframe: str | None = (
            config.timeframe.strip() if isinstance(config.timeframe, str) else None
        )
        started_at: datetime | None = None
        owner_count: int | None = None
        owners: list[str] | None = None
        record_snapshots: Mapping[str, Any] | None = None
        config_snapshots: Mapping[str, Any] | None = None

        snapshots_obj = getattr(config, "snapshots", None)
        if snapshots_obj is not None:
            if isinstance(snapshots_obj, Mapping):
                config_snapshots = snapshots_obj
            elif hasattr(snapshots_obj, "model_dump") and callable(
                getattr(snapshots_obj, "model_dump")
            ):
                try:
                    config_snapshots = snapshots_obj.model_dump(
                        mode="python", exclude_none=True
                    )
                except TypeError:
                    config_snapshots = snapshots_obj.model_dump()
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
                record_snapshots = getattr(record, "snapshots", None)
        subscribers: list[MarketDataSubscriptionSubscriber] = []
        seen_subscribers: set[tuple[str | None, str | None, str | None]] = set()

        def _append_subscriber(
            candidate: MarketDataSubscriptionSubscriber | Mapping[str, Any]
        ) -> None:
            try:
                if isinstance(candidate, MarketDataSubscriptionSubscriber):
                    model = candidate.model_copy(deep=True)
                else:
                    model = MarketDataSubscriptionSubscriber.model_validate(candidate)
            except Exception:
                return
            key = (model.stream, model.owner_id, model.source)
            if key in seen_subscribers:
                return
            seen_subscribers.add(key)
            subscribers.append(model)

        for subscriber in config.subscribers:
            _append_subscriber(subscriber)

        if record is not None:
            record_subscribers = getattr(record, "subscribers", None)
            if isinstance(record_subscribers, Sequence) and not isinstance(
                record_subscribers, (str, bytes, bytearray)
            ):
                for entry in record_subscribers:
                    if isinstance(entry, Mapping):
                        _append_subscriber(entry)
        if owner_count is None and subscribers:
            owner_ids = {subscriber.owner_id for subscriber in subscribers if subscriber.owner_id}
            if owner_ids:
                owner_count = len(owner_ids)
                owners = sorted(owner_ids)
        timeframe_hint: str | None = None
        if timeframe_hint is None and config_snapshots:
            timeframe_hint = _extract_timeframe_from_snapshots(config_snapshots)
        if timeframe_hint is None and record_snapshots:
            timeframe_hint = _extract_timeframe_from_snapshots(record_snapshots)
        if timeframe_hint is None and isinstance(config.metadata, Mapping):
            tf_candidate = config.metadata.get("timeframe")
            if isinstance(tf_candidate, str) and tf_candidate.strip():
                timeframe_hint = tf_candidate.strip()
        if timeframe_hint is None:
            for subscriber in subscribers:
                metadata = subscriber.metadata or {}
                if isinstance(metadata, Mapping):
                    tf_candidate = metadata.get("timeframe")
                    if isinstance(tf_candidate, str) and tf_candidate.strip():
                        timeframe_hint = tf_candidate.strip()
                        break
        if timeframe is None and timeframe_hint:
            timeframe = timeframe_hint
        metadata_copy = (
            dict(config.metadata) if isinstance(config.metadata, Mapping) else None
        )
        sources: list[str] = []
        for subscriber in subscribers:
            if subscriber.source and subscriber.source not in sources:
                sources.append(subscriber.source)
        if not sources:
            sources.append("market-data-service")
        summary_map[config.subscription_id] = ActiveMarketSubscriptionSummary(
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
            metadata=metadata_copy,
            sources=sources,
            subscribers=subscribers,
        )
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
            LOGGER.warning(
                "Account service unavailable when listing subscriptions", exc_info=exc
            )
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
            subscription_key = (
                f"account::{record.symbol}" if record.symbol else "account::unknown"
            )
        summary = summary_map.get(subscription_key)
        metadata = record.metadata or {}
        sanitized_metadata = dict(metadata)
        summary_symbol = record.symbol or (summary.symbol if summary else subscription_key)
        timeframe_hint = None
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
                enable_bars=True
                if any(entry in {"bar", "bars"} for entry in streams)
                else None,
                metadata=sanitized_metadata or None,
                sources=["account-service"],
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

        for stream_name in streams:
            stream_type = "bars" if stream_name == "bar" else stream_name
            if stream_type not in {"dom", "ticker", "bars"}:
                continue
            if summary.enable_dom is None and stream_type == "dom":
                summary.enable_dom = True
            if summary.enable_ticker is None and stream_type == "ticker":
                summary.enable_ticker = True
            if summary.enable_bars is None and stream_type == "bars":
                summary.enable_bars = True
            if record.owner_id:
                subscriber_metadata = dict(sanitized_metadata)
                subscriber_metadata.pop("source", None)
                subscriber_metadata.pop("sec_type", None)
                candidate = MarketDataSubscriptionSubscriber(
                    stream=stream_type,
                    owner_id=record.owner_id,
                    source="account-service",
                    metadata=subscriber_metadata or None,
                )
                if not any(
                    existing.owner_id == candidate.owner_id
                    and existing.source == candidate.source
                    and existing.stream == candidate.stream
                    for existing in summary.subscribers
                ):
                    summary.subscribers.append(candidate)

    for summary in summary_map.values():
        owner_ids: set[str] = set(summary.owners or [])
        for subscriber in summary.subscribers:
            if subscriber.owner_id:
                owner_ids.add(subscriber.owner_id)
            if subscriber.source and subscriber.source not in summary.sources:
                summary.sources.append(subscriber.source)
        owner_ids.discard("")
        if owner_ids:
            summary.owners = sorted(owner_ids)
            summary.owner_count = len(summary.owners)
        if summary.enable_dom is None:
            summary.enable_dom = bool(summary.dom_subscribers)
        if summary.enable_ticker is None:
            summary.enable_ticker = bool(summary.ticker_subscribers)
        if summary.enable_bars is None:
            summary.enable_bars = bool(summary.bar_subscribers)
        if summary.sources:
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
