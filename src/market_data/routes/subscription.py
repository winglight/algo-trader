"""Subscription management and latest market data routes."""

from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping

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


class MarketSubscriptionSubscriber(BaseModel):
    """Simplified subscriber information derived from active attachments."""

    owner_id: str = Field(..., description="Logical owner identifier")
    source: str = Field(..., description="Resolved subscriber source identifier")
    metadata: dict[str, Any] | None = Field(
        None, description="Merged metadata collected from attachments"
    )


class MarketSubscriptionState(BaseModel):
    """Summary of an active market data subscription."""

    subscription_id: str = Field(..., description="Canonical subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = Field(None, description="Exchange code")
    currency: str | None = Field(None, description="Currency code")
    local_symbol: str | None = Field(None, description="Local symbol override")
    enable_dom: bool = Field(False, description="Whether DOM streaming is enabled")
    enable_ticker: bool = Field(
        False, description="Whether ticker streaming is enabled"
    )
    enable_bars: bool = Field(False, description="Whether bar streaming is enabled")
    dom_subscribers: list[MarketSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the DOM stream",
    )
    ticker_subscribers: list[MarketSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the ticker stream",
    )
    bar_subscribers: list[MarketSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the bar stream",
    )


_STREAM_KEYS = ("dom", "ticker", "bars")


def _normalise_string(value: Any) -> str | None:
    if isinstance(value, str):
        candidate = value.strip()
        return candidate or None
    if value is None:
        return None
    try:
        candidate = str(value)
    except Exception:  # pragma: no cover - defensive
        return None
    candidate = candidate.strip()
    return candidate or None


def _extract_feature_flags(*candidates: Mapping[str, Any] | None) -> dict[str, bool]:
    flags = {key: False for key in _STREAM_KEYS}
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        for key in _STREAM_KEYS:
            value = candidate.get(key)
            if isinstance(value, bool):
                flags[key] = flags[key] or value
            elif isinstance(value, (int, float)):
                flags[key] = flags[key] or bool(value)
    return flags


def _merge_metadata(
    candidates: Iterable[Mapping[str, Any] | None]
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        merged.update(dict(candidate))
    return merged


def _resolve_subscriber_source(
    owner_id: str,
    metadata_candidates: Iterable[Mapping[str, Any] | None],
    name_candidates: Iterable[Any],
) -> str:
    for metadata in metadata_candidates:
        if not isinstance(metadata, Mapping):
            continue
        for key in ("source", "strategy_id"):
            resolved = _normalise_string(metadata.get(key))
            if resolved:
                return resolved
    for name in name_candidates:
        resolved = _normalise_string(name)
        if resolved:
            return resolved
    return owner_id


def _register_subscriber(
    buckets: dict[str, dict[tuple[str, str], dict[str, Any]]],
    owner_id: str,
    feature_flags: Mapping[str, bool],
    metadata_candidates: Iterable[Mapping[str, Any] | None],
    name_candidates: Iterable[Any],
) -> None:
    if not owner_id:
        return
    flags = {key: bool(feature_flags.get(key, False)) for key in _STREAM_KEYS}
    if not any(flags.values()):
        return
    metadata_list = [
        candidate for candidate in metadata_candidates if isinstance(candidate, Mapping)
    ]
    name_list = list(name_candidates)
    source = _resolve_subscriber_source(owner_id, metadata_list, name_list)
    merged_metadata = _merge_metadata(metadata_list)
    for stream_key, enabled in flags.items():
        if not enabled:
            continue
        bucket = buckets[stream_key]
        entry_key = (owner_id, source)
        entry = bucket.get(entry_key)
        if entry is None:
            payload: dict[str, Any] = {
                "owner_id": owner_id,
                "source": source,
            }
            if merged_metadata:
                payload["metadata"] = dict(merged_metadata)
            bucket[entry_key] = payload
            continue
        if merged_metadata:
            metadata_payload = entry.setdefault("metadata", {})
            metadata_payload.update(merged_metadata)


def _extract_snapshot_subscribers(
    snapshot: ActiveSubscriptionSnapshot,
) -> dict[str, list[MarketSubscriptionSubscriber]]:
    buckets: dict[str, dict[tuple[str, str], dict[str, Any]]] = {
        key: {} for key in _STREAM_KEYS
    }
    owners = snapshot.owners or {}
    owner_context: dict[str, dict[str, Any]] = {}

    for owner_id, payload in owners.items():
        if not isinstance(owner_id, str) or not owner_id:
            continue
        owner_payload = payload if isinstance(payload, Mapping) else {}
        owner_metadata = owner_payload.get("metadata")
        if not isinstance(owner_metadata, Mapping):
            owner_metadata = None
        owner_name = owner_payload.get("name")
        if not isinstance(owner_name, str):
            owner_name = None
        owner_features = _extract_feature_flags(owner_payload.get("features"))
        owner_context[owner_id] = {
            "metadata": owner_metadata,
            "name": owner_name,
            "features": owner_features,
        }
        attachments = owner_payload.get("attachments")
        has_attachment = False
        if isinstance(attachments, Iterable):
            for attachment in attachments:
                if not isinstance(attachment, Mapping):
                    continue
                has_attachment = True
                attachment_metadata = attachment.get("metadata")
                if not isinstance(attachment_metadata, Mapping):
                    attachment_metadata = None
                attachment_name = attachment.get("name")
                if not isinstance(attachment_name, str):
                    attachment_name = None
                attachment_features = _extract_feature_flags(
                    attachment.get("features"), owner_features
                )
                _register_subscriber(
                    buckets,
                    owner_id,
                    attachment_features,
                    filter(
                        None,
                        [attachment_metadata, owner_metadata],
                    ),
                    filter(None, [attachment_name, owner_name]),
                )
        if not has_attachment and any(owner_features.values()):
            _register_subscriber(
                buckets,
                owner_id,
                owner_features,
                [owner_metadata] if owner_metadata else [],
                [owner_name] if owner_name else [],
            )

    streams = snapshot.streams or {}
    for stream_key in _STREAM_KEYS:
        stream_payload = streams.get(stream_key)
        if not isinstance(stream_payload, Mapping):
            continue
        subscribers = stream_payload.get("subscribers", [])
        if not isinstance(subscribers, Iterable):
            continue
        for subscriber in subscribers:
            if not isinstance(subscriber, Mapping):
                continue
            owner_id = subscriber.get("owner_id")
            if not isinstance(owner_id, str) or not owner_id:
                continue
            subscriber_metadata = subscriber.get("metadata")
            if not isinstance(subscriber_metadata, Mapping):
                subscriber_metadata = None
            subscriber_name = subscriber.get("name")
            if not isinstance(subscriber_name, str):
                subscriber_name = None
            owner_ctx = owner_context.get(owner_id, {})
            subscriber_features = _extract_feature_flags(subscriber.get("features"))
            if not subscriber_features.get(stream_key):
                subscriber_features[stream_key] = True
            metadata_candidates: list[Mapping[str, Any]] = []
            if subscriber_metadata:
                metadata_candidates.append(subscriber_metadata)
            owner_metadata = owner_ctx.get("metadata")
            if isinstance(owner_metadata, Mapping):
                metadata_candidates.append(owner_metadata)
            name_candidates = [
                candidate
                for candidate in (subscriber_name, owner_ctx.get("name"))
                if isinstance(candidate, str)
            ]
            attachments = subscriber.get("attachments")
            if not isinstance(attachments, Iterable):
                if metadata_candidates or name_candidates:
                    _register_subscriber(
                        buckets,
                        owner_id,
                        subscriber_features,
                        metadata_candidates,
                        name_candidates,
                    )
                continue
            for attachment in attachments:
                if not isinstance(attachment, Mapping):
                    continue
                attachment_metadata = attachment.get("metadata")
                if not isinstance(attachment_metadata, Mapping):
                    attachment_metadata = None
                attachment_name = attachment.get("name")
                if not isinstance(attachment_name, str):
                    attachment_name = None
                attachment_features = _extract_feature_flags(
                    attachment.get("features"), subscriber_features
                )
                if not attachment_features.get(stream_key):
                    attachment_features[stream_key] = True
                metadata_candidates = [
                    candidate
                    for candidate in (
                        attachment_metadata,
                        subscriber_metadata,
                        owner_ctx.get("metadata"),
                    )
                    if isinstance(candidate, Mapping)
                ]
                name_candidates = [
                    candidate
                    for candidate in (
                        attachment_name,
                        subscriber_name,
                        owner_ctx.get("name"),
                    )
                    if isinstance(candidate, str)
                ]
                _register_subscriber(
                    buckets,
                    owner_id,
                    attachment_features,
                    metadata_candidates,
                    name_candidates,
                )
            if (not isinstance(attachments, Iterable) or not any(
                isinstance(item, Mapping) for item in attachments
            )) and not metadata_candidates and not name_candidates:
                _register_subscriber(
                    buckets,
                    owner_id,
                    subscriber_features,
                    [],
                    [],
                )

    result: dict[str, list[MarketSubscriptionSubscriber]] = {}
    for stream_key, entries in buckets.items():
        subscribers: list[MarketSubscriptionSubscriber] = []
        for (owner_id, source), payload in sorted(
            entries.items(), key=lambda item: (item[0][1], item[0][0])
        ):
            metadata_payload = payload.get("metadata")
            metadata_value = (
                dict(metadata_payload)
                if isinstance(metadata_payload, Mapping) and metadata_payload
                else None
            )
            subscribers.append(
                MarketSubscriptionSubscriber(
                    owner_id=owner_id,
                    source=source,
                    metadata=metadata_value,
                )
            )
        result[stream_key] = subscribers
    return result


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


@router.get("/subscription", response_model=list[MarketSubscriptionState])
async def list_subscriptions(
    service: MarketDataService = Depends(_get_service),
) -> list[MarketSubscriptionState]:
    snapshots = await service.list_active()
    states: list[MarketSubscriptionState] = []
    for snapshot in snapshots:
        config = snapshot.config
        subscriber_map = _extract_snapshot_subscribers(snapshot)
        states.append(
            MarketSubscriptionState(
                subscription_id=config.subscription_id,
                symbol=config.symbol,
                sec_type=config.sec_type,
                exchange=config.exchange,
                currency=config.currency,
                local_symbol=config.local_symbol,
                enable_dom=bool(getattr(config, "enable_dom", False)),
                enable_ticker=bool(getattr(config, "enable_ticker", False)),
                enable_bars=bool(getattr(config, "enable_bars", False)),
                dom_subscribers=subscriber_map.get("dom", []),
                ticker_subscribers=subscriber_map.get("ticker", []),
                bar_subscribers=subscriber_map.get("bars", []),
            )
        )
    states.sort(key=lambda item: (item.symbol, item.subscription_id))
    return states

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
        description="Force refresh from the downstream provider when possible",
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
        latest = await service.get_latest_bar_by_symbol(
            symbol_value,
            sec_type=sec_type_value,
            exchange=exchange_value,
            currency=currency_value,
            local_symbol=local_symbol_value,
            force_refresh=force_refresh,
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
