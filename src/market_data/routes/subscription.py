"""Subscription management and latest market data routes."""

from __future__ import annotations

import logging
from typing import Any, Iterable, Literal, Mapping, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, model_validator

from ..config import MarketDataSubscription
from ..service import (
    ContractQualificationError,
    ActiveSubscriptionSnapshot,
    MarketDataService,
    RealTimeDataUnavailableError,
    SubscriptionNotFoundError,
    SymbolSubscriptionAmbiguousError,
    SymbolSubscriptionNotFoundError,
    _flatten_subscription_metadata,
)

__all__ = ["router"]

LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/market", tags=["market-data-subscriptions"])


def _get_service(request: Request) -> MarketDataService:
    service = getattr(request.app.state, "market_data_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data streaming service unavailable",
        )
    return service


def _parse_subscription_components(subscription_id: str) -> dict[str, str | None]:
    symbol = subscription_id.strip()
    sec_type = exchange = currency = local_symbol = None
    if "|" in symbol:
        # Backwards compatibility with legacy composite identifiers
        parts = [part.strip() for part in symbol.split("|") if part.strip()]
        symbol = parts[0] if parts else ""
    return {
        "symbol": symbol or None,
        "sec_type": sec_type or None,
        "exchange": exchange or None,
        "currency": currency or None,
        "local_symbol": local_symbol or None,
    }


def _resolve_symbol_params(
    *,
    subscription_id: str | None,
    symbol: str | None,
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
) -> tuple[str, str | None, str | None, str | None, str | None]:
    if symbol:
        return symbol, sec_type, exchange, currency, local_symbol
    if subscription_id:
        components = _parse_subscription_components(subscription_id)
        resolved_symbol = components["symbol"]
        if not resolved_symbol:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="subscription_id is malformed and missing symbol information",
            )
        return (
            resolved_symbol,
            sec_type or components["sec_type"],
            exchange or components["exchange"],
            currency or components["currency"],
            local_symbol or components["local_symbol"],
        )
    raise HTTPException(
        status.HTTP_400_BAD_REQUEST,
        detail="symbol or subscription_id must be provided",
    )


def _resolve_timeframe_hint(
    config: MarketDataSubscription, metadata: Mapping[str, Any] | None
) -> str | None:
    timeframe_candidate = getattr(config, "bar_timeframe", None)
    if isinstance(timeframe_candidate, str):
        normalized = timeframe_candidate.strip()
        if normalized:
            return normalized
    if metadata:
        for key in ("timeframe", "bar_timeframe"):
            value = metadata.get(key)
            if isinstance(value, str):
                normalized = value.strip()
                if normalized:
                    return normalized
    return None


class SubscriptionRequest(BaseModel):
    subscription_id: str | None = Field(None, min_length=1)
    owner_id: str | None = Field(None, min_length=1)
    symbol: str = Field(..., min_length=1)
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    enable_dom: bool = True
    enable_ticker: bool = True
    enable_bars: bool = True
    depth_rows: int | None = Field(None, ge=1)
    dom_channel: str | None = None
    ticker_channel: str | None = None
    bar_channel: str | None = None
    dom_throttle_seconds: float | None = Field(None, ge=0)
    ticker_throttle_seconds: float | None = Field(None, ge=0)
    bar_throttle_seconds: float | None = Field(None, ge=0)
    ticker_snapshot: bool = False
    bar_size: str | None = None
    bar_duration: str | None = None
    bar_what_to_show: str | None = None
    bar_use_rth: bool | None = None
    keep_up_to_date: bool = True
    auto_restart: bool | None = None
    restart_delay_seconds: float | None = Field(None, ge=0)
    metadata: dict[str, Any] | None = None
    contract: dict[str, Any] | None = None


class SubscriptionResponse(BaseModel):
    subscription_id: str
    historical_bars: list[dict[str, Any]]
    latest_bar: dict[str, Any] | None
    latest_dom: dict[str, Any] | None
    latest_ticker: dict[str, Any] | None
    status: str


class SubscriptionStreamSubscriberResponse(BaseModel):
    owner_id: str = Field(..., description="Subscriber owner identifier")
    reference_count: int = Field(
        ..., description="Number of active attachments referencing this stream"
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Caller-provided metadata merged for the owner"
    )
    name: str | None = Field(
        None, description="Latest resolved display name for the owner"
    )
    subscribed_at: int | None = Field(
        None, description="Epoch timestamp (ms) when the owner last attached"
    )


