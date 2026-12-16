"""Subscription management and latest market data routes."""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import Annotated, Any, Iterable, Mapping, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, model_validator
from fastapi.responses import StreamingResponse
from datetime import UTC, datetime

from src.market_data.chart_session import describe_chart_session
from src.market_data.config import MarketDataSubscription
from src.market_data.service import (
    ContractQualificationError,
    ContractQualificationServiceUnavailableError,
    ActiveSubscriptionSnapshot,
    MarketDataService,
    MarketDataServiceError,
    RealTimeDataUnavailableError,
    SubscriptionNotFoundError,
    SubscriptionUpsertResult,
    SymbolSubscriptionAmbiguousError,
    SymbolSubscriptionNotFoundError,
)
from ati_shared_sdk.common.broker.contracts import ContractParams
from ati_shared_sdk.common.broker.instrument_query import contract_descriptor
from ati_shared_sdk.common.broker import BrokerCapabilityError

__all__ = ["router"]

LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/market", tags=["market-data-subscriptions"])
_LATEST_BAR_READ_TIMEOUT_SECONDS = 8.0
_SUBSCRIPTION_LIST_CACHE_MAX_TTL_SECONDS = 60.0
_subscription_list_cache: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = {}


def _invalidate_subscription_list_cache() -> None:
    _subscription_list_cache.clear()


def _get_service(request: Request) -> MarketDataService:
    service = getattr(request.app.state, "market_data_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data streaming service unavailable",
        )
    return service


@router.get('/subscription/events')
async def subscription_events(subscription_id: str = Query(...,min_length=1,max_length=500),
                              service: MarketDataService = Depends(_get_service)):
    if subscription_id not in service._subscriptions:
        raise HTTPException(404,'Subscription not found')
    from src.market_data.subscription_events import encoded_subscription_frames
    return StreamingResponse(encoded_subscription_frames(service,subscription_id),media_type='text/event-stream',headers={
        'Cache-Control':'no-cache','X-Accel-Buffering':'no'})


