"""Routes aggregating Market Data service APIs for the main application."""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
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
    MarketDataSubscriptionStatus,
    MarketDataSubscriptionSubscriber,
    MarketLatestBarResponse,
    MarketLatestDOMResponse,
    MarketLatestTickerResponse,
)
from ..market_subscriptions import MarketSubscriptionCoordinator, SubscriptionRecord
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


class ActiveMarketSubscriptionStreamSummary(BaseModel):
    """Per-stream summary enriched with coordinator state."""

    stream_type: str = Field(..., description="Canonical stream identifier")
    enabled: bool | None = Field(
        None, description="Whether the stream is currently enabled downstream"
    )
    owner_count: int = Field(
        0, description="Distinct owners attached to the stream"
    )
    total_references: int = Field(
        0, description="Total reference count reported for the stream"
    )
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers attached to the specific stream",
    )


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
    streams: list[ActiveMarketSubscriptionStreamSummary] = Field(
        default_factory=list,
        description="Per-stream rollup including coordinator annotations",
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
    response_model=MarketDataSubscriptionStatus,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Stop an existing streaming subscription",
)
async def stop_market_subscription(
    request: Request,
    payload: MarketDataSubscriptionStopRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataSubscriptionStatus:
    client = _get_market_client(request)
    try:
        response = await client.stop_subscription(payload)
        return response.subscription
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

    def _normalize_subscribers(
        items: Sequence[MarketDataSubscriptionSubscriber] | Sequence[Mapping[str, Any]] | None,
    ) -> list[MarketDataSubscriptionSubscriber]:
        normalized: list[MarketDataSubscriptionSubscriber] = []
        if not items:
            return normalized
        for entry in items:
            if isinstance(entry, MarketDataSubscriptionSubscriber):
                normalized.append(entry)
                continue
            if isinstance(entry, Mapping):
                try:
                    normalized.append(MarketDataSubscriptionSubscriber.model_validate(entry))
                except Exception:
                    continue
        return normalized

    def _normalize_record_subscribers(
        items: Sequence[Mapping[str, Any]] | None,
    ) -> list[MarketDataSubscriptionSubscriber]:
        if not items:
            return []
        normalized: list[MarketDataSubscriptionSubscriber] = []
        for entry in items:
            if not isinstance(entry, Mapping):
                continue
            try:
                normalized.append(MarketDataSubscriptionSubscriber.model_validate(entry))
            except Exception:
                continue
        return normalized

    def _merge_unique_subscribers(
        *collections: Sequence[MarketDataSubscriptionSubscriber],
    ) -> list[MarketDataSubscriptionSubscriber]:
        merged: list[MarketDataSubscriptionSubscriber] = []
        seen: set[tuple[str | None, str | None, str | None]] = set()
        for collection in collections:
            for subscriber in collection:
                key = (subscriber.stream, subscriber.owner_id, subscriber.source)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(subscriber)
        return merged

    async def _resolve_record(
        subscription_id: str,
    ) -> SubscriptionRecord | None:
        if not isinstance(coordinator, MarketSubscriptionCoordinator):
            return None
        return await coordinator.get_subscription_record(subscription_id)

    stream_owner_attr = {
        "dom": "dom",
        "ticker": "ticker",
        "bars": "bars",
    }

    def _canonical_from_account_stream(entry: Mapping[str, Any]) -> str | None:
        stream_value = entry.get("stream_type") or entry.get("stream")
        if not isinstance(stream_value, str):
            return None
        token = stream_value.strip().lower()
        if not token:
            return None
        mapping = {
            "market.dom": "dom",
            "dom": "dom",
            "orderbook": "dom",
            "market.ticker": "ticker",
            "ticker": "ticker",
            "market.bar": "bars",
            "market.bars": "bars",
            "bar": "bars",
            "bars": "bars",
        }
        return mapping.get(token, token)

    def _subscriber_matches_stream(
        subscriber: MarketDataSubscriptionSubscriber, stream_type: str
    ) -> bool:
        stream_value = subscriber.stream
        if not isinstance(stream_value, str):
            return False
        token = stream_value.strip().lower()
        if not token:
            return False
        mapping = {
            "market.dom": "dom",
            "dom": "dom",
            "market.depth": "dom",
            "depth": "dom",
            "orderbook": "dom",
            "market.ticker": "ticker",
            "ticker": "ticker",
            "tickers": "ticker",
            "market.bar": "bars",
            "market.bars": "bars",
            "bars": "bars",
            "bar": "bars",
        }
        canonical = mapping.get(token, token)
        return canonical == stream_type

    for config in configs:
        record = await _resolve_record(config.subscription_id)
        timeframe = record.timeframe if record and record.timeframe else config.timeframe

        record_subscribers = _normalize_record_subscribers(
            record.subscribers if record else None
        )
        combined_subscribers = _merge_unique_subscribers(
            _normalize_subscribers(config.subscribers),
            record_subscribers,
        )

        stream_summaries: list[ActiveMarketSubscriptionStreamSummary] = []
        for stream_type in ("dom", "ticker", "bars"):
            config_field = (
                "bar_subscribers" if stream_type == "bars" else f"{stream_type}_subscribers"
            )
            record_field = (
                "bar_subscribers" if stream_type == "bars" else f"{stream_type}_subscribers"
            )
            config_collection = _normalize_subscribers(
                getattr(config, config_field, [])
            )
            record_collection = _normalize_record_subscribers(
                getattr(record, record_field, None) if record else None
            )
            stream_subscribers = _merge_unique_subscribers(
                config_collection,
                record_collection,
            )
            if not stream_subscribers and combined_subscribers:
                fallback_streams = [
                    subscriber
                    for subscriber in combined_subscribers
                    if _subscriber_matches_stream(subscriber, stream_type)
                ]
                if fallback_streams:
                    stream_subscribers = _merge_unique_subscribers(
                        stream_subscribers, fallback_streams
                    )
            owner_count = 0
            total_references = 0
            if record and record.owners:
                attr = stream_owner_attr[stream_type]
                owner_count = sum(
                    1 for state in record.owners.values() if getattr(state, attr) > 0
                )
                total_references = sum(
                    getattr(state, attr) for state in record.owners.values()
                )
            elif stream_subscribers:
                owner_ids = {
                    subscriber.owner_id
                    for subscriber in stream_subscribers
                    if subscriber.owner_id
                }
                owner_count = len(owner_ids)
            enabled_field = (
                "bar_stream_enabled" if stream_type == "bars" else f"{stream_type}_stream_enabled"
            )
            stream_enabled = (
                getattr(record, enabled_field)
                if record is not None
                else getattr(config, f"enable_{stream_type}")
            )
            stream_summaries.append(
                ActiveMarketSubscriptionStreamSummary(
                    stream_type=stream_type,
                    enabled=stream_enabled,
                    owner_count=owner_count,
                    total_references=total_references,
                    subscribers=stream_subscribers,
                )
            )

        metadata_copy = (
            dict(config.metadata) if isinstance(config.metadata, Mapping) else None
        )
        owner_count = len(record.owners) if record and record.owners else None
        owners = sorted(record.owners.keys()) if record and record.owners else None
        if owner_count is None:
            owner_ids = {
                subscriber.owner_id
                for subscriber in combined_subscribers
                if subscriber.owner_id
            }
            if owner_ids:
                owner_count = len(owner_ids)
                owners = sorted(owner_ids)
        enable_dom = (
            record.dom_stream_enabled if record else config.enable_dom
        )
        enable_ticker = (
            record.ticker_stream_enabled if record else config.enable_ticker
        )
        enable_bars = (
            record.bar_stream_enabled if record else config.enable_bars
        )
        sources = sorted(
            {
                subscriber.source
                for stream in stream_summaries
                for subscriber in (stream.subscribers or [])
                if subscriber.source
            }
        )
        if not sources:
            sources = ["market-data-service"]

        summary = ActiveMarketSubscriptionSummary(
            subscription_id=config.subscription_id,
            symbol=config.symbol,
            sec_type=config.sec_type,
            timeframe=timeframe,
            enable_dom=enable_dom,
            enable_ticker=enable_ticker,
            enable_bars=enable_bars,
            started_at=record.started_at if record else None,
            owner_count=owner_count,
            owners=owners,
            metadata=metadata_copy,
            sources=sources,
            streams=stream_summaries,
        )
        summary_map[config.subscription_id] = summary
        subscription_order.append(config.subscription_id)

    account_client: AccountServiceClient | None = None
    try:
        account_client, _ = await _get_account_client(request)
    except Exception:  # pragma: no cover - defensive fallback
        account_client = None

    if isinstance(account_client, AccountServiceClient):
        try:
            response = await account_client.fetch_market_subscriptions()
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
        else:
            for record in response.items:
                subscription_key = record.subscription_id or record.symbol or ""
                if not subscription_key:
                    subscription_key = (
                        f"account::{record.symbol}" if record.symbol else "account::unknown"
                    )
                metadata = dict(record.metadata or {})
                timeframe_hint = metadata.get("timeframe")
                if isinstance(timeframe_hint, str):
                    timeframe_hint = timeframe_hint.strip() or None
                else:
                    timeframe_hint = None
                source = record.source or metadata.get("source") or "account-service"
                summary = summary_map.get(subscription_key)
                if summary is None:
                    summary = ActiveMarketSubscriptionSummary(
                        subscription_id=subscription_key,
                        symbol=record.symbol or subscription_key,
                        sec_type=metadata.get("sec_type"),
                        timeframe=timeframe_hint,
                        enable_dom=None,
                        enable_ticker=None,
                        enable_bars=None,
                        metadata=metadata or None,
                        sources=[source],
                    )
                    summary_map[subscription_key] = summary
                    subscription_order.append(subscription_key)
                else:
                    if summary.metadata is None and metadata:
                        summary.metadata = metadata or None
                    elif metadata:
                        merged = dict(summary.metadata or {})
                        for key, value in metadata.items():
                            merged.setdefault(key, value)
                        summary.metadata = merged or None
                    if summary.sec_type is None and metadata.get("sec_type"):
                        summary.sec_type = metadata.get("sec_type")
                    if summary.timeframe is None and timeframe_hint:
                        summary.timeframe = timeframe_hint
                    if source and source not in summary.sources:
                        summary.sources.append(source)

                stream_summary_index = {
                    stream.stream_type: stream for stream in summary.streams or []
                }
                stream_entries = record.streams or []
                if isinstance(stream_entries, Sequence):
                    for stream_entry in stream_entries:
                        if not isinstance(stream_entry, Mapping):
                            continue
                        canonical = _canonical_from_account_stream(stream_entry)
                        if not canonical:
                            continue
                        stream_name: str | None = None
                        stream_value = stream_entry.get("stream")
                        if isinstance(stream_value, str) and stream_value.strip():
                            stream_name = stream_value.strip()
                        elif canonical:
                            stream_name = canonical
                        if not stream_name:
                            continue
                        subscriber_payload = {
                            "stream": stream_name,
                            "owner_id": record.owner_id or source,
                            "source": source,
                            "metadata": dict(stream_entry.get("metadata") or {}),
                        }
                        try:
                            subscriber_model = MarketDataSubscriptionSubscriber.model_validate(
                                subscriber_payload
                            )
                        except Exception:
                            continue
                        summary.subscribers = _merge_unique_subscribers(
                            summary.subscribers, [subscriber_model]
                        )
                        stream_summary = stream_summary_index.get(canonical)
                        if stream_summary is None:
                            enabled_flag = stream_entry.get("enabled")
                            stream_summary = ActiveMarketSubscriptionStreamSummary(
                                stream_type=canonical,
                                enabled=bool(enabled_flag)
                                if isinstance(enabled_flag, bool)
                                else None,
                            )
                            summary.streams.append(stream_summary)
                            stream_summary_index[canonical] = stream_summary
                        elif (
                            stream_summary.enabled is None
                            and isinstance(stream_entry.get("enabled"), bool)
                        ):
                            stream_summary.enabled = bool(stream_entry["enabled"])
                        stream_summary.subscribers = _merge_unique_subscribers(
                            stream_summary.subscribers, [subscriber_model]
                        )
                        owner_ids = {
                            sub.owner_id
                            for sub in stream_summary.subscribers
                            if sub.owner_id
                        }
                        if owner_ids:
                            stream_summary.owner_count = len(owner_ids)
                        elif isinstance(stream_entry.get("owner_count"), int):
                            stream_summary.owner_count = max(
                                stream_summary.owner_count,
                                int(stream_entry.get("owner_count", 0)),
                            )
                        total_references = 0
                        for subscriber in stream_summary.subscribers:
                            if subscriber.reference_count:
                                total_references += int(subscriber.reference_count)
                        if total_references:
                            stream_summary.total_references = total_references
                        elif isinstance(stream_entry.get("total_references"), int):
                            stream_summary.total_references = max(
                                stream_summary.total_references,
                                int(stream_entry.get("total_references", 0)),
                            )
                        elif owner_ids:
                            stream_summary.total_references = max(
                                stream_summary.total_references,
                                len(owner_ids),
                            )

    for summary in summary_map.values():
        stream_subscribers = [
            sub
            for stream in summary.streams or []
            for sub in (stream.subscribers or [])
            if sub and sub.owner_id
        ]
        owner_ids = {sub.owner_id for sub in stream_subscribers}
        if owner_ids:
            summary.owners = sorted(owner_ids)
            summary.owner_count = len(summary.owners)
        elif summary.owner_count is None and summary.owners:
            summary.owner_count = len(summary.owners)
        if summary.sources:
            summary.sources = list(dict.fromkeys(summary.sources))

    strategy_client = getattr(request.app.state, "strategy_client", None)
    if strategy_client is not None:
        try:
            strategies_response = await strategy_client.list_strategies()
        except Exception:
            strategies_response = None
        if strategies_response is not None:
            for record in strategies_response.strategies:
                try:
                    if not getattr(record, "active", False):
                        continue
                    runtime = await strategy_client.get_runtime_detail(record.id)
                except Exception:
                    continue
                snapshot = runtime.get("snapshot") if isinstance(runtime, Mapping) else None
                subscriptions = None
                if isinstance(snapshot, Mapping):
                    subscriptions = snapshot.get("subscriptions")
                    if subscriptions is None:
                        subscriptions = snapshot.get("market_data_subscriptions")
                if not isinstance(subscriptions, Sequence):
                    continue
                for entry in subscriptions:
                    if not isinstance(entry, Mapping):
                        continue
                    sub_id = entry.get("subscriptionId") or entry.get("subscription_id")
                    symbol = entry.get("symbol") or sub_id
                    if not isinstance(sub_id, str) or not sub_id.strip():
                        continue
                    if not isinstance(symbol, str) or not symbol.strip():
                        symbol = str(sub_id)
                    summary = summary_map.get(sub_id)
                    if summary is None:
                        summary = ActiveMarketSubscriptionSummary(
                            subscription_id=str(sub_id),
                            symbol=str(symbol),
                            sources=["strategy-service", str(record.name or record.id)],
                        )
                        summary_map[sub_id] = summary
                        subscription_order.append(sub_id)
                    elif "strategy-service" not in summary.sources:
                        summary.sources.append("strategy-service")
                    streams = entry.get("streams")
                    if not isinstance(streams, Sequence):
                        streams = []
                    stream_index = {st.stream_type: st for st in summary.streams}
                    for st in streams:
                        if not isinstance(st, Mapping):
                            continue
                        stream_type = st.get("streamType") or st.get("stream_type")
                        if not isinstance(stream_type, str):
                            continue
                        subscribers_raw = st.get("subscribers")
                        subscribers: list[MarketDataSubscriptionSubscriber] = []
                        if isinstance(subscribers_raw, Sequence):
                            for s in subscribers_raw:
                                if not isinstance(s, Mapping):
                                    continue
                                payload = {
                                    "stream": s.get("stream") or stream_type,
                                    "owner_id": s.get("ownerId") or s.get("owner_id") or str(record.name or record.id),
                                    "source": s.get("source") or "strategy-service",
                                }
                                try:
                                    subscribers.append(
                                        MarketDataSubscriptionSubscriber.model_validate(payload)
                                    )
                                except Exception:
                                    continue
                        if stream_type in stream_index:
                            merged = _merge_unique_subscribers(stream_index[stream_type].subscribers, subscribers)
                            stream_index[stream_type].subscribers = merged
                            owners = {sub.owner_id for sub in merged if sub.owner_id}
                            if owners:
                                stream_index[stream_type].owner_count = len(owners)
                        else:
                            summary.streams.append(
                                ActiveMarketSubscriptionStreamSummary(
                                    stream_type=str(stream_type),
                                    enabled=None,
                                    subscribers=subscribers,
                                    owner_count=len({sub.owner_id for sub in subscribers if sub.owner_id}) if subscribers else 0,
                                )
                            )
                        # subscribers merged per stream; do not populate a top-level subscribers field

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
        LOGGER.warning(
            "Historical fetch unavailable: symbol=%s timeframe=%s start=%s end=%s base_url=%s reason=%s (%s)",
            symbol,
            timeframe,
            start,
            end,
            getattr(client, "base_url", None),
            str(exc),
            type(exc).__name__,
        )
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


@router.post(
    "/subscription/resubscribe",
    summary="Trigger resubscribe of all active market data subscriptions",
)
async def resubscribe_market_subscriptions(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_market_client(request)
    try:
        return await client.resubscribe_all()
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


compat_router.include_router(router)