class SubscriptionStreamResponse(BaseModel):
    subscription_id: str = Field(..., description="Underlying subscription identifier")
    stream_type: Literal["dom", "ticker", "bars"] = Field(
        ..., description="Logical stream feature type"
    )
    request_id: int | None = Field(
        None, description="Downstream request identifier associated with the stream"
    )
    enabled: bool | None = Field(
        None, description="Whether the downstream stream is currently enabled"
    )
    owner_count: int = Field(
        ..., description="Number of unique owners attached to the stream"
    )
    total_references: int | None = Field(
        None, description="Aggregate reference count across all owners"
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Subscription metadata relevant to the stream"
    )
    subscribers: list[SubscriptionStreamSubscriberResponse] = Field(
        default_factory=list,
        description="Per-owner breakdown for the stream",
    )


class SubscriptionSymbolResponse(BaseModel):
    subscription_id: str = Field(
        ..., description="Canonical subscription identifier"
    )
    symbol: str = Field(..., description="Instrument symbol")
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = Field(None, description="Exchange code")
    currency: str | None = Field(None, description="Currency code")
    local_symbol: str | None = Field(None, description="Local symbol override")
    timeframe: str | None = Field(None, description="Preferred bar timeframe hint")
    metadata: dict[str, Any] | None = Field(
        None, description="Subscription metadata supplied during provisioning"
    )
    streams: list[SubscriptionStreamResponse] = Field(
        default_factory=list,
        description="Active streams grouped by feature type",
    )


class SubscriptionStopRequest(BaseModel):
    subscription_id: str | None = Field(None, min_length=1)
    symbol: str | None = Field(None, min_length=1)
    sec_type: str | None = Field(None, description="Security type override")
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    owner_id: str | None = Field(None, min_length=1)

    @model_validator(mode="after")
    def _ensure_identifier(self) -> "SubscriptionStopRequest":
        if not self.subscription_id and not self.symbol:
            raise ValueError("subscription_id or symbol must be provided")
        return self


@router.post("/subscription/start", response_model=SubscriptionResponse)
async def start_subscription(
    payload: SubscriptionRequest,
    service: MarketDataService = Depends(_get_service),
) -> SubscriptionResponse:
    # 针对特殊符号进行归一化覆写：MET 路由至 CME 期货
    symbol_key = (payload.symbol or "").strip().upper()
    sec_type = (payload.sec_type or "STK").strip().upper()
    exchange = (payload.exchange or "").strip().upper() or None

    if symbol_key == "MET":
        # 强制修正为期货合约，并路由到 CME（IB 对 MET 的交易所编码)
        sec_type = "FUT"
        exchange = "CME"

    config = MarketDataSubscription(
        symbol=symbol_key,
        sec_type=sec_type,
        exchange=exchange,
        currency=payload.currency,
        local_symbol=payload.local_symbol,
        enable_dom=payload.enable_dom,
        enable_ticker=payload.enable_ticker,
        enable_bars=payload.enable_bars,
        depth_rows=payload.depth_rows,
        dom_channel=payload.dom_channel,
        ticker_channel=payload.ticker_channel,
        bar_channel=payload.bar_channel,
        dom_throttle_seconds=payload.dom_throttle_seconds,
        ticker_throttle_seconds=payload.ticker_throttle_seconds,
        bar_throttle_seconds=payload.bar_throttle_seconds,
        ticker_snapshot=payload.ticker_snapshot,
        bar_size=payload.bar_size,
        bar_duration=payload.bar_duration,
        bar_what_to_show=payload.bar_what_to_show,
        bar_use_rth=payload.bar_use_rth,
        keep_up_to_date=payload.keep_up_to_date,
        auto_restart=payload.auto_restart,
        restart_delay_seconds=payload.restart_delay_seconds,
        metadata=payload.metadata,
        contract=payload.contract,
    )

    try:
        upsert_result = await service.upsert_subscription(
            config,
            replace_subscription_id=payload.subscription_id,
            owner_id=payload.owner_id,
        )
    except ContractQualificationError as exc:
        LOGGER.warning(
            "Failed to start subscription due to contract qualification error: %s",
            exc,
            extra={
                "subscription_id": payload.subscription_id,
                "symbol": payload.symbol,
                "sec_type": payload.sec_type,
                "exchange": payload.exchange,
                "currency": payload.currency,
                "local_symbol": payload.local_symbol,
                "owner_id": payload.owner_id,
            },
        )
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    subscription_id = upsert_result.subscription_id
    historical = await service.get_historical_bars(subscription_id) or []
    latest_bar = await service.get_latest_bar(subscription_id)
    latest_dom = await service.get_latest_dom(subscription_id)
    latest_ticker = await service.get_latest_price(subscription_id)

    return SubscriptionResponse(
        subscription_id=subscription_id,
        historical_bars=historical,
        latest_bar=latest_bar,
        latest_dom=latest_dom,
        latest_ticker=latest_ticker,
        status=upsert_result.status,
    )