def _latest_price_payload(latest: Mapping[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    # Keep the source-time provenance with the price.  Account service uses
    # this endpoint during a fill-triggered refresh; returning only the number
    # forces it to stamp a replayed/cached bar with the current wall clock and
    # can make an old price look safe for real-time risk evaluation.
    for key in ("price", "price_source", "timestamp", "observed_at"):
        value = latest.get(key)
        if value is not None:
            payload[key] = value
    return payload


def _split_query_tokens(values: Sequence[str] | None) -> list[str]:
    tokens: list[str] = []
    for value in values or []:
        for token in str(value or "").split(","):
            normalized = token.strip()
            if normalized:
                tokens.append(normalized)
    return tokens


def _normalise_stream_filter(values: Sequence[str] | None) -> set[str]:
    streams: set[str] = set()
    for value in _split_query_tokens(values):
        token = value.strip().lower().replace("-", "_")
        if token in {"bar", "bars", "market_bar", "market_bars"}:
            streams.add("bars")
        elif token in {"latest", "latest_price", "market_price_latest"}:
            streams.add("latest_price")
        elif token in {"ticker", "tickers"}:
            streams.add("ticker")
        elif token in {"dom", "book", "orderbook"}:
            streams.add("dom")
    return streams


def _subscription_matches_stream(status_payload: "SubscriptionStatus", streams: set[str]) -> bool:
    if not streams:
        return True
    return any(
        (
            stream == "bars" and status_payload.enable_bars,
            stream == "dom" and status_payload.enable_dom,
            stream == "ticker" and status_payload.enable_ticker,
            stream == "latest_price" and status_payload.enable_latest_price,
        )
        for stream in streams
    )


def _filter_status_payload(
    status_payload: "SubscriptionStatus",
    *,
    owner_ids: set[str],
    streams: set[str],
    fields: set[str],
) -> "SubscriptionStatus":
    include_subscribers = not fields or "subscribers" in fields
    include_diagnostics = not fields or "diagnostics" in fields

    def _subscriber_allowed(item: Any, stream: str) -> bool:
        if streams and stream not in streams:
            return False
        if not owner_ids:
            return True
        if isinstance(item, Mapping):
            owner_id = item.get("owner_id")
        else:
            owner_id = getattr(item, "owner_id", None)
        normalized_owner = str(owner_id or "").strip()
        if normalized_owner in owner_ids:
            return True
        # During rolling upgrades older subscription snapshots may still carry
        # the composed attachment token (owner::stream::source), while callers
        # filter by the logical owner. Treat both representations identically.
        return normalized_owner.split("::", 1)[0] in owner_ids

    if not include_subscribers:
        status_payload.subscribers = []
        status_payload.dom_subscribers = []
        status_payload.ticker_subscribers = []
        status_payload.latest_price_subscribers = []
        status_payload.bar_subscribers = []
    else:
        status_payload.dom_subscribers = [
            item for item in status_payload.dom_subscribers if _subscriber_allowed(item, "dom")
        ]
        status_payload.ticker_subscribers = [
            item for item in status_payload.ticker_subscribers if _subscriber_allowed(item, "ticker")
        ]
        status_payload.latest_price_subscribers = [
            item
            for item in status_payload.latest_price_subscribers
            if _subscriber_allowed(item, "latest_price")
        ]
        status_payload.bar_subscribers = [
            item for item in status_payload.bar_subscribers if _subscriber_allowed(item, "bars")
        ]
        status_payload.subscribers = [
            *status_payload.dom_subscribers,
            *status_payload.ticker_subscribers,
            *status_payload.latest_price_subscribers,
            *status_payload.bar_subscribers,
        ]
    if not include_diagnostics:
        status_payload.stream_diagnostics = {}
    return status_payload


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
    enable_dom: bool | None = None
    enable_ticker: bool | None = None
    enable_latest_price: bool | None = None
    enable_bars: bool | None = None
    depth_rows: int | None = Field(None, ge=1)
    dom_channel: str | None = None
    ticker_channel: str | None = None
    latest_price_channel: str | None = None
    bar_channel: str | None = None
    dom_throttle_seconds: float | None = Field(None, ge=0)
    ticker_throttle_seconds: float | None = Field(None, ge=0)
    bar_throttle_seconds: float | None = Field(None, ge=0)
    ticker_snapshot: bool = False
    bar_size: str | None = None
    bar_timeframe: str | None = Field(
        None, description="Bar timeframe (e.g. bar_1m)"
    )
    bar_duration: str | None = None
    bar_what_to_show: str | None = None
    bar_use_rth: bool | None = None
    keep_up_to_date: bool = True
    auto_restart: bool | None = None
    restart_delay_seconds: float | None = Field(None, ge=0)
    force_restart: bool = False
    metadata: dict[str, Any] | None = None
    contract: dict[str, Any] | None = None
    streams: Any = None
    bar_interval: str | None = Field(
        None, description="Legacy alias of bar_timeframe"
    )
    source: str | None = Field(
        None,
        description="Logical source identifier folded into metadata for downstream tracking",
    )
    @model_validator(mode="before")
    @classmethod
    def _apply_legacy_stream_flags(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        payload = dict(data)
        streams = payload.get("streams")
        stream_keys: set[str] = set()
        if isinstance(streams, str):
            stream_keys.add(streams.strip().lower())
        elif isinstance(streams, Mapping):
            for raw_key, raw_value in streams.items():
                key = str(raw_key).strip().lower()
                if not key:
                    continue
                if isinstance(raw_value, Mapping):
                    enabled = raw_value.get("enabled")
                    if enabled is False:
                        continue
                elif raw_value is False:
                    continue
                stream_keys.add(key)
        elif isinstance(streams, Sequence) and not isinstance(
            streams, (str, bytes, bytearray)
        ):
            for entry in streams:
                if isinstance(entry, str):
                    stream_keys.add(entry.strip().lower())
                elif isinstance(entry, Mapping):
                    key = str(entry.get("stream") or entry.get("name") or "").strip().lower()
                    if key:
                        stream_keys.add(key)

        if payload.get("enable_dom") is None and "dom" in stream_keys:
            payload["enable_dom"] = True
        if payload.get("enable_ticker") is None and "ticker" in stream_keys:
            payload["enable_ticker"] = True
        if payload.get("enable_latest_price") is None and "latest_price" in stream_keys:
            payload["enable_latest_price"] = True
        if payload.get("enable_bars") is None and (
            "bar" in stream_keys or "bars" in stream_keys
        ):
            payload["enable_bars"] = True

        if payload.get("bar_timeframe") in (None, "") and payload.get("bar_interval"):
            payload["bar_timeframe"] = payload["bar_interval"]
        return payload

    def resolve_owner_context(self) -> tuple[str | None, str | None, dict[str, Any] | None]:
        """Return normalized owner/source metadata for downstream calls."""

        return _resolve_owner_context(self.owner_id, self.source, self.metadata)

    @model_validator(mode="after")
    def _ensure_owner_and_source(self) -> "SubscriptionRequest":
        enable_flags = (
            bool(self.enable_dom),
            bool(self.enable_ticker),
            bool(self.enable_latest_price),
            bool(self.enable_bars),
        )
        if any(enable_flags):
            owner_token = (self.owner_id or "").strip().lower()
            source_token = (self.source or "").strip().lower()
            if owner_token.startswith("spec-deployment-") and (not source_token or source_token.startswith("spec-deployment-")):
                raise ValueError("Strategy subscriptions must provide a meaningful source (e.g., strategy name)")
        if bool(self.enable_bars) and not str(self.bar_timeframe or "").strip():
            raise ValueError("bar_timeframe is required when enable_bars=True")
        return self


class SubscriptionSubscriber(BaseModel):
    owner_id: str = Field(..., description="Logical owner identifier")
    source: str | None = Field(None, description="Resolved subscriber source identifier")
    name: str | None = Field(None, description="Subscriber display name")
    timeframe: str | None = Field(
        None, description="Subscribed timeframe (bars stream only)"
    )
    subscribed_at: str | None = Field(None, description="Initial subscription timestamp (UTC)")
    pushed_at: str | None = Field(None, description="Last downstream push timestamp (UTC)")


class SubscriptionStatus(BaseModel):
    """Public representation of an active subscription."""

    subscription_id: str | None = Field(None, description="Unique subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    sec_type: str | None = Field(None, description="Adapter-qualified asset/security type")
    exchange: str | None = Field(None, description="Adapter-qualified venue")
    currency: str | None = Field(None, description="Qualified quote currency")
    local_symbol: str | None = Field(None, description="Adapter-native instrument symbol")
    symbol_metadata: dict[str, Any] | None = Field(
        None,
        description="Qualified contract identity and adapter target metadata",
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Subscription metadata supplied by the owning service"
    )
    timeframe: str | None = Field(
        None, description="Primary timeframe associated with the bar stream"
    )
    enable_dom: bool = Field(False, description="Whether DOM streaming is enabled")
    enable_ticker: bool = Field(False, description="Whether ticker streaming is enabled")
    enable_latest_price: bool = Field(
        False, description="Whether latest price streaming is enabled"
    )
    enable_bars: bool = Field(False, description="Whether bar streaming is enabled")
    status: str | None = Field(None, description="Provisioning status for the most recent request")
    subscribers: list[SubscriptionSubscriber] = Field(
        default_factory=list,
        description="Aggregated unique subscribers across all streams",
    )
    dom_subscribers: list[SubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the DOM stream",
    )
    ticker_subscribers: list[SubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the ticker stream",
    )
    latest_price_subscribers: list[SubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the latest price stream",
    )
    bar_subscribers: list[SubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the bar stream",
    )
    confirmed_conditional_close: dict[str, Any] | None = Field(
        None, description="Native active final-close stream capability (not an execution grant)",
    )
    stream_diagnostics: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Per-stream runtime diagnostics and auto-recovery state",
    )
    historical_bars: list[dict[str, Any]] | None = Field(
        default=None,
        description="Historical bar snapshots associated with the subscription",
    )


_STREAM_KEYS = ("dom", "ticker", "latest_price", "bars")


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


def _compose_owner_token(owner_id: str | None, source: str | None, stream: str) -> str:
    owner_component = _normalise_string(owner_id) or "__default__"
    source_component = _normalise_string(source) or "default"
    return f"{owner_component}::{stream}::{source_component}"


def _parse_owner_token(token: str | None) -> tuple[str | None, str | None, str | None]:
    if not token:
        return None, None, None
    parts = token.split("::", 2)
    if len(parts) == 3:
        owner_part, stream_part, source_part = parts
        return (
            _normalise_string(owner_part),
            _normalise_string(stream_part),
            _normalise_string(source_part),
        )
    return _normalise_string(token), None, None


def _resolve_owner_context(
    owner_id: str | None,
    source: str | None,
    metadata: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    merged: dict[str, Any] = {}
    if isinstance(metadata, Mapping):
        merged.update(dict(metadata))

    owner_value = _normalise_string(owner_id)
    if owner_value:
        merged.setdefault("owner_id", owner_value)

    metadata_source = _normalise_string(merged.get("source"))
    source_value = _normalise_string(source) or metadata_source
    if source_value:
        merged["source"] = source_value
    else:
        merged.pop("source", None)

    return owner_value, source_value, merged or None


def _extract_true_streams(
    enable_dom: bool | None,
    enable_ticker: bool | None,
    enable_latest_price: bool | None,
    enable_bars: bool | None,
) -> list[str]:
    streams: list[str] = []
    if enable_dom is True:
        streams.append("dom")
    if enable_ticker is True:
        streams.append("ticker")
    if enable_latest_price is True:
        streams.append("latest_price")
    if enable_bars is True:
        streams.append("bars")
    return streams


def _is_bar_subscription_id(value: str | None) -> bool:
    token = (value or "").strip().lower()
    return "|bar_" in token or "|bar" in token


def _extract_false_streams(
    enable_dom: bool | None,
    enable_ticker: bool | None,
    enable_latest_price: bool | None,
    enable_bars: bool | None,
) -> list[str]:
    streams: list[str] = []
    if enable_dom is False:
        streams.append("dom")
    if enable_ticker is False:
        streams.append("ticker")
    if enable_latest_price is False:
        streams.append("latest_price")
    if enable_bars is False:
        streams.append("bars")
    return streams


def _raise_realtime_unavailable_http(exc: RealTimeDataUnavailableError) -> None:
    detail: dict[str, Any] = {"message": str(exc)}
    if exc.reason:
        detail["reason"] = exc.reason
    status_code = (
        status.HTTP_409_CONFLICT
        if exc.reason in {"dom_not_supported", "ib_dom_unsupported"}
        else status.HTTP_503_SERVICE_UNAVAILABLE
    )
    raise HTTPException(
        status_code,
        detail=detail,
    ) from exc


def _extract_snapshot_subscribers(
    snapshot: ActiveSubscriptionSnapshot,
) -> tuple[dict[str, list[SubscriptionSubscriber]], list[SubscriptionSubscriber]]:
    streams = snapshot.streams or {}
    result: dict[str, list[SubscriptionSubscriber]] = {key: [] for key in _STREAM_KEYS}
    aggregated: list[SubscriptionSubscriber] = []
    aggregated_seen: set[tuple[str, str]] = set()
    for stream_key in _STREAM_KEYS:
        stream_payload = streams.get(stream_key)
        if not isinstance(stream_payload, Mapping):
            continue
        subscribers_payload = stream_payload.get("subscribers")
        if not isinstance(subscribers_payload, Iterable):
            continue
        seen: set[tuple[str, str | None]] = set()
        for entry in subscribers_payload:
            if not isinstance(entry, Mapping):
                continue
            owner_token = _normalise_string(entry.get("owner_id"))
            owner_part, stream_part, source_part = _parse_owner_token(owner_token)
            if stream_part and stream_part != stream_key:
                continue
            metadata_mapping = entry.get("metadata")
            metadata = metadata_mapping if isinstance(metadata_mapping, Mapping) else {}
            resolved_owner = owner_part or _normalise_string(metadata.get("owner_id"))
            if not resolved_owner:
                continue
            entry_source = _normalise_string(entry.get("source"))
            metadata_source = _normalise_string(metadata.get("source"))
            source_token = _normalise_string(source_part)
            resolved_source: str | None = None
            if source_token and source_token != "default":
                resolved_source = source_token
            if not resolved_source and entry_source:
                resolved_source = entry_source
            if not resolved_source and metadata_source:
                resolved_source = metadata_source
            if not resolved_source:
                attachments_payload = entry.get("attachments")
                if isinstance(attachments_payload, Iterable):
                    for attachment in attachments_payload:
                        if not isinstance(attachment, Mapping):
                            continue
                        attachment_source = _normalise_string(attachment.get("source"))
                        if attachment_source:
                            resolved_source = attachment_source
                            break
            key = (resolved_owner, resolved_source)
            if key in seen:
                continue
            seen.add(key)
            name_value: str | None = None
            name_candidate = _normalise_string(entry.get("name"))
            if name_candidate:
                name_value = name_candidate
            elif isinstance(metadata, Mapping):
                for hint_key in ("name", "display_name", "owner_name"):
                    hint = _normalise_string(metadata.get(hint_key))
                    if hint:
                        name_value = hint
                        break
                if not name_value:
                    name_value = _normalise_string(metadata.get("source"))

            subscribed_at_value: str | None = None
            pushed_at_value: str | None = None
            attachments_payload = entry.get("attachments")
            if isinstance(attachments_payload, Iterable):
                for attachment in attachments_payload:
                    if not isinstance(attachment, Mapping):
                        continue
                    subscribed_candidate = _to_iso_timestamp(attachment.get("subscribed_at"))
                    pushed_candidate = _to_iso_timestamp(attachment.get("pushed_at"))
                    if subscribed_candidate and (
                        subscribed_at_value is None or subscribed_candidate > subscribed_at_value
                    ):
                        subscribed_at_value = subscribed_candidate
                    if pushed_candidate and (
                        pushed_at_value is None or pushed_candidate > pushed_at_value
                    ):
                        pushed_at_value = pushed_candidate

            # 仅过滤空来源，允许 source==owner_id 的来源通过（例如账户服务）

            subscriber = SubscriptionSubscriber(
                owner_id=resolved_owner,
                source=resolved_source,
                name=name_value,
                subscribed_at=subscribed_at_value,
                pushed_at=pushed_at_value,
            )
            # 若附件缺失，尝试使用条目自身时间字段
            if not subscriber.subscribed_at:
                subscriber.subscribed_at = _to_iso_timestamp(entry.get("subscribed_at"))
            if not subscriber.pushed_at:
                subscriber.pushed_at = _to_iso_timestamp(entry.get("pushed_at"))
            if stream_key == "bars" and not subscriber.timeframe:
                subscriber.timeframe = _normalise_string(entry.get("timeframe"))
                if not subscriber.timeframe and isinstance(metadata, Mapping):
                    subscriber.timeframe = _normalise_string(
                        metadata.get("timeframe") or metadata.get("bar_timeframe")
                    )
                if not subscriber.timeframe and isinstance(attachments_payload, Iterable):
                    for attachment in attachments_payload:
                        if not isinstance(attachment, Mapping):
                            continue
                        subscriber.timeframe = _normalise_string(
                            attachment.get("timeframe") or attachment.get("bar_timeframe")
                        )
                        if subscriber.timeframe:
                            break
                        attachment_metadata = attachment.get("metadata")
                        if isinstance(attachment_metadata, Mapping):
                            subscriber.timeframe = _normalise_string(
                                attachment_metadata.get("timeframe")
                                or attachment_metadata.get("bar_timeframe")
                            )
                            if subscriber.timeframe:
                                break
            result[stream_key].append(subscriber)
            if key not in aggregated_seen:
                aggregated_seen.add(key)
                aggregated.append(subscriber)
        result[stream_key].sort(key=lambda item: (item.source, item.owner_id))
    aggregated.sort(key=lambda item: (item.source, item.owner_id))
    return result, aggregated


def _snapshot_to_status(
    snapshot: ActiveSubscriptionSnapshot,
    *,
    historical_bars: list[Mapping[str, Any]] | None = None,
) -> SubscriptionStatus:
    config = snapshot.config
    subscriber_map, aggregated = _extract_snapshot_subscribers(snapshot)
    timeframe = _normalise_string(
        getattr(config, "bar_timeframe", None) or getattr(config, "timeframe", None)
    )
    if timeframe is None:
        for subscriber in subscriber_map.get("bars", []):
            if subscriber.timeframe:
                timeframe = subscriber.timeframe
                break
    contract = getattr(config, "contract", None)
    local_symbol = _normalise_string(
        getattr(contract, "localSymbol", None) or getattr(config, "local_symbol", None)
    )
    contract_id = getattr(contract, "conId", None) if contract is not None else None
    if contract_id in (0, "0", ""):
        contract_id = None
    config_metadata = dict(config.metadata) if isinstance(config.metadata, Mapping) else {}
    configured_identity = config_metadata.get("contractIdentity")
    contract_identity = (
        dict(configured_identity) if isinstance(configured_identity, Mapping) else {}
    )
    contract_identity.update(contract_descriptor(contract) or {})
    for key, value in (
        ("symbol", getattr(contract, "symbol", None) or contract_identity.get("symbol") or config.symbol),
        ("secType", config.sec_type),
        ("exchange", config.exchange),
        ("currency", config.currency),
        ("localSymbol", local_symbol),
        ("contractId", contract_id),
        ("adapterId", config_metadata.get("adapterId")),
        ("assetClass", config_metadata.get("assetClass")),
        ("marketDataTargetId", config_metadata.get("marketDataTargetId")),
    ):
        # The contract descriptor is native identity. Generic subscription
        # defaults must not corrupt it during status/restore or lease refresh.
        if contract_identity.get(key) in (None, "") and value not in (None, ""):
            contract_identity[key] = value
    return SubscriptionStatus(
        subscription_id=config.subscription_id,
        symbol=config.symbol,
        sec_type=contract_identity.get("secType") or config.sec_type,
        exchange=contract_identity.get("exchange") or config.exchange,
        currency=contract_identity.get("currency") or config.currency,
        local_symbol=contract_identity.get("localSymbol") or local_symbol,
        symbol_metadata=contract_identity or None,
        metadata=config_metadata or None,
        timeframe=timeframe,
        enable_dom=bool(getattr(config, "enable_dom", False)),
        enable_ticker=bool(getattr(config, "enable_ticker", False)),
        enable_latest_price=bool(getattr(config, "enable_latest_price", False)),
        enable_bars=bool(getattr(config, "enable_bars", False)),
        subscribers=aggregated,
        dom_subscribers=subscriber_map.get("dom", []),
        ticker_subscribers=subscriber_map.get("ticker", []),
        latest_price_subscribers=subscriber_map.get("latest_price", []),
        bar_subscribers=subscriber_map.get("bars", []),
        confirmed_conditional_close=getattr(snapshot, "confirmed_conditional_close", None),
        stream_diagnostics={
            stream_key: dict(stream_payload.get("diagnostics", {}))
            for stream_key, stream_payload in (snapshot.streams or {}).items()
            if isinstance(stream_payload, Mapping)
            and isinstance(stream_payload.get("diagnostics"), Mapping)
        },
        historical_bars=(
            [dict(item) for item in historical_bars if isinstance(item, Mapping)]
            if historical_bars
            else None
        ),
    )


async def _locate_snapshot(
    service: MarketDataService,
    *,
    subscription_id: str | None = None,
    symbol: str | None = None,
) -> ActiveSubscriptionSnapshot | None:
    snapshots = await service.list_active()
    if subscription_id:
        for snapshot in snapshots:
            config = snapshot.config
            if config.subscription_id == subscription_id:
                return snapshot
        if symbol is None:
            return None
    for snapshot in snapshots:
        config = snapshot.config
        if symbol and config.symbol == symbol:
            return snapshot
    return None


async def _fetch_subscription_status(
    service: MarketDataService,
    *,
    subscription_id: str,
    symbol: str,
    include_historical: bool = True,
) -> SubscriptionStatus:
    snapshot = await _locate_snapshot(
        service, subscription_id=subscription_id, symbol=symbol
    )
    if snapshot is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Subscription not found after provisioning",
        )
    historical_bars = (
        await service.get_historical_bars(snapshot.config.subscription_id)
        if (
            include_historical
            and snapshot.config.enable_bars
            and snapshot.config.subscription_id
        )
        else None
    )
    return _snapshot_to_status(snapshot, historical_bars=historical_bars)


def _normalise_subscription_coordinates(
    symbol: str,
    sec_type: str | None,
    exchange: str | None,
    *,
    payload_metadata: Mapping[str, Any] | None,
    service: MarketDataService,
) -> tuple[str, str, str | None]:
    symbol_key = symbol.strip().upper()
    metadata = dict(payload_metadata) if isinstance(payload_metadata, Mapping) else {}
    params = ContractParams(symbol=symbol_key, sec_type=sec_type, exchange=exchange, metadata=metadata)
    try:
        result = service._contract_factory.build(params)  # type: ignore[attr-defined]
        return symbol_key, result.sec_type, result.exchange
    except Exception:
        sec = (sec_type or "STK").upper()
        ex = exchange.upper() if isinstance(exchange, str) else None
        return symbol_key, sec, ex


def _build_stream_config(
    stream: str,
    *,
    symbol: str,
    sec_type: str,
    exchange: str | None,
    payload: SubscriptionRequest,
    metadata: Mapping[str, Any] | None,
) -> MarketDataSubscription:
    return MarketDataSubscription(
        symbol=symbol,
        sec_type=sec_type,
        exchange=exchange,
        currency=payload.currency,
        local_symbol=payload.local_symbol,
        enable_dom=stream == "dom",
        enable_ticker=stream == "ticker",
        enable_latest_price=stream == "latest_price",
        enable_bars=stream == "bars",
        depth_rows=payload.depth_rows,
        dom_channel=payload.dom_channel,
        ticker_channel=payload.ticker_channel,
        latest_price_channel=payload.latest_price_channel,
        bar_channel=payload.bar_channel,
        dom_throttle_seconds=payload.dom_throttle_seconds,
        ticker_throttle_seconds=payload.ticker_throttle_seconds,
        bar_throttle_seconds=payload.bar_throttle_seconds,
        ticker_snapshot=payload.ticker_snapshot,
        bar_size=payload.bar_size,
        bar_timeframe=payload.bar_timeframe,
        bar_duration=payload.bar_duration,
        bar_what_to_show=payload.bar_what_to_show,
        bar_use_rth=payload.bar_use_rth,
        keep_up_to_date=payload.keep_up_to_date,
        auto_restart=payload.auto_restart,
        restart_delay_seconds=payload.restart_delay_seconds,
        metadata=dict(metadata) if isinstance(metadata, Mapping) else None,
        contract=payload.contract,
    )


class SubscriptionStopRequest(BaseModel):
    subscription_id: str | None = Field(None, min_length=1)
    symbol: str = Field(..., min_length=1)
    bar_timeframe: str | None = Field(
        None, description="Bar timeframe (e.g. bar_1m) used to disambiguate bar stop requests"
    )
    sec_type: str | None = Field(None, description="Security type override")
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    owner_id: str = Field(..., min_length=1)
    source: str = Field(..., min_length=1)
    enable_dom: bool | None = None
    enable_ticker: bool | None = None
    enable_latest_price: bool | None = None
    enable_bars: bool | None = None
    streams: Any = None

    @model_validator(mode="before")
    @classmethod
    def _apply_legacy_disable_flags(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        streams = payload.get("streams")
        stream_keys: set[str] = set()
        if isinstance(streams, str):
            stream_keys.add(streams.strip().lower())
        elif isinstance(streams, Mapping):
            for raw_key in streams.keys():
                key = str(raw_key).strip().lower()
                if key:
                    stream_keys.add(key)
        elif isinstance(streams, Sequence) and not isinstance(
            streams, (str, bytes, bytearray)
        ):
            for entry in streams:
                if isinstance(entry, str):
                    stream_keys.add(entry.strip().lower())
                elif isinstance(entry, Mapping):
                    key = str(entry.get("stream") or entry.get("name") or "").strip().lower()
                    if key:
                        stream_keys.add(key)

        if payload.get("enable_dom") is None and "dom" in stream_keys:
            payload["enable_dom"] = False
        if payload.get("enable_ticker") is None and "ticker" in stream_keys:
            payload["enable_ticker"] = False
        if payload.get("enable_latest_price") is None and "latest_price" in stream_keys:
            payload["enable_latest_price"] = False
        if payload.get("enable_bars") is None and (
            "bar" in stream_keys or "bars" in stream_keys
        ):
            payload["enable_bars"] = False
        return payload

    @model_validator(mode="after")
    def _ensure_stream_flags(self) -> "SubscriptionStopRequest":
        if not any(
            flag is False
            for flag in (
                self.enable_dom,
                self.enable_ticker,
                self.enable_latest_price,
                self.enable_bars,
            )
        ):
            raise ValueError(
                "At least one enable_* flag must be set to False to stop a subscription"
            )
        return self


@router.post("/subscription/resubscribe")
async def resubscribe_subscriptions(
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    before = await service.list_active()
    active = len(before)
    await service.resubscribe_all()
    _invalidate_subscription_list_cache()
    after = await service.list_active()
    restarted = len(after)
    status_text = "skipped" if active == 0 else "complete"
    return {"active": active, "restarted": restarted, "status": status_text}


@router.post("/subscription/start", response_model=SubscriptionStatus)
async def start_subscription(
    payload: SubscriptionRequest,
    service: MarketDataService = Depends(_get_service),
) -> SubscriptionStatus:
    requested_streams = _extract_true_streams(
        payload.enable_dom,
        payload.enable_ticker,
        payload.enable_latest_price,
        payload.enable_bars,
    )
    if not requested_streams:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="At least one enable_* flag must be true to start a subscription",
        )

    try:
        owner_id, source, metadata = payload.resolve_owner_context()
        symbol_key, sec_type_value, exchange_value = _normalise_subscription_coordinates(
            payload.symbol,
            payload.sec_type,
            payload.exchange,
            payload_metadata=metadata,
            service=service,
        )
        subscription_id_hint = payload.subscription_id
        requested_subscription_id_hint = subscription_id_hint
        last_result: SubscriptionUpsertResult | None = None

        for index, stream in enumerate(requested_streams):
            try:
                config = _build_stream_config(
                    stream,
                    symbol=symbol_key,
                    sec_type=sec_type_value,
                    exchange=exchange_value,
                    payload=payload,
                    metadata=metadata,
                )
            except ValueError as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(exc),
                ) from exc
            owner_token = _compose_owner_token(owner_id, source, stream)
            replace_subscription_id = subscription_id_hint if index == 0 else None
            if stream == "bars" and _is_bar_subscription_id(requested_subscription_id_hint):
                replace_subscription_id = requested_subscription_id_hint
            elif stream != "bars" and _is_bar_subscription_id(replace_subscription_id):
                replace_subscription_id = None
            try:
                try:
                    last_result = await service.upsert_subscription(
                        config,
                        replace_subscription_id=replace_subscription_id,
                        owner_id=owner_token,
                        force_restart=payload.force_restart,
                    )
                except TypeError:
                    last_result = await service.upsert_subscription(
                        config,
                        replace_subscription_id=replace_subscription_id,
                        owner_id=owner_token,
                    )
            except ContractQualificationServiceUnavailableError as exc:
                LOGGER.warning(
                    "Failed to start subscription because contract qualification service is unavailable: %s",
                    exc,
                    extra={
                        "subscription_id": payload.subscription_id,
                        "symbol": symbol_key,
                        "sec_type": sec_type_value,
                        "exchange": exchange_value,
                        "currency": payload.currency,
                        "local_symbol": payload.local_symbol,
                        "owner_id": payload.owner_id,
                        "source": payload.source,
                        "stream": stream,
                    },
                )
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc), headers={"Retry-After": "5"}
                ) from exc
            except ContractQualificationError as exc:
                LOGGER.warning(
                    "Failed to start subscription due to contract qualification error: %s",
                    exc,
                    extra={
                        "subscription_id": payload.subscription_id,
                        "symbol": symbol_key,
                        "sec_type": sec_type_value,
                        "exchange": exchange_value,
                        "currency": payload.currency,
                        "local_symbol": payload.local_symbol,
                        "owner_id": payload.owner_id,
                        "source": payload.source,
                        "stream": stream,
                    },
                )
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
                ) from exc
            except BrokerCapabilityError as exc:
                LOGGER.warning(
                    "Subscription is unsupported by the active broker adapter: %s",
                    exc,
                    extra={
                        "subscription_id": payload.subscription_id,
                        "symbol": symbol_key,
                        "sec_type": sec_type_value,
                        "owner_id": payload.owner_id,
                        "source": payload.source,
                        "stream": stream,
                        "broker_error_code": getattr(exc, "code", None),
                    },
                )
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail={
                        "message": str(exc),
                        "code": getattr(exc, "code", "unsupported_broker_capability"),
                    },
                ) from exc
            except (MarketDataServiceError, RealTimeDataUnavailableError) as exc:
                LOGGER.warning(
                    "Failed to start subscription due to market data service error: %s",
                    exc,
                    extra={
                        "subscription_id": payload.subscription_id,
                        "symbol": symbol_key,
                        "sec_type": sec_type_value,
                        "exchange": exchange_value,
                        "currency": payload.currency,
                        "local_symbol": payload.local_symbol,
                        "owner_id": payload.owner_id,
                        "source": payload.source,
                        "stream": stream,
                    },
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=str(exc) or "Market data service temporarily unavailable",
                ) from exc
            if last_result is not None:
                if not (
                    stream != "bars"
                    and _is_bar_subscription_id(requested_subscription_id_hint)
                ):
                    subscription_id_hint = last_result.subscription_id

        if last_result is None:
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Subscription request did not create any streams",
            )

        # A cached empty filtered snapshot must not survive creation/restart;
        # Strategy Spec would otherwise report an existing shared stream as
        # missing for the full diagnostics cache TTL.
        _invalidate_subscription_list_cache()

        status_payload = await _fetch_subscription_status(
            service,
            subscription_id=last_result.subscription_id,
            symbol=symbol_key,
            include_historical=False,
        )
        status_payload.status = last_result.status
        return status_payload
    except asyncio.CancelledError as exc:
        LOGGER.warning(
            "Subscription start cancelled for %s (%s)",
            payload.symbol,
            payload.subscription_id or "no-subscription-id",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Subscription start interrupted, please retry",
        ) from exc
    except HTTPException:
        raise
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:
        LOGGER.exception(
            "Unexpected base exception while starting subscription for %s",
            payload.symbol,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service temporarily unavailable",
        ) from exc


