"""Market data subscription coordination for WebSocket clients."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from http import HTTPStatus
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, MutableMapping, Sequence

from .market_data import (
    MarketDataServiceClient,
    MarketDataServiceError,
    MarketDataServiceResponseError,
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionStopResponse,
    MarketDataSubscriptionSubscriber,
    MarketDataSymbolState,
)
from ati_shared_sdk.common.market_data.timeframes import coerce_supported_bar_timeframe as _coerce_supported_bar_timeframe
from ati_shared_sdk.common.broker.contracts import INDEX_FUTURE_SYMBOLS

LOGGER = logging.getLogger(__name__)


def _subscription_local_symbol(symbol: str, local_symbol: str | None) -> str | None:
    # This coordinator accepts root symbols, not fixed-month selectors. A
    # resolved index-future local symbol is display data, not a request to pin
    # the old month across a reconnect or lease renewal.
    if symbol.strip().upper() in INDEX_FUTURE_SYMBOLS:
        return None
    return local_symbol


_RELEVANT_TOPICS = {
    "market.dom",
    "market.depth",
    "market.price.latest",
    "market.ticker",
    "market.bar",
    "market.indicators",
}

MARKET_SYMBOL_TOPICS = frozenset(_RELEVANT_TOPICS)

_TOPIC_FEATURE = {
    "market.dom": "dom",
    "market.depth": "dom",
    "market.price.latest": "latest_price",
    "market.ticker": "ticker",
    "market.bar": "bars",
    "market.indicators": "indicators",
}

_STREAM_STOP_FLAG = {
    "dom": "enable_dom",
    "ticker": "enable_ticker",
    "latest_price": "enable_latest_price",
    "bars": "enable_bars",
}


def _coerce_bar_timeframe(value: str | None) -> str | None:
    if value is None:
        return None
    return _coerce_supported_bar_timeframe(value)


def _set_price_usage(metadata, *, timeframe, dom, ticker, latest_price, bars):
    # Quote-only browser widgets are best-effort displays. The native service
    # applies this only to STK and only while every price owner is a display.
    metadata.pop('price_usage', None)
    if latest_price and timeframe is None and not (dom or ticker or bars):
        metadata['price_usage'] = 'display'

_DOM_THROTTLE_SECONDS = 0.1
_TICKER_THROTTLE_SECONDS = 0.25
_BAR_THROTTLE_SECONDS = 1.0

_VALID_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._/-]+$")


@dataclass(slots=True, frozen=True)
class ParsedTopic:
    """Representation of a client-provided topic identifier."""

    base: str
    symbol: str | None


def parse_market_topic(topic: str) -> ParsedTopic | None:
    """Return the base topic and optional symbol suffix for ``topic``."""

    if not isinstance(topic, str):
        return None
    candidate = topic.strip()
    if not candidate:
        return None
    base, sep, remainder = candidate.partition("-")
    if not base:
        return None
    symbol = remainder.strip() if sep else None
    if symbol == "":
        symbol = None
    return ParsedTopic(base=base, symbol=symbol)


def _extract_relevant_topic_map(topics: Iterable[str]) -> dict[str, str]:
    """Map original topic strings to their market data base topics."""

    mapping: dict[str, str] = {}
    for topic in topics:
        parsed = parse_market_topic(topic)
        if parsed is None:
            continue
        if parsed.base not in _RELEVANT_TOPICS:
            continue
        canonical = topic.strip()
        if not canonical:
            continue
        if canonical in mapping:
            continue
        mapping[canonical] = parsed.base
    return mapping


def _topic_stream_flags(topics: Iterable[str]) -> tuple[bool, bool, bool, bool]:
    """Resolve only streams explicitly needed by these client topics."""

    features = {
        _TOPIC_FEATURE[base] for base in _extract_relevant_topic_map(topics).values()
    }
    # EMA/RSI consume bars. Receiving the shared indicator channel does not
    # request DOM CVD; depth consumers must explicitly subscribe to DOM/depth.
    return (
        "dom" in features,
        "ticker" in features,
        "latest_price" in features,
        bool(features & {"bars", "indicators"}),
    )


def _normalise_stream_block(stream_key: str, block: Mapping[str, Any]) -> dict[str, Any]:
    request_id: int | None = None
    enabled: bool | None = None
    owner_count: int | None = None
    total_references: int | None = None
    subscribers: list[dict[str, Any]] = []

    request_raw = block.get("request_id")
    if isinstance(request_raw, int):
        request_id = request_raw
    enabled_candidate = block.get("enabled")
    if isinstance(enabled_candidate, bool):
        enabled = enabled_candidate
    owner_candidate = block.get("owner_count")
    if isinstance(owner_candidate, int):
        owner_count = owner_candidate
    total_candidate = block.get("total_references")
    if isinstance(total_candidate, int):
        total_references = total_candidate

    raw_subscribers = block.get("subscribers", [])
    if isinstance(raw_subscribers, Iterable):
        for entry in raw_subscribers:
            if not isinstance(entry, Mapping):
                continue
            owner_id = entry.get("owner_id")
            if not isinstance(owner_id, str) or not owner_id:
                continue
            metadata_obj = entry.get("metadata")
            metadata_payload = (
                dict(metadata_obj) if isinstance(metadata_obj, Mapping) else None
            )
            subscriber_payload: dict[str, Any] = {
                "owner_id": owner_id,
                "stream": stream_key,
            }
            source_obj = entry.get("source")
            if isinstance(source_obj, str) and source_obj.strip():
                subscriber_payload["source"] = source_obj.strip()
            if metadata_payload:
                # derive source only; do not include metadata block
                meta_source = metadata_payload.get("source")
                if isinstance(meta_source, str) and meta_source.strip():
                    subscriber_payload.setdefault("source", meta_source.strip())
            subscribed_at_obj = entry.get("subscribed_at")
            if isinstance(subscribed_at_obj, datetime):
                subscriber_payload["subscribed_at"] = subscribed_at_obj.isoformat()
            elif isinstance(subscribed_at_obj, (int, float)):
                subscriber_payload["subscribed_at"] = int(subscribed_at_obj)
            elif isinstance(subscribed_at_obj, str) and subscribed_at_obj.strip():
                subscriber_payload["subscribed_at"] = subscribed_at_obj.strip()
            pushed_at_obj = entry.get("pushed_at")
            if isinstance(pushed_at_obj, datetime):
                subscriber_payload["pushed_at"] = pushed_at_obj.isoformat()
            elif isinstance(pushed_at_obj, (int, float)):
                subscriber_payload["pushed_at"] = int(pushed_at_obj)
            elif isinstance(pushed_at_obj, str) and pushed_at_obj.strip():
                subscriber_payload["pushed_at"] = pushed_at_obj.strip()
            subscribers.append(subscriber_payload)

    if owner_count is None:
        owner_count = len(subscribers)

    payload: dict[str, Any] = {
        "subscribers": subscribers,
        "owner_count": owner_count,
    }
    if request_id is not None:
        payload["request_id"] = request_id
    if enabled is not None:
        payload["enabled"] = enabled
    if total_references is not None:
        payload["total_references"] = total_references
    return payload


def _separate_stream_metadata(
    metadata: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    general: dict[str, Any] = {}
    streams: dict[str, Any] = {}
    if not isinstance(metadata, Mapping):
        return general, streams
    for key, value in metadata.items():
        if key in {"dom", "ticker", "latest_price", "bars"} and isinstance(value, Mapping):
            streams[key] = _normalise_stream_block(key, value)
        else:
            general[key] = value
    return general, streams


def _normalize_subscriber_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    try:
        model = MarketDataSubscriptionSubscriber.model_validate(entry)
    except Exception:
        payload: dict[str, Any] = {}
        for key, value in entry.items():
            if isinstance(value, Mapping):
                payload[key] = _clone_stream_value(value)
            elif isinstance(value, Sequence) and not isinstance(
                value, (str, bytes, bytearray)
            ):
                payload[key] = [_clone_stream_value(item) for item in value]
            else:
                payload[key] = value
        return payload
    return model.model_dump()


def _normalize_subscribers(subscribers: Iterable[Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if isinstance(subscribers, Mapping):
        entries = list(subscribers.values())
    else:
        entries = list(subscribers or [])
    for item in entries:
        if isinstance(item, Mapping):
            normalized.append(_normalize_subscriber_entry(item))
    return normalized


def _infer_stream_enabled(
    *,
    declared: bool | None,
    stream_metadata: Mapping[str, Any] | None,
    subscribers: Sequence[Mapping[str, Any]] | None,
) -> bool:
    if stream_metadata and isinstance(stream_metadata.get("enabled"), bool):
        return bool(stream_metadata.get("enabled"))
    if subscribers:
        return True
    if isinstance(declared, bool):
        return declared
    return False


def _apply_symbol_state(
    record: SubscriptionRecord,
    symbol_state: MarketDataSymbolState | None,
    template: MarketDataSubscriptionConfig | None,
) -> None:
    record.symbol_state = symbol_state or getattr(template, "symbol_state", None)
    if record.symbol_state is not None:
        record.metadata["contractIdentity"] = record.symbol_state.model_dump(exclude_none=True)
        record.sec_type = record.symbol_state.sec_type or record.sec_type
        record.exchange = record.symbol_state.exchange or record.exchange
        record.currency = record.symbol_state.currency or record.currency
        record.local_symbol = record.symbol_state.local_symbol or record.local_symbol
    elif template is not None:
        record.sec_type = _get_optional_field(template, "sec_type") or record.sec_type
        record.exchange = (
            _get_optional_field(template, "exchange") or record.exchange
        )
        record.currency = (
            _get_optional_field(template, "currency") or record.currency
        )
        record.local_symbol = (
            _get_optional_field(template, "local_symbol") or record.local_symbol
        )


def _extract_subscriber_entries(
    subscribers: Iterable[Any] | None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not subscribers:
        return entries
    for entry in subscribers:
        if isinstance(entry, MarketDataSubscriptionSubscriber):
            try:
                entries.append(entry.model_dump())
                continue
            except Exception:
                pass
        if isinstance(entry, Mapping):
            entries.append(dict(entry))
    return entries


def _identify_stream_from_subscriber(entry: Mapping[str, Any]) -> str | None:
    stream_value = entry.get("stream")
    if isinstance(stream_value, str):
        token = stream_value.strip().lower()
    else:
        token = None
    if not token:
        return None
    mapping = {
        "market.dom": "dom",
        "market.depth": "dom",
        "dom": "dom",
        "depth": "dom",
        "market.ticker": "ticker",
        "ticker": "ticker",
        "market.price.latest": "latest_price",
        "latest_price": "latest_price",
        "latest-price": "latest_price",
        "market.bar": "bars",
        "market.bars": "bars",
        "bars": "bars",
        "bar": "bars",
    }
    return mapping.get(token, token)


@dataclass(slots=True, frozen=True)
class SubscriptionKey:
    """Grouping key for downstream market data subscriptions."""

    symbol: str
    timeframe: str | None


@dataclass(slots=True)
class OwnerStreamAttachment:
    enable_dom: bool
    enable_ticker: bool
    enable_latest_price: bool
    enable_bars: bool
    metadata: dict[str, Any]

    def copy(self) -> "OwnerStreamAttachment":
        return OwnerStreamAttachment(
            enable_dom=self.enable_dom,
            enable_ticker=self.enable_ticker,
            enable_latest_price=self.enable_latest_price,
            enable_bars=self.enable_bars,
            metadata=dict(self.metadata),
        )


@dataclass(slots=True)
class OwnerStreamState:
    """Per-owner feature reference counts for a subscription."""

    dom: int = 0
    ticker: int = 0
    latest_price: int = 0
    bars: int = 0
    _references: list[OwnerStreamAttachment] = field(default_factory=list)

    def add_reference(
        self,
        *,
        enable_dom: bool,
        enable_ticker: bool,
        enable_latest_price: bool = False,
        enable_bars: bool,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        attachment = OwnerStreamAttachment(
            enable_dom=enable_dom,
            enable_ticker=enable_ticker,
            enable_latest_price=enable_latest_price,
            enable_bars=enable_bars,
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )
        self._references.append(attachment)
        if attachment.enable_dom:
            self.dom += 1
        if attachment.enable_ticker:
            self.ticker += 1
        if attachment.enable_latest_price:
            self.latest_price += 1
        if attachment.enable_bars:
            self.bars += 1

    def remove_reference(self) -> OwnerStreamAttachment | None:
        if not self._references:
            return None
        attachment = self._references.pop()
        if attachment.enable_dom and self.dom > 0:
            self.dom -= 1
        if attachment.enable_ticker and self.ticker > 0:
            self.ticker -= 1
        if attachment.enable_latest_price and self.latest_price > 0:
            self.latest_price -= 1
        if attachment.enable_bars and self.bars > 0:
            self.bars -= 1
        return attachment

    @property
    def reference_count(self) -> int:
        return len(self._references)

    @property
    def is_empty(self) -> bool:
        return not self._references

    def metadata_items(self) -> Iterable[Mapping[str, Any]]:
        for attachment in self._references:
            if attachment.metadata:
                yield attachment.metadata

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "dom": self.dom,
            "ticker": self.ticker,
            "latest_price": self.latest_price,
            "bars": self.bars,
        }
        metadata_sources = list(self.metadata_items())
        if metadata_sources:
            combined: dict[str, Any] = {}
            for metadata in metadata_sources:
                combined.update(metadata)
            payload["metadata"] = combined
        return payload


def _aggregate_owner_states(
    owners: Mapping[str, OwnerStreamState]
) -> tuple[bool, bool, bool, bool]:
    dom_required = any(state.dom > 0 for state in owners.values())
    ticker_required = any(state.ticker > 0 for state in owners.values())
    latest_price_required = any(state.latest_price > 0 for state in owners.values())
    bars_required = any(state.bars > 0 for state in owners.values())
    return dom_required, ticker_required, latest_price_required, bars_required


def _clone_stream_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _clone_stream_value(val) for key, val in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_clone_stream_value(item) for item in value]
    return value


@dataclass(slots=True)
class SubscriptionRecord:
    """State associated with an active downstream subscription."""

    subscription_id: str
    symbol: str
    timeframe: str | None
    enable_dom: bool
    enable_ticker: bool
    enable_latest_price: bool
    enable_bars: bool
    sec_type: str | None
    exchange: str | None
    currency: str | None
    local_symbol: str | None
    symbol_state: MarketDataSymbolState | None = None
    started_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    ref_count: int = 0
    owners: dict[str, OwnerStreamState] = field(default_factory=dict)
    subscribers: list[dict[str, Any]] = field(default_factory=list)
    dom_subscribers: list[dict[str, Any]] = field(default_factory=list)
    ticker_subscribers: list[dict[str, Any]] = field(default_factory=list)
    latest_price_subscribers: list[dict[str, Any]] = field(default_factory=list)
    bar_subscribers: list[dict[str, Any]] = field(default_factory=list)
    dom_stream_enabled: bool = False
    ticker_stream_enabled: bool = False
    latest_price_stream_enabled: bool = False
    bar_stream_enabled: bool = False

    def to_payload(self) -> dict[str, Any]:
        """Serialize the record for acknowledgements."""

        payload: dict[str, Any] = {
            "subscription_id": self.subscription_id,
            "symbol": self.symbol,
            "enable_dom": self.enable_dom,
            "enable_ticker": self.enable_ticker,
            "enable_latest_price": self.enable_latest_price,
            "enable_bars": self.enable_bars,
        }
        metadata_copy, _ = _separate_stream_metadata(self.metadata)
        payload["metadata"] = dict(metadata_copy)
        if self.subscribers:
            payload["subscribers"] = [
                _normalize_subscriber_entry(entry) for entry in self.subscribers
            ]
        stream_map: dict[str, Any] = {}
        for stream_name, enabled, collection in (
            ("dom", self.dom_stream_enabled, self.dom_subscribers),
            ("ticker", self.ticker_stream_enabled, self.ticker_subscribers),
            ("latest_price", self.latest_price_stream_enabled, self.latest_price_subscribers),
            ("bars", self.bar_stream_enabled, self.bar_subscribers),
        ):
            normalized = [
                _normalize_subscriber_entry(entry) for entry in collection or []
            ]
            if not normalized and enabled is None:
                continue
            stream_map[stream_name] = {
                "enabled": bool(enabled),
                "subscribers": normalized,
            }
        if stream_map:
            payload["streams"] = stream_map
        if self.owners:
            payload["owners"] = {
                owner: state.to_payload() for owner, state in self.owners.items()
            }
        if self.timeframe is not None:
            payload["timeframe"] = self.timeframe
        if self.started_at is not None:
            try:
                payload["started_at"] = self.started_at.isoformat()
            except Exception:
                # Defensive: avoid serialization failures impacting ack payloads
                pass
        return payload


@dataclass(slots=True)
class SubscriptionDetails:
    """Information returned to WebSocket clients when subscribing."""

    record: SubscriptionRecord
    topics: set[str]
    streams: dict[str, Any]
    topic_map: dict[str, str] = field(default_factory=dict)


class MarketSubscriptionCoordinator:
    """Coordinate downstream market data subscriptions for WebSocket clients."""

    def __init__(
        self,
        client: MarketDataServiceClient,
        *,
        default_contracts: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._client = client
        self._default_contracts = {
            symbol.upper(): dict(config)
            for symbol, config in (default_contracts or {}).items()
        }
        self._lock = asyncio.Lock()
        self._records: MutableMapping[SubscriptionKey, SubscriptionRecord] = {}
        self._subscription_index: MutableMapping[str, SubscriptionKey] = {}
        self._client_topics: MutableMapping[
            str, MutableMapping[str, set[SubscriptionKey]]
        ] = defaultdict(lambda: defaultdict(set))
        self._client_keys: MutableMapping[str, set[SubscriptionKey]] = defaultdict(set)
        self._templates: MutableMapping[str, MarketDataSubscriptionConfig] = {}
        self._templates_ready = asyncio.Event()
        self._templates_lock = asyncio.Lock()
        self._templates_available = False

    def topics_require_symbol(self, topics: Iterable[str]) -> bool:
        """Return ``True`` if any of the topics require a market data symbol."""

        relevant = _extract_relevant_topic_map(topics)
        return any(base in _RELEVANT_TOPICS for base in relevant.values())

    def _owner_id(self, client_id: str) -> str:
        """Generate a stable owner identifier for the given client."""

        return f"ws:{client_id}"

    async def ensure_templates_loaded(self) -> None:
        """Fetch existing subscription templates from the market data service."""

        if self._templates_ready.is_set() and self._templates_available:
            return
        async with self._templates_lock:
            if self._templates_ready.is_set() and self._templates_available:
                return
            try:
                templates = await self._client.list_subscriptions()
            except MarketDataServiceError as exc:
                LOGGER.warning(
                    "Unable to preload market data subscriptions: %s", exc
                )
                self._templates_available = False
                self._templates_ready.set()
                return
            self._templates.clear()
            templates = await self._purge_stale_websocket_subscribers(templates)
            for config in templates:
                symbol = (config.symbol or "").strip()
                if not symbol:
                    continue
                streams_metadata = {}
                if isinstance(config.streams, Mapping):
                    streams_metadata = {
                        key: value
                        for key, value in config.streams.items()
                        if isinstance(key, str) and isinstance(value, Mapping)
                    }
                dom_enabled = _infer_stream_enabled(
                    declared=getattr(config, "enable_dom", None),
                    stream_metadata=streams_metadata.get("dom"),
                    subscribers=config.dom_subscribers,
                )
                ticker_enabled = _infer_stream_enabled(
                    declared=getattr(config, "enable_ticker", None),
                    stream_metadata=streams_metadata.get("ticker"),
                    subscribers=config.ticker_subscribers,
                )
                latest_price_enabled = _infer_stream_enabled(
                    declared=getattr(config, "enable_latest_price", None),
                    stream_metadata=streams_metadata.get("latest_price"),
                    subscribers=config.latest_price_subscribers,
                )
                bars_enabled = _infer_stream_enabled(
                    declared=getattr(config, "enable_bars", None),
                    stream_metadata=streams_metadata.get("bars"),
                    subscribers=config.bar_subscribers,
                )
                config = config.model_copy(
                    update={
                        "enable_dom": dom_enabled,
                        "enable_ticker": ticker_enabled,
                        "enable_latest_price": latest_price_enabled,
                        "enable_bars": bars_enabled,
                    }
                )
                key = symbol.upper()
                existing = self._templates.get(key)
                if existing is None:
                    self._templates[key] = config
                    continue
                if (
                    not isinstance(existing.metadata, Mapping)
                    and isinstance(config.metadata, Mapping)
                ):
                    self._templates[key] = config
            self._templates_available = True
            self._templates_ready.set()

    async def _purge_stale_websocket_subscribers(
        self, templates: Sequence[MarketDataSubscriptionConfig]
    ) -> list[MarketDataSubscriptionConfig]:
        """Release downstream ws:* owners left behind by a previous gateway process."""

        cleaned_templates: list[MarketDataSubscriptionConfig] = []
        for config in templates:
            stale = self._extract_stale_websocket_releases(config)
            if stale:
                for stream, subscriber in stale:
                    await self._stop_stale_websocket_subscriber(config, stream, subscriber)
                cleaned_templates.append(
                    self._without_stale_websocket_subscribers(config)
                )
            else:
                cleaned_templates.append(config)
        return cleaned_templates

    def _extract_stale_websocket_releases(
        self, config: MarketDataSubscriptionConfig
    ) -> list[tuple[str, MarketDataSubscriptionSubscriber]]:
        releases: list[tuple[str, MarketDataSubscriptionSubscriber]] = []
        for stream, collection in (
            ("dom", config.dom_subscribers),
            ("ticker", config.ticker_subscribers),
            ("latest_price", config.latest_price_subscribers),
            ("bars", config.bar_subscribers),
        ):
            for subscriber in collection or []:
                owner_id = (subscriber.owner_id or "").strip()
                if owner_id.startswith("ws:"):
                    releases.append((stream, subscriber))
        return releases

    async def _stop_stale_websocket_subscriber(
        self,
        config: MarketDataSubscriptionConfig,
        stream: str,
        subscriber: MarketDataSubscriptionSubscriber,
    ) -> None:
        await self._stop_websocket_subscriber(
            subscription_id=getattr(config, "subscription_id", None),
            symbol=config.symbol,
            stream=stream,
            subscriber=subscriber,
            default_timeframe=config.timeframe,
            reason="stale",
        )

    async def _stop_websocket_subscriber(
        self,
        *,
        subscription_id: str | None,
        symbol: str | None,
        stream: str,
        subscriber: MarketDataSubscriptionSubscriber,
        default_timeframe: str | None = None,
        reason: str,
    ) -> None:
        flag = _STREAM_STOP_FLAG.get(stream)
        symbol = (symbol or "").strip()
        owner_id = (subscriber.owner_id or "").strip()
        if not flag or not subscription_id or not symbol or not owner_id:
            return
        source = (subscriber.source or owner_id).strip()
        timeframe = None
        if stream == "bars":
            timeframe = getattr(subscriber, "timeframe", None) or default_timeframe
        request_payload: dict[str, Any] = {
            "subscription_id": subscription_id,
            "symbol": symbol,
            "owner_id": owner_id,
            "source": source,
            flag: False,
        }
        if stream == "bars" and timeframe:
            request_payload["bar_timeframe"] = timeframe
        try:
            await self._client.stop_subscription(
                MarketDataSubscriptionStopRequest(**request_payload)
            )
            LOGGER.info(
                "Released %s market data WebSocket subscriber %s from %s (%s)",
                reason,
                owner_id,
                subscription_id,
                stream,
            )
        except MarketDataServiceError as exc:
            LOGGER.warning(
                "Failed to release %s market data WebSocket subscriber %s from %s (%s): %s",
                reason,
                owner_id,
                subscription_id,
                stream,
                exc,
            )

    def _without_stale_websocket_subscribers(
        self, config: MarketDataSubscriptionConfig
    ) -> MarketDataSubscriptionConfig:
        def keep(subscriber: MarketDataSubscriptionSubscriber) -> bool:
            return not (subscriber.owner_id or "").strip().startswith("ws:")

        dom_subscribers = [entry for entry in config.dom_subscribers if keep(entry)]
        ticker_subscribers = [entry for entry in config.ticker_subscribers if keep(entry)]
        latest_price_subscribers = [
            entry for entry in config.latest_price_subscribers if keep(entry)
        ]
        bar_subscribers = [entry for entry in config.bar_subscribers if keep(entry)]
        subscribers = [
            *dom_subscribers,
            *ticker_subscribers,
            *latest_price_subscribers,
            *bar_subscribers,
        ]
        return config.model_copy(
            update={
                "subscribers": subscribers,
                "dom_subscribers": dom_subscribers,
                "ticker_subscribers": ticker_subscribers,
                "latest_price_subscribers": latest_price_subscribers,
                "bar_subscribers": bar_subscribers,
            }
        )

    async def subscribe(
        self,
        client_id: str,
        *,
        symbol: str,
        timeframe: str | None,
        topics: Iterable[str],
    ) -> SubscriptionDetails | None:
        """Start or reuse a downstream subscription for the requested topics."""

        topic_map = _extract_relevant_topic_map(topics)
        if not topic_map:
            return None

        canonical_topics = set(topic_map.keys())

        await self.ensure_symbol_supported(symbol)

        timeframe = _coerce_bar_timeframe(timeframe)
        key = SubscriptionKey(symbol=symbol, timeframe=timeframe)
        (
            requested_dom,
            requested_ticker,
            requested_latest_price,
            requested_bars,
        ) = _topic_stream_flags(canonical_topics)

        owner_id = self._owner_id(client_id)
        update_response: MarketDataSubscriptionResponse | None = None
        created = False
        async with self._lock:
            record = self._records.get(key)
            template = self._find_template_for_symbol(symbol)
            if record is None:
                metadata = self._build_metadata(template, timeframe)
                metadata["bar_use_rth"] = False
                _set_price_usage(metadata, timeframe=timeframe, dom=requested_dom,
                    ticker=requested_ticker, latest_price=requested_latest_price, bars=requested_bars)
                request = MarketDataSubscriptionStartRequest(
                    owner_id=owner_id,
                    source=owner_id,
                    symbol=symbol,
                    contract=metadata.get("contractIdentity"),
                    sec_type=_get_optional_field(template, "sec_type") or self._get_default_field(symbol, "sec_type"),
                    exchange=_get_optional_field(template, "exchange") or self._get_default_field(symbol, "exchange"),
                    currency=_get_optional_field(template, "currency") or self._get_default_field(symbol, "currency"),
                    local_symbol=_subscription_local_symbol(symbol,
                        _get_optional_field(template, "local_symbol") or self._get_default_field(symbol, "local_symbol")),
                    enable_dom=requested_dom,
                    enable_ticker=requested_ticker,
                    enable_latest_price=requested_latest_price,
                    enable_bars=requested_bars,
                    bar_timeframe=timeframe,
                    # Dashboard indicators must include pre/post-market bars;
                    # otherwise EMA/RSI have a visible gap outside RTH.
                    bar_use_rth=False,
                    metadata=metadata or None,
                )
                update_response = await self._client.start_subscription(request)
                owner_state = OwnerStreamState()
                owner_state.add_reference(
                    enable_dom=requested_dom,
                    enable_ticker=requested_ticker,
                    enable_latest_price=requested_latest_price,
                    enable_bars=requested_bars,
                    metadata=metadata,
                )
                record = SubscriptionRecord(
                    subscription_id=update_response.subscription_id,
                    symbol=symbol,
                    timeframe=timeframe,
                    enable_dom=requested_dom,
                    enable_ticker=requested_ticker,
                    enable_latest_price=requested_latest_price,
                    enable_bars=requested_bars,
                    sec_type=_get_optional_field(template, "sec_type")
                    or self._get_default_field(symbol, "sec_type"),
                    exchange=_get_optional_field(template, "exchange")
                    or self._get_default_field(symbol, "exchange"),
                    currency=_get_optional_field(template, "currency")
                    or self._get_default_field(symbol, "currency"),
                    local_symbol=_get_optional_field(template, "local_symbol")
                    or self._get_default_field(symbol, "local_symbol"),
                    started_at=datetime.now(timezone.utc),
                    metadata=dict(metadata),
                    ref_count=0,
                    owners={owner_id: owner_state},
                )
                (
                    record.enable_dom,
                    record.enable_ticker,
                    record.enable_latest_price,
                    record.enable_bars,
                ) = _aggregate_owner_states(record.owners)
                _apply_symbol_state(record, update_response.symbol_state, template)
                self._records[key] = record
                self._subscription_index[record.subscription_id] = key
                created = True
            else:
                existing_topics_for_key = self._client_topics_for_key(client_id, key)
                if (
                    canonical_topics
                    and canonical_topics.issubset(existing_topics_for_key)
                    and record.metadata.get("bar_use_rth") is False
                ):
                    self._synchronise_feature_toggles(record)
                    stream_details: dict[str, Any] = {}
                    for stream_name, enabled, collection in (
                        ("dom", record.dom_stream_enabled, record.dom_subscribers),
                        ("ticker", record.ticker_stream_enabled, record.ticker_subscribers),
                        ("latest_price", record.latest_price_stream_enabled, record.latest_price_subscribers),
                        ("bars", record.bar_stream_enabled, record.bar_subscribers),
                    ):
                        stream_details[stream_name] = {
                            "enabled": bool(enabled),
                            "subscribers": [dict(entry) for entry in collection or []],
                        }
                    return SubscriptionDetails(
                        record=record,
                        topics=set(topic_map.keys()),
                        streams=stream_details,
                        topic_map=dict(topic_map),
                    )
                self._subscription_index.setdefault(record.subscription_id, key)
                metadata = dict(record.metadata)
                metadata["bar_use_rth"] = False
                if timeframe and metadata.get("timeframe") != timeframe:
                    metadata["timeframe"] = timeframe
                (
                    requested_dom,
                    requested_ticker,
                    requested_latest_price,
                    requested_bars,
                ) = _topic_stream_flags(existing_topics_for_key | canonical_topics)

                _set_price_usage(metadata, timeframe=timeframe, dom=requested_dom,
                    ticker=requested_ticker, latest_price=requested_latest_price, bars=requested_bars)

                owner_state = record.owners.get(owner_id)
                needs_registration = owner_state is None or owner_state.reference_count == 0
                previous_flags = _aggregate_owner_states(
                    {owner_id: owner_state} if owner_state is not None else {}
                )
                requires_update = (
                    previous_flags != (
                        requested_dom,
                        requested_ticker,
                        requested_latest_price,
                        requested_bars,
                    )
                    or metadata != record.metadata
                )

                if requires_update or needs_registration:
                    request = MarketDataSubscriptionStartRequest(
                        subscription_id=record.subscription_id,
                        owner_id=owner_id,
                        source=owner_id,
                        symbol=record.symbol,
                        contract=metadata.get("contractIdentity"),
                        sec_type=record.sec_type,
                        exchange=record.exchange,
                        currency=record.currency,
                        local_symbol=_subscription_local_symbol(record.symbol, record.local_symbol),
                        # Downstream aggregates owners itself. Never attach
                        # another client's streams to this owner's lease.
                        enable_dom=requested_dom,
                        enable_ticker=requested_ticker,
                        enable_latest_price=requested_latest_price,
                        enable_bars=requested_bars,
                        bar_timeframe=timeframe or record.timeframe,
                        bar_use_rth=False,
                        metadata=metadata or None,
                    )
                    update_response = await self._client.start_subscription(request)
                    record.metadata = metadata
                    if timeframe and record.timeframe != timeframe:
                        record.timeframe = timeframe
                # One owner/key tracks the union of its current topics, not
                # cumulative subscribe calls or another owner's requirements.
                owner_state = OwnerStreamState()
                owner_state.add_reference(
                    enable_dom=requested_dom,
                    enable_ticker=requested_ticker,
                    enable_latest_price=requested_latest_price,
                    enable_bars=requested_bars,
                    metadata=metadata,
                )
                record.owners[owner_id] = owner_state
                (
                    record.enable_dom,
                    record.enable_ticker,
                    record.enable_latest_price,
                    record.enable_bars,
                ) = _aggregate_owner_states(record.owners)
                if update_response is not None:
                    _apply_symbol_state(record, update_response.symbol_state, template)

            self._register_client_topics(client_id, key, canonical_topics)
            record.ref_count += self._register_client_key(client_id, key)

        if update_response is not None:
            self._apply_response_subscribers(record, update_response)
            await self._purge_orphaned_websocket_subscribers(record, update_response)
            self._store_template(record.symbol, record)
        else:
            self._synchronise_feature_toggles(record)

        if created:
            LOGGER.info(
                "Started market data subscription %s for %s (timeframe=%s)",
                record.subscription_id,
                record.symbol,
                record.timeframe,
            )
        else:
            LOGGER.debug(
                "Reused market data subscription %s for %s (timeframe=%s)",
                record.subscription_id,
                record.symbol,
                record.timeframe,
            )

        stream_details: dict[str, Any] = {}
        for stream_name, enabled, collection in (
            ("dom", record.dom_stream_enabled, record.dom_subscribers),
            ("ticker", record.ticker_stream_enabled, record.ticker_subscribers),
            ("latest_price", record.latest_price_stream_enabled, record.latest_price_subscribers),
            ("bars", record.bar_stream_enabled, record.bar_subscribers),
        ):
            stream_details[stream_name] = {
                "enabled": bool(enabled),
                "subscribers": [dict(entry) for entry in collection or []],
            }

        return SubscriptionDetails(
            record=record,
            topics=set(topic_map.keys()),
            streams=stream_details,
            topic_map=dict(topic_map),
        )

    async def ensure_symbol_supported(self, symbol: str) -> None:
        """Validate the requested symbol before establishing subscriptions."""

        raw_symbol = (symbol or "").strip()
        normalized = raw_symbol.upper()
        if not normalized:
            raise MarketDataServiceResponseError(
                HTTPStatus.BAD_REQUEST,
                "Symbol is required for market data subscriptions",
            )

        await self.ensure_templates_loaded()

        if normalized in self._default_contracts:
            return

        if normalized in self._templates:
            return

        if not _VALID_SYMBOL_PATTERN.match(normalized) or not any(
            ch.isalpha() for ch in normalized
        ):
            raise MarketDataServiceResponseError(
                HTTPStatus.BAD_REQUEST,
                f"无效的行情订阅符号：{raw_symbol}",
            )

        # When templates are unavailable due to preload failures, allow the
        # downstream market data service to perform validation so that
        # transient errors do not block subscriptions entirely.
        return

    async def unsubscribe(self, client_id: str, topics: Iterable[str]) -> list[str]:
        """Release only streams no longer required by this client's topics."""

        canonical_topics = set(_extract_relevant_topic_map(topics))
        if not canonical_topics:
            return []

        owner_id = self._owner_id(client_id)
        to_release: list[tuple[str, str, str, str | None, tuple[bool, bool, bool, bool]]] = []
        stopped: set[tuple[str, str, str, str | None]] = set()
        async with self._lock:
            client_topics = self._client_topics.get(client_id)
            client_keys = self._client_keys.get(client_id)
            if not client_topics or client_keys is None:
                return []

            impacted_keys = {
                key for topic in canonical_topics for key in client_topics.get(topic, set())
            }
            for key in impacted_keys:
                if key not in client_keys:
                    continue
                remaining_topics = self._client_topics_for_key(client_id, key) - canonical_topics
                record = self._records.get(key)
                responses: list[tuple[tuple[str, ...], MarketDataSubscriptionStopResponse]] = []
                if record is not None and remaining_topics:
                    owner_state = record.owners.get(owner_id)
                    previous_flags = _aggregate_owner_states(
                        {owner_id: owner_state} if owner_state is not None else {}
                    )
                    remaining_flags = _topic_stream_flags(remaining_topics)
                    other_flags = self._owner_symbol_flags(record.symbol, owner_id, exclude=key)
                    disabled_streams = tuple(
                        stream
                        for index, (stream, previous, remaining) in enumerate(zip(
                            _STREAM_STOP_FLAG, previous_flags, remaining_flags
                        ))
                        if previous and not remaining and (index == 3 or not other_flags[index])
                    )
                    if disabled_streams:
                        # Serialize with subscribe so a concurrent reattachment
                        # cannot be disabled by an older unsubscribe request.
                        responses = await self._stop_owner_streams(
                            record.symbol, record.timeframe, owner_id, disabled_streams
                        )
                        stopped.update(
                            (record.symbol, owner_id, stream, record.timeframe if stream == "bars" else None)
                            for stream in disabled_streams
                        )
                    metadata = dict(record.metadata)
                    _set_price_usage(metadata, timeframe=record.timeframe, dom=remaining_flags[0],
                        ticker=remaining_flags[1], latest_price=remaining_flags[2], bars=remaining_flags[3])
                    replacement = OwnerStreamState()
                    replacement.add_reference(
                        enable_dom=remaining_flags[0],
                        enable_ticker=remaining_flags[1],
                        enable_latest_price=remaining_flags[2],
                        enable_bars=remaining_flags[3],
                        metadata=metadata,
                    )
                    record.owners[owner_id] = replacement
                elif record is not None:
                    owner_state = record.owners.pop(owner_id, None)
                    previous_flags = _aggregate_owner_states(
                        {owner_id: owner_state} if owner_state is not None else {}
                    )
                    owner_removed = owner_state is not None
                    if record.ref_count > 0:
                        record.ref_count -= 1
                    release_subscription = owner_removed
                    if record.ref_count <= 0 and not record.owners:
                        self._records.pop(key, None)
                        self._subscription_index.pop(record.subscription_id, None)
                        release_subscription = True
                    if release_subscription:
                        to_release.append(
                            (record.subscription_id, record.symbol, owner_id, record.timeframe, previous_flags)
                        )

                # Commit topic removal only after a partial stop succeeds, so
                # failed downstream requests leave the owner intent retryable.
                for topic in canonical_topics:
                    keys = client_topics.get(topic)
                    if keys is not None:
                        keys.discard(key)
                        if not keys:
                            client_topics.pop(topic, None)
                if not remaining_topics:
                    client_keys.discard(key)
                if record is not None:
                    (
                        record.enable_dom,
                        record.enable_ticker,
                        record.enable_latest_price,
                        record.enable_bars,
                    ) = _aggregate_owner_states(record.owners)
                    self._synchronise_feature_toggles(record)
                    for streams, response in responses:
                        self._apply_stopped_streams(record, streams, response)

            if not client_topics:
                self._client_topics.pop(client_id, None)
            if not client_keys:
                self._client_keys.pop(client_id, None)

        await self._stop_subscriptions(to_release, already_stopped=stopped)
        return [release[0] for release in to_release]

    async def release_client(self, client_id: str) -> None:
        """Release all subscriptions associated with a disconnected client."""

        owner_id = self._owner_id(client_id)
        to_release: list[tuple[str, str, str, str | None, tuple[bool, bool, bool, bool]]] = []
        async with self._lock:
            keys = self._client_keys.pop(client_id, set())
            self._client_topics.pop(client_id, None)
            for key in keys:
                record = self._records.get(key)
                if record is None:
                    continue
                owner_removed = False
                owner_state = record.owners.get(owner_id)
                previous_flags = _aggregate_owner_states(
                    {owner_id: owner_state} if owner_state is not None else {}
                )
                if owner_state is not None:
                    removed_count = self._remove_all_owner_references(owner_state)
                    if removed_count > 0:
                        record.owners.pop(owner_id, None)
                        owner_removed = True
                if record.ref_count > 0:
                    record.ref_count -= 1
                if record.owners:
                    (
                        record.enable_dom,
                        record.enable_ticker,
                        record.enable_latest_price,
                        record.enable_bars,
                    ) = _aggregate_owner_states(record.owners)
                else:
                    record.enable_dom = False
                    record.enable_ticker = False
                    record.enable_latest_price = False
                    record.enable_bars = False
                self._synchronise_feature_toggles(record)
                release_subscription = owner_removed
                if record.ref_count <= 0 and not record.owners:
                    self._records.pop(key, None)
                    self._subscription_index.pop(record.subscription_id, None)
                    release_subscription = True
                if release_subscription:
                    to_release.append(
                        (
                            record.subscription_id,
                            record.symbol,
                            owner_id,
                            record.timeframe,
                            previous_flags,
                        )
                    )

        await self._stop_subscriptions(to_release)

    async def refresh_client_lease(self, client_id: str) -> None:
        """Refresh downstream owner leases for a still-connected WebSocket client."""

        owner_id = self._owner_id(client_id)
        requests: list[MarketDataSubscriptionStartRequest] = []
        async with self._lock:
            for key in list(self._client_keys.get(client_id, set())):
                record = self._records.get(key)
                if record is None:
                    continue
                owner_state = record.owners.get(owner_id)
                if owner_state is None or owner_state.reference_count <= 0:
                    continue
                metadata = dict(record.metadata)
                if record.timeframe:
                    metadata.setdefault("timeframe", record.timeframe)
                    metadata.setdefault("bar_timeframe", record.timeframe)
                # record.metadata is shared by clients. Re-derive this owner's
                # priority from its own features on every lease renewal.
                _set_price_usage(metadata, timeframe=record.timeframe, dom=owner_state.dom > 0,
                    ticker=owner_state.ticker > 0, latest_price=owner_state.latest_price > 0,
                    bars=owner_state.bars > 0)
                requests.append(
                    MarketDataSubscriptionStartRequest(
                        subscription_id=record.subscription_id,
                        owner_id=owner_id,
                        source=owner_id,
                        symbol=record.symbol,
                        contract=metadata.get("contractIdentity"),
                        sec_type=record.sec_type,
                        exchange=record.exchange,
                        currency=record.currency,
                        local_symbol=_subscription_local_symbol(record.symbol, record.local_symbol),
                        enable_dom=owner_state.dom > 0,
                        enable_ticker=owner_state.ticker > 0,
                        enable_latest_price=owner_state.latest_price > 0,
                        enable_bars=owner_state.bars > 0,
                        bar_timeframe=record.timeframe,
                        bar_use_rth=False,
                        metadata=metadata or None,
                    )
                )

        for request in requests:
            try:
                await self._client.start_subscription(request)
            except MarketDataServiceError as exc:
                LOGGER.warning(
                    "Failed to refresh market data WebSocket lease for %s (%s): %s",
                    owner_id,
                    request.subscription_id or request.symbol,
                    exc,
                )

    async def get_subscription_record(
        self, subscription_id: str
    ) -> SubscriptionRecord | None:
        """Return a shallow copy of a subscription record if still active."""

        async with self._lock:
            key = self._subscription_index.get(subscription_id)
            if key is None:
                return None
            record = self._records.get(key)
            if record is None:
                return None
            clone = replace(record)
            clone.subscribers = [dict(entry) for entry in record.subscribers]
            clone.dom_subscribers = [dict(entry) for entry in record.dom_subscribers]
            clone.ticker_subscribers = [dict(entry) for entry in record.ticker_subscribers]
            clone.latest_price_subscribers = [
                dict(entry) for entry in record.latest_price_subscribers
            ]
            clone.bar_subscribers = [dict(entry) for entry in record.bar_subscribers]
            return clone

    def _register_client_topics(
        self,
        client_id: str,
        key: SubscriptionKey,
        topics: set[str],
    ) -> None:
        topic_map = self._client_topics[client_id]
        for topic in topics:
            topic_map[topic].add(key)

    def _register_client_key(self, client_id: str, key: SubscriptionKey) -> int:
        keys = self._client_keys[client_id]
        if key in keys:
            return 0
        keys.add(key)
        return 1

    def _client_topics_for_key(self, client_id: str, key: SubscriptionKey) -> set[str]:
        client_topics = self._client_topics.get(client_id)
        if not client_topics:
            return set()
        return {topic for topic, keys in client_topics.items() if key in keys}

    @staticmethod
    def _remove_all_owner_references(owner_state: OwnerStreamState) -> int:
        removed = 0
        while owner_state.remove_reference() is not None:
            removed += 1
        return removed

    def _owner_symbol_flags(
        self, symbol: str, owner_id: str, *, exclude: SubscriptionKey | None = None
    ) -> tuple[bool, bool, bool, bool]:
        states = {
            str(key): record.owners[owner_id]
            for key, record in self._records.items()
            if key != exclude and record.symbol.upper() == symbol.upper() and owner_id in record.owners
        }
        return _aggregate_owner_states(states)

    async def _stop_owner_streams(
        self, symbol: str, timeframe: str | None, owner_id: str, streams: Sequence[str]
    ) -> list[tuple[tuple[str, ...], MarketDataSubscriptionStopResponse]]:
        responses = []
        # The start route keeps non-bar streams under SYMBOL and bars under
        # SYMBOL|timeframe. Stopping DOM against a bar ID silently misses it.
        for group in (tuple(stream for stream in streams if stream != "bars"),
                      ("bars",) if "bars" in streams else ()):
            if not group:
                continue
            is_bars = group == ("bars",)
            subscription_id = symbol.upper()
            if is_bars and timeframe:
                subscription_id = f"{subscription_id}|{timeframe}"
            response = await self._client.stop_subscription(
                MarketDataSubscriptionStopRequest(
                    subscription_id=subscription_id,
                    symbol=symbol,
                    bar_timeframe=timeframe if is_bars else None,
                    owner_id=owner_id,
                    source=owner_id,
                    **{_STREAM_STOP_FLAG[stream]: False for stream in group},
                )
            )
            responses.append((group, response))
        return responses

    @staticmethod
    def _apply_stopped_streams(
        record: SubscriptionRecord,
        streams: Sequence[str],
        response: MarketDataSubscriptionStopResponse,
    ) -> None:
        for stream in streams:
            prefix = "bar" if stream == "bars" else stream
            entries = _normalize_subscribers(
                _extract_subscriber_entries(getattr(response, f"{prefix}_subscribers"))
            )
            setattr(record, f"{prefix}_subscribers", entries)
            setattr(record, f"{prefix}_stream_enabled", bool(getattr(response, _STREAM_STOP_FLAG[stream])))
        record.subscribers = [
            *record.dom_subscribers, *record.ticker_subscribers,
            *record.latest_price_subscribers, *record.bar_subscribers,
        ]

    async def _stop_subscriptions(
        self, releases: Sequence[tuple[str, str, str, str | None, tuple[bool, bool, bool, bool]]],
        *, already_stopped: set[tuple[str, str, str, str | None]] | None = None,
    ) -> None:
        async with self._lock:
            stopped = set(already_stopped or ())
            for subscription_id, symbol, owner_id, timeframe, previous_flags in releases:
                # One WS owner can still need shared non-bar streams from a
                # different timeframe, or have reattached before this release.
                remaining_flags = self._owner_symbol_flags(symbol, owner_id)
                remaining_record = self._records.get(SubscriptionKey(symbol=symbol, timeframe=timeframe))
                remaining_owner = remaining_record.owners.get(owner_id) if remaining_record else None
                streams = [
                    stream for index, stream in enumerate(_STREAM_STOP_FLAG)
                    if stream != "bars" and previous_flags[index] and not remaining_flags[index]
                ]
                if previous_flags[3] and (remaining_owner is None or remaining_owner.bars == 0):
                    streams.append("bars")
                streams = [
                    stream for stream in streams
                    if (symbol, owner_id, stream, timeframe if stream == "bars" else None) not in stopped
                ]
                try:
                    responses = await self._stop_owner_streams(symbol, timeframe, owner_id, streams)
                    stopped.update(
                        (symbol, owner_id, stream, timeframe if stream == "bars" else None)
                        for stream in streams
                    )
                    for record in self._records.values():
                        if record.symbol.upper() != symbol.upper():
                            continue
                        for stopped_streams, response in responses:
                            relevant_streams = tuple(
                                stream for stream in stopped_streams
                                if stream != "bars" or record.timeframe == timeframe
                            )
                            self._apply_stopped_streams(record, relevant_streams, response)
                    LOGGER.info("Stopped market data subscription %s for owner %s", subscription_id, owner_id)
                except MarketDataServiceError as exc:
                    LOGGER.warning("Failed to stop market data subscription %s: %s", subscription_id, exc)

    def _apply_response_subscribers(
        self,
        record: SubscriptionRecord,
        response: MarketDataSubscriptionResponse,
    ) -> None:
        subscriber_entries = _extract_subscriber_entries(response.subscribers)
        record.subscribers = _normalize_subscribers(subscriber_entries)
        record.dom_subscribers = _normalize_subscribers(
            _extract_subscriber_entries(response.dom_subscribers)
        )
        record.ticker_subscribers = _normalize_subscribers(
            _extract_subscriber_entries(response.ticker_subscribers)
        )
        record.latest_price_subscribers = _normalize_subscribers(
            _extract_subscriber_entries(response.latest_price_subscribers)
        )
        record.bar_subscribers = _normalize_subscribers(
            _extract_subscriber_entries(response.bar_subscribers)
        )
        if not record.dom_subscribers:
            record.dom_subscribers = _normalize_subscribers(
                [
                    entry
                    for entry in subscriber_entries
                    if _identify_stream_from_subscriber(entry) == "dom"
                ]
            )
        if not record.ticker_subscribers:
            record.ticker_subscribers = _normalize_subscribers(
                [
                    entry
                    for entry in subscriber_entries
                    if _identify_stream_from_subscriber(entry) == "ticker"
                ]
            )
        if not record.latest_price_subscribers:
            record.latest_price_subscribers = _normalize_subscribers(
                [
                    entry
                    for entry in subscriber_entries
                    if _identify_stream_from_subscriber(entry) == "latest_price"
                ]
            )
        if not record.bar_subscribers:
            record.bar_subscribers = _normalize_subscribers(
                [
                    entry
                    for entry in subscriber_entries
                    if _identify_stream_from_subscriber(entry) == "bars"
                ]
            )
        self._synchronise_feature_toggles(record, response)

    async def _purge_orphaned_websocket_subscribers(
        self,
        record: SubscriptionRecord,
        response: MarketDataSubscriptionResponse,
    ) -> None:
        """Release downstream ws:* owners that are no longer tracked by this gateway."""

        active_owners = set(record.owners)
        releases: list[tuple[str, MarketDataSubscriptionSubscriber]] = []
        for stream, collection in (
            ("dom", response.dom_subscribers),
            ("ticker", response.ticker_subscribers),
            ("latest_price", response.latest_price_subscribers),
            ("bars", response.bar_subscribers),
        ):
            for subscriber in collection or []:
                owner_id = (subscriber.owner_id or "").strip()
                if not owner_id.startswith("ws:"):
                    continue
                if owner_id in active_owners:
                    continue
                releases.append((stream, subscriber))

        if not releases:
            return

        for stream, subscriber in releases:
            await self._stop_websocket_subscriber(
                subscription_id=response.subscription_id or record.subscription_id,
                symbol=response.symbol or record.symbol,
                stream=stream,
                subscriber=subscriber,
                default_timeframe=record.timeframe,
                reason="orphaned",
            )

        self._drop_orphaned_websocket_subscribers(record, active_owners)
        self._synchronise_feature_toggles(record)

    def _drop_orphaned_websocket_subscribers(
        self, record: SubscriptionRecord, active_owners: set[str]
    ) -> None:
        def keep(entry: Mapping[str, Any]) -> bool:
            owner_id = str(entry.get("owner_id") or "").strip()
            return not owner_id.startswith("ws:") or owner_id in active_owners

        record.dom_subscribers = [
            entry for entry in record.dom_subscribers if keep(entry)
        ]
        record.ticker_subscribers = [
            entry for entry in record.ticker_subscribers if keep(entry)
        ]
        record.latest_price_subscribers = [
            entry for entry in record.latest_price_subscribers if keep(entry)
        ]
        record.bar_subscribers = [
            entry for entry in record.bar_subscribers if keep(entry)
        ]
        record.subscribers = [
            *record.dom_subscribers,
            *record.ticker_subscribers,
            *record.latest_price_subscribers,
            *record.bar_subscribers,
        ]

    def _synchronise_feature_toggles(
        self,
        record: SubscriptionRecord,
        response: MarketDataSubscriptionResponse | MarketDataSubscriptionConfig | None = None,
    ) -> None:
        """Ensure stream enablement reflects the latest known downstream state."""

        def _resolve_state(
            response_flag: bool | None,
            owner_enabled: bool,
            subscribers: Sequence[Mapping[str, Any]],
        ) -> bool:
            if response_flag is not None:
                return bool(response_flag)
            if subscribers:
                return True
            return bool(owner_enabled)

        response_dom: bool | None = None
        response_ticker: bool | None = None
        response_latest_price: bool | None = None
        response_bars: bool | None = None
        if isinstance(response, (MarketDataSubscriptionResponse, MarketDataSubscriptionConfig)):
            response_dom = getattr(response, "enable_dom", None)
            response_ticker = getattr(response, "enable_ticker", None)
            response_latest_price = getattr(response, "enable_latest_price", None)
            response_bars = getattr(response, "enable_bars", None)

        record.dom_stream_enabled = _resolve_state(
            response_dom, record.enable_dom, record.dom_subscribers
        )
        record.ticker_stream_enabled = _resolve_state(
            response_ticker, record.enable_ticker, record.ticker_subscribers
        )
        record.latest_price_stream_enabled = _resolve_state(
            response_latest_price,
            record.enable_latest_price,
            record.latest_price_subscribers,
        )
        record.bar_stream_enabled = _resolve_state(
            response_bars, record.enable_bars, record.bar_subscribers
        )

    def _find_template_for_symbol(
        self, symbol: str
    ) -> MarketDataSubscriptionConfig | None:
        return self._templates.get(symbol.upper())

    def _store_template(self, symbol: str, record: SubscriptionRecord) -> None:
        try:
            template = MarketDataSubscriptionConfig(
                subscription_id=record.subscription_id,
                symbol=record.symbol,
                sec_type=record.sec_type,
                exchange=record.exchange,
                currency=record.currency,
                local_symbol=record.local_symbol,
                timeframe=record.timeframe,
                enable_dom=record.dom_stream_enabled,
                enable_ticker=record.ticker_stream_enabled,
                enable_latest_price=record.latest_price_stream_enabled,
                enable_bars=record.bar_stream_enabled,
                symbol_state=record.symbol_state,
                metadata=dict(record.metadata),
                subscribers=[
                    _normalize_subscriber_entry(entry) for entry in record.subscribers
                ],
                dom_subscribers=[dict(entry) for entry in record.dom_subscribers],
                ticker_subscribers=[dict(entry) for entry in record.ticker_subscribers],
                latest_price_subscribers=[
                    dict(entry) for entry in record.latest_price_subscribers
                ],
                bar_subscribers=[dict(entry) for entry in record.bar_subscribers],
            )
        except Exception:  # pragma: no cover - defensive, pydantic may raise
            return
        self._templates[symbol.upper()] = template

    def _build_metadata(
        self,
        template: MarketDataSubscriptionConfig | None,
        timeframe: str | None,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        if template and isinstance(template.metadata, Mapping):
            metadata.update(template.metadata)
        if template and template.symbol_state is not None:
            # The current state is one native identity, not a set of hints to
            # mix with an older venue/conId/expiry from saved owner metadata.
            metadata["contractIdentity"] = template.symbol_state.model_dump(exclude_none=True)
        if timeframe:
            metadata.setdefault("timeframe", timeframe)
        return metadata

    def _get_default_field(self, symbol: str, field: str) -> Any:
        defaults = self._default_contracts.get(symbol.upper())
        if defaults is None:
            return None
        return defaults.get(field)


def _get_optional_field(
    config: MarketDataSubscriptionConfig | None, field: str
) -> Any:
    if config is None:
        return None
    value = getattr(config, field, None)
    if value is None and isinstance(config.metadata, Mapping):
        return config.metadata.get(field)
    return value