@router.post("/subscription/stop", status_code=status.HTTP_202_ACCEPTED)
async def stop_subscription(
    payload: SubscriptionStopRequest,
    service: MarketDataService = Depends(_get_service),
) -> dict[str, str]:
    subscription_id = payload.subscription_id
    resolved_config: MarketDataSubscription | None = None
    if subscription_id is None:
        assert payload.symbol is not None  # validated by model
        try:
            config = await service.resolve_active_subscription(
                payload.symbol,
                sec_type=payload.sec_type,
                exchange=payload.exchange,
                currency=payload.currency,
                local_symbol=payload.local_symbol,
            )
        except SymbolSubscriptionNotFoundError as exc:
            LOGGER.warning(
                "Failed to resolve subscription for stop request: %s (context=%s)",
                exc,
                {
                    "subscription_id": payload.subscription_id,
                    "owner_id": payload.owner_id,
                    "symbol": payload.symbol,
                    "sec_type": payload.sec_type,
                    "exchange": payload.exchange,
                    "currency": payload.currency,
                    "local_symbol": payload.local_symbol,
                },
            )
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except SymbolSubscriptionAmbiguousError as exc:
            LOGGER.warning(
                "Ambiguous subscription lookup for stop request: %s (context=%s)",
                exc,
                {
                    "subscription_id": payload.subscription_id,
                    "owner_id": payload.owner_id,
                    "symbol": payload.symbol,
                    "sec_type": payload.sec_type,
                    "exchange": payload.exchange,
                    "currency": payload.currency,
                    "local_symbol": payload.local_symbol,
                },
            )
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        resolved_config = config
        subscription_id = config.subscription_id
    try:
        await service.remove_subscription(
            subscription_id, owner_id=payload.owner_id
        )
    except SubscriptionNotFoundError as exc:  # pragma: no cover - defensive
        LOGGER.warning(
            "Failed to stop subscription: %s (context=%s)",
            exc,
            {
                "subscription_id": subscription_id,
                "owner_id": payload.owner_id,
                "symbol": getattr(resolved_config, "symbol", None) or payload.symbol,
                "sec_type": getattr(resolved_config, "sec_type", None)
                or payload.sec_type,
                "exchange": getattr(resolved_config, "exchange", None)
                or payload.exchange,
                "currency": getattr(resolved_config, "currency", None)
                or payload.currency,
                "local_symbol": getattr(resolved_config, "local_symbol", None)
                or payload.local_symbol,
            },
        )
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return {"subscription_id": subscription_id}