@router.post(
    "/subscription/stop",
    response_model=SubscriptionStatus,
    status_code=status.HTTP_202_ACCEPTED,
)
async def stop_subscription(
    payload: SubscriptionStopRequest,
    service: MarketDataService = Depends(_get_service),
) -> SubscriptionStatus:
    disabled_streams = _extract_false_streams(
        payload.enable_dom,
        payload.enable_ticker,
        payload.enable_latest_price,
        payload.enable_bars,
    )
    if not disabled_streams:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="At least one enable_* flag must be set to False to stop a subscription",
        )

    subscription_id = payload.subscription_id
    resolved_config: MarketDataSubscription | None = None
    symbol_key: str | None = None
    sec_type_value: str | None = None
    exchange_value: str | None = None
    symbol_value: str | None = None

    if payload.symbol:
        symbol_key, sec_type_value, exchange_value = _normalise_subscription_coordinates(
            payload.symbol,
            payload.sec_type,
            payload.exchange,
            payload_metadata=None,
            service=service,
        )
        symbol_value = symbol_key

    if subscription_id is None:
        if symbol_key is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="symbol must be provided when subscription_id is omitted",
            )
        try:
            resolved_config = await service.resolve_active_subscription(
                symbol_key,
                timeframe=payload.bar_timeframe,
                sec_type=sec_type_value,
                exchange=exchange_value,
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
                    "source": payload.source,
                    "symbol": symbol_key,
                    "sec_type": sec_type_value,
                    "exchange": exchange_value,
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
                    "source": payload.source,
                    "symbol": symbol_key,
                    "sec_type": sec_type_value,
                    "exchange": exchange_value,
                    "currency": payload.currency,
                    "local_symbol": payload.local_symbol,
                },
            )
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        subscription_id = resolved_config.subscription_id
        symbol_key = resolved_config.symbol
        sec_type_value = resolved_config.sec_type
        exchange_value = resolved_config.exchange
        symbol_value = resolved_config.symbol

    assert subscription_id is not None  # for mypy
    try:
        removed_any = False
        last_not_found: SubscriptionNotFoundError | None = None
        for stream in disabled_streams:
            owner_token = _compose_owner_token(payload.owner_id, payload.source, stream)
            try:
                await service.remove_subscription(
                    subscription_id,
                    owner_id=owner_token,
                    timeframe=payload.bar_timeframe,
                    streams=(stream,),
                    source=payload.source,
                )
                removed_any = True
            except SubscriptionNotFoundError as exc:
                last_not_found = exc
        if not removed_any and last_not_found is not None:
            raise last_not_found
        if removed_any:
            _invalidate_subscription_list_cache()
    except SubscriptionNotFoundError as exc:
        error_context = {
            "subscription_id": subscription_id,
            "owner_id": payload.owner_id,
            "source": payload.source,
            "symbol": symbol_key,
            "sec_type": sec_type_value,
            "exchange": exchange_value,
            "currency": payload.currency,
            "local_symbol": payload.local_symbol,
            "streams": disabled_streams,
        }
        LOGGER.info(
            "Failed to stop subscription: %s (context=%s)",
            exc,
            error_context,
        )
        fallback_symbol = (
            symbol_value
            or (resolved_config.symbol if resolved_config else None)
            or subscription_id
        )
        return SubscriptionStatus(
            subscription_id=subscription_id,
            symbol=fallback_symbol,
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=False,
            enable_bars=False,
            subscribers=[],
            dom_subscribers=[],
            ticker_subscribers=[],
            latest_price_subscribers=[],
            bar_subscribers=[],
            status="stopped",
        )

    snapshot = await _locate_snapshot(
        service, subscription_id=subscription_id, symbol=symbol_key
    )
    if snapshot is None:
        fallback_symbol = (
            symbol_value
            or (resolved_config.symbol if resolved_config else None)
            or subscription_id
        )
        return SubscriptionStatus(
            subscription_id=subscription_id,
            symbol=fallback_symbol,
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=False,
            enable_bars=False,
            subscribers=[],
            dom_subscribers=[],
            ticker_subscribers=[],
            latest_price_subscribers=[],
            bar_subscribers=[],
            status="stopped",
        )
    historical_bars = (
        await service.get_historical_bars(snapshot.config.subscription_id)
        if snapshot.config.enable_bars and snapshot.config.subscription_id
        else None
    )
    status_payload = _snapshot_to_status(snapshot, historical_bars=historical_bars)
    status_payload.status = "updated"
    return status_payload


@router.get("/subscription", response_model=list[SubscriptionStatus])
async def list_subscriptions(
    include_historical: bool = Query(
        False,
        description="Include cached historical bars for bar subscriptions.",
    ),
    subscription_id: list[str] | None = Query(
        None,
        description="Filter to one or more exact subscription identifiers. Repeat the parameter or pass comma-separated values.",
    ),
    symbol: list[str] | None = Query(
        None,
        description="Filter to one or more symbols. Repeat the parameter or pass comma-separated values.",
    ),
    stream: list[str] | None = Query(
        None,
        description="Filter or trim subscriber state to one or more streams: bars, ticker, latest_price, dom.",
    ),
    owner_id: list[str] | None = Query(
        None,
        description="Return only subscriber entries for the given owner ids.",
    ),
    fields: list[str] | None = Query(
        None,
        description="Optional response groups to include: subscribers, diagnostics. Omit for full payload.",
    ),
    cache_ttl_seconds: float = Query(
        0.0,
        ge=0.0,
        le=_SUBSCRIPTION_LIST_CACHE_MAX_TTL_SECONDS,
        description="Serve this filtered lightweight snapshot from an in-process TTL cache.",
    ),
    service: MarketDataService = Depends(_get_service),
) -> list[SubscriptionStatus]:
    subscription_ids = _split_query_tokens(subscription_id)
    symbols = [item.upper() for item in _split_query_tokens(symbol)]
    streams = _normalise_stream_filter(stream)
    owner_ids = set(_split_query_tokens(owner_id))
    field_set = {item.strip().lower() for item in _split_query_tokens(fields)}
    cache_key = (
        tuple(sorted(subscription_ids)),
        tuple(sorted(symbols)),
        tuple(sorted(streams)),
        tuple(sorted(owner_ids)),
        tuple(sorted(field_set)),
        bool(include_historical),
    )
    now_mono = monotonic()
    if cache_ttl_seconds > 0:
        cached = _subscription_list_cache.get(cache_key)
        if cached is not None and cached[0] > now_mono:
            return [SubscriptionStatus.model_validate(item) for item in cached[1]]
    snapshots = await service.list_active(
        subscription_ids=subscription_ids,
        symbols=symbols,
    )
    states: list[SubscriptionStatus] = []
    for snapshot in snapshots:
        historical_bars = (
            await service.get_historical_bars(snapshot.config.subscription_id)
            if (
                include_historical
                and snapshot.config.enable_bars
                and snapshot.config.subscription_id
            )
            else None
        )
        status_payload = _snapshot_to_status(snapshot, historical_bars=historical_bars)
        if not _subscription_matches_stream(status_payload, streams):
            continue
        states.append(
            _filter_status_payload(
                status_payload,
                owner_ids=owner_ids,
                streams=streams,
                fields=field_set,
            )
        )
    states.sort(key=lambda item: item.symbol)
    if cache_ttl_seconds > 0:
        ttl = min(
            _SUBSCRIPTION_LIST_CACHE_MAX_TTL_SECONDS,
            max(0.0, float(cache_ttl_seconds)),
        )
        _subscription_list_cache[cache_key] = (
            now_mono + ttl,
            [item.model_dump(mode="json", exclude_none=True) for item in states],
        )
    return states