@router.get("/subscription", response_model=list[SubscriptionSymbolResponse])
async def list_subscriptions(
    service: MarketDataService = Depends(_get_service),
) -> list[SubscriptionSymbolResponse]:
    snapshots = await service.list_active()
    response: list[SubscriptionSymbolResponse] = []
    for snapshot in snapshots:
        config = snapshot.config
        metadata_mapping: Mapping[str, Any] | None = None
        stream_summary: Mapping[str, Any] | None = None
        if snapshot.streams:
            stream_summary = snapshot.streams
        elif isinstance(config.metadata, Mapping):
            stream_summary = config.metadata
        if isinstance(config.metadata, Mapping):
            metadata_mapping = config.metadata
        flat_metadata = _flatten_subscription_metadata(metadata_mapping)
        streams: list[SubscriptionStreamResponse] = []
        for stream_type, enabled in (
            ("bars", config.enable_bars),
            ("ticker", config.enable_ticker),
            ("dom", config.enable_dom),
        ):
            stream_key = cast(Literal["dom", "ticker", "bars"], stream_type)
            subscribers: list[SubscriptionStreamSubscriberResponse] = []
            total_references = 0
            stream_payload = (
                stream_summary.get(stream_key)
                if isinstance(stream_summary, Mapping)
                else None
            )
            subscriber_entries: list[Mapping[str, Any]] = []
            if isinstance(stream_payload, Mapping):
                raw_subscribers = stream_payload.get("subscribers", [])
                if isinstance(raw_subscribers, Iterable):
                    subscriber_entries = [
                        entry
                        for entry in raw_subscribers
                        if isinstance(entry, Mapping)
                    ]
            for entry in subscriber_entries:
                owner_id = entry.get("owner_id")
                if not isinstance(owner_id, str) or not owner_id:
                    continue
                reference_count = entry.get("reference_count")
                if not isinstance(reference_count, int):
                    attachments = entry.get("attachments")
                    if isinstance(attachments, Iterable):
                        reference_count = sum(
                            1
                            for attachment in attachments
                            if isinstance(attachment, Mapping)
                        )
                    else:
                        reference_count = 0
                if reference_count <= 0:
                    continue
                metadata_obj = entry.get("metadata")
                metadata_payload = (
                    dict(metadata_obj)
                    if isinstance(metadata_obj, Mapping)
                    else None
                )
                name_obj = entry.get("name")
                name_value = name_obj if isinstance(name_obj, str) and name_obj else None
                subscribed_at_obj = entry.get("subscribed_at")
                subscribed_at_value = (
                    int(subscribed_at_obj)
                    if isinstance(subscribed_at_obj, (int, float))
                    else None
                )
                subscribers.append(
                    SubscriptionStreamSubscriberResponse(
                        owner_id=owner_id,
                        reference_count=reference_count,
                        metadata=metadata_payload,
                        name=name_value,
                        subscribed_at=subscribed_at_value,
                    )
                )
                total_references += reference_count
            if not subscribers and not enabled:
                continue
            stream_metadata: dict[str, Any] | None = None
            if isinstance(stream_payload, Mapping):
                flattened = _flatten_subscription_metadata({stream_key: stream_payload})
                stream_metadata = flattened or None
            if stream_metadata == {}:
                stream_metadata = None
            request_id_value: int | None = None
            if isinstance(stream_payload, Mapping):
                candidate = stream_payload.get("request_id")
                if isinstance(candidate, int):
                    request_id_value = candidate
            enabled_override: bool | None = None
            if isinstance(stream_payload, Mapping):
                enabled_candidate = stream_payload.get("enabled")
                if isinstance(enabled_candidate, bool):
                    enabled_override = enabled_candidate
            owner_count_value: int | None = None
            if isinstance(stream_payload, Mapping):
                owner_candidate = stream_payload.get("owner_count")
                if isinstance(owner_candidate, int):
                    owner_count_value = owner_candidate
            if owner_count_value is None:
                owner_count_value = len(subscribers)
            total_reference_value: int | None = None
            if isinstance(stream_payload, Mapping):
                total_candidate = stream_payload.get("total_references")
                if isinstance(total_candidate, int) and total_candidate > 0:
                    total_reference_value = total_candidate
            if total_reference_value is None:
                total_reference_value = total_references or None
            enabled_flag = (
                enabled_override
                if enabled_override is not None
                else (bool(enabled) if enabled is not None else None)
            )
            streams.append(
                SubscriptionStreamResponse(
                    subscription_id=config.subscription_id,
                    stream_type=stream_key,
                    request_id=request_id_value,
                    enabled=enabled_flag,
                    owner_count=owner_count_value,
                    total_references=total_reference_value,
                    metadata=stream_metadata,
                    subscribers=subscribers,
                )
            )
        streams.sort(key=lambda item: (0 if item.enabled else 1, item.stream_type))
        timeframe = _resolve_timeframe_hint(config, flat_metadata)
        symbol_metadata = dict(flat_metadata) if flat_metadata else None
        if symbol_metadata == {}:
            symbol_metadata = None
        response.append(
            SubscriptionSymbolResponse(
                subscription_id=config.subscription_id,
                symbol=config.symbol,
                sec_type=config.sec_type,
                exchange=config.exchange,
                currency=config.currency,
                local_symbol=config.local_symbol,
                timeframe=timeframe,
                metadata=symbol_metadata,
                streams=streams,
            )
        )
    response.sort(key=lambda item: item.symbol)
    return response