@router.get("/bar/latest")
async def get_latest_bar(
    symbol: str | None = Query(None, min_length=1, description="Symbol identifier"),
    subscription_id: str | None = Query(
        None, min_length=1, description="Exact subscription identifier"
    ),
    sec_type: str | None = Query(None, description="Security type"),
    exchange: str | None = Query(None, description="Exchange"),
    currency: str | None = Query(None, description="Currency"),
    local_symbol: str | None = Query(None, description="Local symbol"),
    timeframe: str | None = Query(None, description="Bar timeframe selector"),
    force_refresh: bool = Query(
        False,
        description="Force refresh from the downstream provider within the request timeout",
    ),
    service: MarketDataService = Depends(_get_service),
    forming: Annotated[bool, Query(description="Read the current native forming bar from the active subscription")] = False,
) -> dict[str, Any]:
    subscription_id_value = (
        subscription_id.strip()
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    symbol_value, sec_type_value, exchange_value, currency_value, local_symbol_value = (
        _resolve_symbol_params(
        subscription_id=subscription_id_value,
        symbol=symbol,
        sec_type=sec_type,
        exchange=exchange,
        currency=currency,
        local_symbol=local_symbol,
    )
    )
    force_refresh_value = force_refresh is True

    async def _read_latest() -> Mapping[str, Any] | None:
        try:
            if forming:
                return await service.get_forming_bar(
                    symbol_value, subscription_id=subscription_id_value, timeframe=timeframe,
                    sec_type=sec_type_value, exchange=exchange_value, currency=currency_value,
                    local_symbol=local_symbol_value,
                )
            if subscription_id_value:
                latest = await service.get_latest_bar(
                    subscription_id_value,
                    force_refresh=force_refresh_value,
                )
            else:
                latest = await service.get_latest_bar_by_symbol(
                    symbol_value,
                    timeframe=timeframe,
                    sec_type=sec_type_value,
                    exchange=exchange_value,
                    currency=currency_value,
                    local_symbol=local_symbol_value,
                    ensure_snapshot=force_refresh_value,
                )
        except SymbolSubscriptionAmbiguousError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except RealTimeDataUnavailableError as exc:
            if subscription_id_value and exc.reason == "subscription_missing":
                try:
                    latest = await service.get_latest_bar_by_symbol(
                        symbol_value,
                        timeframe=timeframe,
                        sec_type=sec_type_value,
                        exchange=exchange_value,
                        currency=currency_value,
                        local_symbol=local_symbol_value,
                        ensure_snapshot=force_refresh_value,
                    )
                except RealTimeDataUnavailableError as fallback_exc:
                    _raise_realtime_unavailable_http(fallback_exc)
            else:
                _raise_realtime_unavailable_http(exc)
        return latest

    try:
        latest = await asyncio.wait_for(
            _read_latest(), timeout=_LATEST_BAR_READ_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Latest bar is not ready; retry while market data is loading",
        ) from exc
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No bar data available for symbol",
        )
    return dict(latest)


@router.get("/ticker/latest")
async def get_latest_ticker(
    symbol: str | None = Query(None, min_length=1, description="Symbol identifier"),
    subscription_id: str | None = Query(
        None, min_length=1, description="Exact subscription identifier"
    ),
    sec_type: str | None = Query(None, description="Security type"),
    exchange: str | None = Query(None, description="Exchange"),
    currency: str | None = Query(None, description="Currency"),
    local_symbol: str | None = Query(None, description="Local symbol"),
    snapshot: bool = Query(
        True,
        description="Request an IB snapshot when no cached ticker is available",
    ),
    include_session: bool = Query(False),
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    subscription_id_value = (
        subscription_id.strip()
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    symbol_value, sec_type_value, exchange_value, currency_value, local_symbol_value = (
        _resolve_symbol_params(
        subscription_id=subscription_id_value,
        symbol=symbol,
        sec_type=sec_type,
        exchange=exchange,
        currency=currency,
        local_symbol=local_symbol,
    )
    )
    try:
        if subscription_id_value:
            latest = await service.get_latest_ticker(
                subscription_id_value,
                force_refresh=snapshot,
                snapshot=snapshot,
            )
        else:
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
    except BrokerCapabilityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "code": exc.code},
        ) from exc
    except RealTimeDataUnavailableError as exc:
        if subscription_id_value and exc.reason == "subscription_missing":
            try:
                latest = await service.get_latest_ticker_by_symbol(
                    symbol_value,
                    sec_type=sec_type_value,
                    exchange=exchange_value,
                    currency=currency_value,
                    local_symbol=local_symbol_value,
                    ensure_snapshot=snapshot,
                    snapshot=snapshot,
                )
            except BrokerCapabilityError as fallback_exc:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail={"message": str(fallback_exc), "code": fallback_exc.code},
                ) from fallback_exc
            except RealTimeDataUnavailableError as fallback_exc:
                _raise_realtime_unavailable_http(fallback_exc)
        else:
            _raise_realtime_unavailable_http(exc)
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No ticker data available for symbol",
        )
    payload = dict(latest)
    if include_session is True:
        payload["market_session"] = await describe_chart_session(service, payload)
    return payload