@router.get("/bar/latest")
async def get_latest_bar(
    subscription_id: str | None = Query(
        None,
        min_length=1,
        description="Existing subscription identifier (deprecated)",
        deprecated=True,
    ),
    symbol: str | None = Query(None, min_length=1, description="Symbol identifier"),
    sec_type: str | None = Query(None, description="Security type"),
    exchange: str | None = Query(None, description="Exchange"),
    currency: str | None = Query(None, description="Currency"),
    local_symbol: str | None = Query(None, description="Local symbol"),
    force_refresh: bool = Query(
        False,
        description="Force refresh the latest bar snapshot for active subscriptions",
    ),
    ensure_snapshot: bool = Query(
        True,
        description="Fetch a historical snapshot if the symbol is not subscribed",
    ),
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        # Prefer subscription-based lookup when an id is provided, allowing
        # callers to control refresh behavior explicitly.
        if subscription_id:
            latest = await service.get_latest_bar(
                subscription_id,
                force_refresh=force_refresh,
            )
        else:
            symbol_value, sec_type_value, exchange_value, currency_value, local_symbol_value = (
                _resolve_symbol_params(
                    subscription_id=subscription_id,
                    symbol=symbol,
                    sec_type=sec_type,
                    exchange=exchange,
                    currency=currency,
                    local_symbol=local_symbol,
                )
            )
            latest = await service.get_latest_bar_by_symbol(
                symbol_value,
                sec_type=sec_type_value,
                exchange=exchange_value,
                currency=currency_value,
                local_symbol=local_symbol_value,
                ensure_snapshot=ensure_snapshot,
            )
    except SymbolSubscriptionAmbiguousError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except RealTimeDataUnavailableError as exc:
        detail: dict[str, Any] = {"message": str(exc)}
        if exc.reason:
            detail["reason"] = exc.reason
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        ) from exc
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No bar data available for symbol",
        )
    return dict(latest)


@router.get("/ticker/latest")
async def get_latest_ticker(
    subscription_id: str | None = Query(
        None,
        min_length=1,
        description="Existing subscription identifier (deprecated)",
        deprecated=True,
    ),
    symbol: str | None = Query(None, min_length=1, description="Symbol identifier"),
    sec_type: str | None = Query(None, description="Security type"),
    exchange: str | None = Query(None, description="Exchange"),
    currency: str | None = Query(None, description="Currency"),
    local_symbol: str | None = Query(None, description="Local symbol"),
    snapshot: bool = Query(
        True,
        description="Request an IB snapshot when no cached ticker is available",
    ),
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    symbol_value, sec_type_value, exchange_value, currency_value, local_symbol_value = (
        _resolve_symbol_params(
            subscription_id=subscription_id,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )
    )
    try:
        latest = await service.get_latest_ticker_by_symbol(
            symbol_value,
            sec_type=sec_type_value,
            exchange=exchange_value,
            currency=currency_value,
            local_symbol=local_symbol_value,
            ensure_snapshot=True,
            snapshot=snapshot,
        )
    except SymbolSubscriptionAmbiguousError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except RealTimeDataUnavailableError as exc:
        detail: dict[str, Any] = {"message": str(exc)}
        if exc.reason:
            detail["reason"] = exc.reason
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        ) from exc
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No ticker data available for symbol",
        )
    return dict(latest)


@router.get("/dom/latest")
async def get_latest_dom(
    subscription_id: str | None = Query(
        None,
        min_length=1,
        description="Existing subscription identifier (deprecated)",
        deprecated=True,
    ),
    symbol: str | None = Query(None, min_length=1, description="Symbol identifier"),
    sec_type: str | None = Query(None, description="Security type"),
    exchange: str | None = Query(None, description="Exchange"),
    currency: str | None = Query(None, description="Currency"),
    local_symbol: str | None = Query(None, description="Local symbol"),
    depth_rows: int | None = Query(None, ge=1, description="Desired DOM depth"),
    ensure_snapshot: bool = Query(
        True,
        description="Fetch a DOM snapshot if the symbol is not subscribed",
    ),
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    symbol_value, sec_type_value, exchange_value, currency_value, local_symbol_value = (
        _resolve_symbol_params(
            subscription_id=subscription_id,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )
    )
    try:
        latest = await service.get_latest_dom_by_symbol(
            symbol_value,
            sec_type=sec_type_value,
            exchange=exchange_value,
            currency=currency_value,
            local_symbol=local_symbol_value,
            depth_rows=depth_rows,
            ensure_snapshot=ensure_snapshot,
        )
    except SymbolSubscriptionAmbiguousError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except RealTimeDataUnavailableError as exc:
        detail: dict[str, Any] = {"message": str(exc)}
        if exc.reason:
            detail["reason"] = exc.reason
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        ) from exc
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No DOM data available for symbol",
        )
    return dict(latest)