@router.get("/price/latest")
async def get_latest_price(
    symbol: str | None = Query(None, min_length=1, description="Symbol identifier"),
    subscription_id: str | None = Query(
        None, min_length=1, description="Exact subscription identifier"
    ),
    sec_type: str | None = Query(None, description="Security type"),
    exchange: str | None = Query(None, description="Exchange"),
    currency: str | None = Query(None, description="Currency"),
    local_symbol: str | None = Query(None, description="Local symbol"),
    snapshot: bool = Query(
        True,
        description="Request a broker snapshot when no cached latest price is available",
    ),
    force_refresh: bool = Query(
        False,
        description="Actively request a fresh broker price instead of returning cached data.",
    ),
    include_identity: bool = Query(False, description="Include native latest-price subscription and contract identity"),
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    subscription_id_value = (
        subscription_id.strip()
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    symbol_value, sec_type_value, exchange_value, currency_value, local_symbol_value = (
        _resolve_symbol_params(
        subscription_id=subscription_id_value,
        symbol=symbol,
        sec_type=sec_type,
        exchange=exchange,
        currency=currency,
        local_symbol=local_symbol,
    )
    )
    try:
        if subscription_id_value and include_identity and not snapshot and not force_refresh:
            latest = await service.get_subscribed_latest_price(subscription_id_value)
        elif subscription_id_value:
            latest = await service.get_latest_price(
                subscription_id_value,
                force_refresh=force_refresh,
                snapshot=snapshot,
            )
            if latest is None and snapshot:
                latest = await service.get_latest_price(
                    subscription_id_value,
                    force_refresh=True,
                    snapshot=snapshot,
                )
        else:
            latest = await service.get_latest_price_by_symbol(
                symbol_value,
                sec_type=sec_type_value,
                exchange=exchange_value,
                currency=currency_value,
                local_symbol=local_symbol_value,
                ensure_snapshot=snapshot,
                snapshot=snapshot,
                force_refresh=force_refresh,
            )
    except SymbolSubscriptionAmbiguousError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ContractQualificationServiceUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ContractQualificationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except BrokerCapabilityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "code": exc.code},
        ) from exc
    except RealTimeDataUnavailableError as exc:
        if subscription_id_value and exc.reason == "subscription_missing":
            try:
                latest = await service.get_latest_price_by_symbol(
                    symbol_value,
                    sec_type=sec_type_value,
                    exchange=exchange_value,
                    currency=currency_value,
                    local_symbol=local_symbol_value,
                    ensure_snapshot=snapshot,
                    snapshot=snapshot,
                    force_refresh=force_refresh,
                )
            except ContractQualificationServiceUnavailableError as fallback_exc:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(fallback_exc)
                ) from fallback_exc
            except ContractQualificationError as fallback_exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(fallback_exc)
                ) from fallback_exc
            except BrokerCapabilityError as fallback_exc:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail={"message": str(fallback_exc), "code": fallback_exc.code},
                ) from fallback_exc
            except RealTimeDataUnavailableError as fallback_exc:
                _raise_realtime_unavailable_http(fallback_exc)
        else:
            _raise_realtime_unavailable_http(exc)
    if latest is not None and latest.get("reason") == "market_closed" and latest.get("price") is None:
        return {"price": None, "reason": "market_closed"}
    if latest is None or latest.get("price") is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No latest price data available for symbol",
        )
    payload = _latest_price_payload(latest)
    if include_identity:
        payload.update({key: latest[key] for key in (
            "subscription_id", "symbol", "contract_id", "local_symbol", "status",
        ) if latest.get(key) is not None})
    return payload


@router.get("/dom/latest")
async def get_latest_dom(
    symbol: str | None = Query(None, min_length=1, description="Symbol identifier"),
    subscription_id: str | None = Query(
        None, min_length=1, description="Exact subscription identifier"
    ),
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
    subscription_id_value = (
        subscription_id.strip()
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    symbol_value, sec_type_value, exchange_value, currency_value, local_symbol_value = (
        _resolve_symbol_params(
        subscription_id=subscription_id_value,
        symbol=symbol,
        sec_type=sec_type,
        exchange=exchange,
        currency=currency,
        local_symbol=local_symbol,
    )
    )
    try:
        if subscription_id_value:
            latest = await service.get_latest_dom(
                subscription_id_value,
                force_refresh=ensure_snapshot,
                depth_rows=depth_rows,
            )
        else:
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
        if subscription_id_value and exc.reason == "subscription_missing":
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
            except RealTimeDataUnavailableError as fallback_exc:
                _raise_realtime_unavailable_http(fallback_exc)
        else:
            _raise_realtime_unavailable_http(exc)
    except asyncio.CancelledError as exc:
        LOGGER.warning(
            "DOM latest lookup cancelled for symbol=%s",
            symbol_value,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="DOM snapshot request interrupted, please retry",
        ) from exc
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:
        LOGGER.exception(
            "Unexpected base exception during DOM lookup: symbol=%s",
            symbol_value,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service temporarily unavailable",
        ) from exc
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No DOM data available for symbol",
        )
    return dict(latest)
def _to_iso_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        ts = value if value.tzinfo else value.replace(tzinfo=UTC)
        return ts.astimezone(UTC).isoformat()
    if isinstance(value, (int, float)):
        seconds = float(value)
        if abs(seconds) > 1_000_000_000_000:
            seconds /= 1000.0
        return datetime.fromtimestamp(seconds, tz=UTC).isoformat()
    if isinstance(value, str):
        token = value.strip()
        return token or None
    return None
