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
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionSubscriber,
    MarketDataServiceResponseError,
)

LOGGER = logging.getLogger(__name__)


_RELEVANT_TOPICS = {
    "market.dom",
    "market.depth",
    "market.ticker",
    "market.bar",
}

MARKET_SYMBOL_TOPICS = frozenset(_RELEVANT_TOPICS)

_TOPIC_FEATURE = {
    "market.dom": "dom",
    "market.depth": "dom",
    "market.ticker": "ticker",
    "market.bar": "bars",
}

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


def _normalise_stream_block(block: Mapping[str, Any]) -> dict[str, Any]:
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
            metadata_obj = entry.get("metadata")
            metadata_payload = (
                dict(metadata_obj) if isinstance(metadata_obj, Mapping) else None
            )
            subscriber_payload: dict[str, Any] = {
                "owner_id": owner_id,
                "reference_count": reference_count,
            }
            source_obj = entry.get("source")
            if isinstance(source_obj, str) and source_obj.strip():
                subscriber_payload["source"] = source_obj.strip()
            if metadata_payload:
                subscriber_payload["metadata"] = metadata_payload
            name_obj = entry.get("name")
            if isinstance(name_obj, str) and name_obj:
                subscriber_payload["name"] = name_obj
            subscribed_at_obj = entry.get("subscribed_at")
            if isinstance(subscribed_at_obj, (int, float)):
                subscriber_payload["subscribed_at"] = int(subscribed_at_obj)
            features_obj = entry.get("features")
            if isinstance(features_obj, Mapping):
                subscriber_payload["features"] = {
                    key: bool(value)
                    for key, value in features_obj.items()
                    if isinstance(key, str)
                }
            attachments_obj = entry.get("attachments")
            if isinstance(attachments_obj, Iterable):
                attachments_payload: list[dict[str, Any]] = []
                for attachment in attachments_obj:
                    if not isinstance(attachment, Mapping):
                        continue
                    attachment_payload: dict[str, Any] = {}
                    for attr_key in ("owner_id", "name", "subscribed_at"):
                        value = attachment.get(attr_key)
                        if value is not None:
                            attachment_payload[attr_key] = value
                    features = attachment.get("features")
                    if isinstance(features, Mapping):
                        attachment_payload["features"] = {
                            key: bool(val)
                            for key, val in features.items()
                            if isinstance(key, str)
                        }
                    metadata = attachment.get("metadata")
                    if isinstance(metadata, Mapping):
                        attachment_payload["metadata"] = dict(metadata)
                    if attachment_payload:
                        attachments_payload.append(attachment_payload)
                if attachments_payload:
                    subscriber_payload["attachments"] = attachments_payload
            subscribers.append(subscriber_payload)

    computed_total = sum(entry.get("reference_count", 0) for entry in subscribers)
    if owner_count is None:
        owner_count = len(subscribers)
    if total_references is None and computed_total > 0:
        total_references = computed_total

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
        if key in {"dom", "ticker", "bars"} and isinstance(value, Mapping):
            streams[key] = _normalise_stream_block(value)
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
                payload[key] = _clone_snapshot_value(value)
            elif isinstance(value, Sequence) and not isinstance(
                value, (str, bytes, bytearray)
            ):
                payload[key] = [_clone_snapshot_value(item) for item in value]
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


@dataclass(slots=True, frozen=True)
class SubscriptionKey:
    """Grouping key for downstream market data subscriptions."""

    symbol: str
    timeframe: str | None


@dataclass(slots=True)
class OwnerStreamAttachment:
    enable_dom: bool
    enable_ticker: bool
    enable_bars: bool
    metadata: dict[str, Any]

    def copy(self) -> "OwnerStreamAttachment":
        return OwnerStreamAttachment(
            enable_dom=self.enable_dom,
            enable_ticker=self.enable_ticker,
            enable_bars=self.enable_bars,
            metadata=dict(self.metadata),
        )


@dataclass(slots=True)
class OwnerStreamState:
    """Per-owner feature reference counts for a subscription."""

    dom: int = 0
    ticker: int = 0
    bars: int = 0
    _references: list[OwnerStreamAttachment] = field(default_factory=list)

    def add_reference(
        self,
        *,
        enable_dom: bool,
        enable_ticker: bool,
        enable_bars: bool,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        attachment = OwnerStreamAttachment(
            enable_dom=enable_dom,
            enable_ticker=enable_ticker,
            enable_bars=enable_bars,
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )
        self._references.append(attachment)
        if attachment.enable_dom:
            self.dom += 1
        if attachment.enable_ticker:
            self.ticker += 1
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
) -> tuple[bool, bool, bool]:
    dom_required = any(state.dom > 0 for state in owners.values())
    ticker_required = any(state.ticker > 0 for state in owners.values())
    bars_required = any(state.bars > 0 for state in owners.values())
    return dom_required, ticker_required, bars_required


def _normalize_snapshot_key(key: str) -> str:
    mapping = {
        "latest_dom": "dom",
        "latest_ticker": "ticker",
        "latest_bar": "bars",
        "bar": "bars",
        "historical_bars": "historical",
    }
    return mapping.get(key, key)


def _clone_snapshot_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _clone_snapshot_value(val) for key, val in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_clone_snapshot_value(item) for item in value]
    return value


def _normalize_snapshot_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in payload.items():
        if value is None:
            continue
        normalized[_normalize_snapshot_key(key)] = _clone_snapshot_value(value)
    return normalized


def _clone_snapshot_map(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {key: _clone_snapshot_value(value) for key, value in payload.items()}


@dataclass(slots=True)
class SubscriptionRecord:
    """State associated with an active downstream subscription."""

    subscription_id: str
    symbol: str
    timeframe: str | None
    enable_dom: bool
    enable_ticker: bool
    enable_bars: bool
    sec_type: str | None
    exchange: str | None
    currency: str | None
    local_symbol: str | None
    started_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    ref_count: int = 0
    owners: dict[str, OwnerStreamState] = field(default_factory=dict)
    snapshots: dict[str, Any] = field(default_factory=dict)
    subscribers: list[dict[str, Any]] = field(default_factory=list)
    features: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        """Serialize the record for acknowledgements."""

        payload: dict[str, Any] = {
            "subscription_id": self.subscription_id,
            "symbol": self.symbol,
            "enable_dom": self.enable_dom,
            "enable_ticker": self.enable_ticker,
            "enable_bars": self.enable_bars,
        }
        metadata_copy, stream_blocks = _separate_stream_metadata(self.metadata)
        payload["metadata"] = dict(metadata_copy)
        if stream_blocks:
            payload["streams"] = stream_blocks
        if self.snapshots:
            payload["snapshot"] = _clone_snapshot_map(self.snapshots)
        if self.subscribers:
            payload["subscribers"] = [
                _normalize_subscriber_entry(entry) for entry in self.subscribers
            ]
        if self.features:
            payload["features"] = _clone_snapshot_value(self.features)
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
    snapshots: dict[str, Any]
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
            for config in templates:
                symbol = (config.symbol or "").strip()
                if not symbol:
                    continue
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

        normalized_topics = set(topic_map.values())
        canonical_topics = set(topic_map.keys())

        await self.ensure_symbol_supported(symbol)

        key = SubscriptionKey(symbol=symbol, timeframe=timeframe)
        requested_features = {
            feature
            for topic in normalized_topics
            if (feature := _TOPIC_FEATURE.get(topic)) is not None
        }

        owner_id = self._owner_id(client_id)
        update_response: MarketDataSubscriptionResponse | None = None
        created = False
        snapshots: dict[str, Any] = {}

        async with self._lock:
            record = self._records.get(key)
            if record is None:
                template = self._find_template_for_symbol(symbol)
                metadata = self._build_metadata(template, timeframe)
                request = MarketDataSubscriptionStartRequest(
                    owner_id=owner_id,
                    source=owner_id,
                    symbol=symbol,
                    sec_type=_get_optional_field(template, "sec_type")
                    or self._get_default_field(symbol, "sec_type"),
                    exchange=_get_optional_field(template, "exchange")
                    or self._get_default_field(symbol, "exchange"),
                    currency=_get_optional_field(template, "currency")
                    or self._get_default_field(symbol, "currency"),
                    local_symbol=_get_optional_field(template, "local_symbol")
                    or self._get_default_field(symbol, "local_symbol"),
                    enable_dom="dom" in requested_features,
                    enable_ticker="ticker" in requested_features,
                    enable_bars="bars" in requested_features,
                    dom_throttle_seconds=_DOM_THROTTLE_SECONDS,
                    ticker_throttle_seconds=_TICKER_THROTTLE_SECONDS,
                    bar_throttle_seconds=_BAR_THROTTLE_SECONDS,
                    metadata=metadata or None,
                )
                update_response = await self._client.start_subscription(request)
                owner_state = OwnerStreamState()
                owner_state.add_reference(
                    enable_dom=request.enable_dom,
                    enable_ticker=request.enable_ticker,
                    enable_bars=request.enable_bars,
                    metadata=metadata,
                )
                record = SubscriptionRecord(
                    subscription_id=update_response.subscription_id,
                    symbol=symbol,
                    timeframe=timeframe,
                    enable_dom=request.enable_dom,
                    enable_ticker=request.enable_ticker,
                    enable_bars=request.enable_bars,
                    sec_type=request.sec_type,
                    exchange=request.exchange,
                    currency=request.currency,
                    local_symbol=request.local_symbol,
                    started_at=datetime.now(timezone.utc),
                    metadata=dict(metadata),
                    ref_count=0,
                    owners={owner_id: owner_state},
                )
                self._records[key] = record
                self._subscription_index[record.subscription_id] = key
                created = True
            else:
                self._subscription_index.setdefault(record.subscription_id, key)
                metadata = dict(record.metadata)
                if timeframe and metadata.get("timeframe") != timeframe:
                    metadata["timeframe"] = timeframe
                requested_dom = "dom" in requested_features
                requested_ticker = "ticker" in requested_features
                requested_bars = "bars" in requested_features
                new_dom = record.enable_dom or requested_dom
                new_ticker = record.enable_ticker or requested_ticker
                new_bars = record.enable_bars or requested_bars

                owner_state = record.owners.get(owner_id)
                needs_registration = owner_state is None or owner_state.reference_count == 0
                requires_update = (
                    new_dom != record.enable_dom
                    or new_ticker != record.enable_ticker
                    or new_bars != record.enable_bars
                    or metadata != record.metadata
                )

                if requires_update or needs_registration:
                    request = MarketDataSubscriptionStartRequest(
                        subscription_id=record.subscription_id,
                        owner_id=owner_id,
                        source=owner_id,
                        symbol=record.symbol,
                        sec_type=record.sec_type,
                        exchange=record.exchange,
                        currency=record.currency,
                        local_symbol=record.local_symbol,
                        enable_dom=new_dom,
                        enable_ticker=new_ticker,
                        enable_bars=new_bars,
                        dom_throttle_seconds=_DOM_THROTTLE_SECONDS,
                        ticker_throttle_seconds=_TICKER_THROTTLE_SECONDS,
                        bar_throttle_seconds=_BAR_THROTTLE_SECONDS,
                        metadata=metadata or None,
                    )
                    update_response = await self._client.start_subscription(request)
                    record.enable_dom = request.enable_dom
                    record.enable_ticker = request.enable_ticker
                    record.enable_bars = request.enable_bars
                    record.metadata = metadata
                    if timeframe and record.timeframe != timeframe:
                        record.timeframe = timeframe
                owner_state = record.owners.setdefault(owner_id, OwnerStreamState())
                owner_state.add_reference(
                    enable_dom=requested_dom,
                    enable_ticker=requested_ticker,
                    enable_bars=requested_bars,
                    metadata=metadata,
                )
                (
                    record.enable_dom,
                    record.enable_ticker,
                    record.enable_bars,
                ) = _aggregate_owner_states(record.owners)

            self._register_client_topics(client_id, key, canonical_topics)
            record.ref_count += self._register_client_key(client_id, key)

        if update_response is not None:
            self._apply_response_snapshots(record, update_response)
            self._apply_response_subscribers(record, update_response)
            self._apply_response_features(record, update_response)
            self._store_template(record.symbol, record)

            snapshots, missing_features = self._collect_snapshots(
                record, requested_features
            )

        if missing_features:
            fetched = await self._fetch_missing_snapshots(record, missing_features)
            async with self._lock:
                record = self._records[key]
                snapshots.update(fetched)
                self._update_record_snapshots(record, fetched)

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

        self._synchronise_feature_toggles(record)

        return SubscriptionDetails(
            record=record,
            topics=set(topic_map.keys()),
            snapshots=snapshots,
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
        """Release subscriptions when the client unsubscribes from topics."""

        requested_topic_map = _extract_relevant_topic_map(topics)
        if not requested_topic_map:
            return []

        canonical_topics = set(requested_topic_map.keys())

        owner_id = self._owner_id(client_id)
        to_release: list[tuple[str, str]] = []
        async with self._lock:
            client_topics = self._client_topics.get(client_id)
            if not client_topics:
                return []

            impacted_keys: set[SubscriptionKey] = set()
            for topic in canonical_topics:
                keys = client_topics.pop(topic, None)
                if not keys:
                    continue
                impacted_keys.update(keys)

            if not client_topics:
                self._client_topics.pop(client_id, None)

            client_keys = self._client_keys.get(client_id)
            if client_keys is None:
                return []

            for key in impacted_keys:
                if key not in client_keys:
                    continue
                still_has_topic = any(
                    key in keys for keys in client_topics.values()
                )
                if still_has_topic:
                    continue
                client_keys.discard(key)
                record = self._records.get(key)
                if record is None:
                    continue
                owner_removed = False
                owner_state = record.owners.get(owner_id)
                if owner_state is not None:
                    removed = owner_state.remove_reference()
                    if removed is not None:
                        if owner_state.is_empty:
                            record.owners.pop(owner_id, None)
                            owner_removed = True
                        else:
                            record.owners[owner_id] = owner_state
                if record.ref_count > 0:
                    record.ref_count -= 1
                if record.owners:
                    (
                        record.enable_dom,
                        record.enable_ticker,
                        record.enable_bars,
                    ) = _aggregate_owner_states(record.owners)
                else:
                    record.enable_dom = False
                    record.enable_ticker = False
                    record.enable_bars = False
                release_subscription = owner_removed
                if record.ref_count <= 0 and not record.owners:
                    self._records.pop(key, None)
                    self._subscription_index.pop(record.subscription_id, None)
                    release_subscription = True
                if release_subscription:
                    to_release.append((record.subscription_id, owner_id))

            if not client_keys:
                self._client_keys.pop(client_id, None)

        await self._stop_subscriptions(to_release)
        return [subscription_id for subscription_id, _ in to_release]

    async def release_client(self, client_id: str) -> None:
        """Release all subscriptions associated with a disconnected client."""

        owner_id = self._owner_id(client_id)
        to_release: list[tuple[str, str]] = []
        async with self._lock:
            keys = self._client_keys.pop(client_id, set())
            self._client_topics.pop(client_id, None)
            for key in keys:
                record = self._records.get(key)
                if record is None:
                    continue
                owner_removed = False
                owner_state = record.owners.get(owner_id)
                if owner_state is not None:
                    removed = owner_state.remove_reference()
                    if removed is not None:
                        if owner_state.is_empty:
                            record.owners.pop(owner_id, None)
                            owner_removed = True
                        else:
                            record.owners[owner_id] = owner_state
                if record.ref_count > 0:
                    record.ref_count -= 1
                if record.owners:
                    (
                        record.enable_dom,
                        record.enable_ticker,
                        record.enable_bars,
                    ) = _aggregate_owner_states(record.owners)
                else:
                    record.enable_dom = False
                    record.enable_ticker = False
                    record.enable_bars = False
                release_subscription = owner_removed
                if record.ref_count <= 0 and not record.owners:
                    self._records.pop(key, None)
                    self._subscription_index.pop(record.subscription_id, None)
                    release_subscription = True
                if release_subscription:
                    to_release.append((record.subscription_id, owner_id))

        await self._stop_subscriptions(to_release)

    async def update_snapshots(
        self, subscription_id: str, snapshots: Mapping[str, Any]
    ) -> None:
        """Update cached snapshots for an active subscription."""

        async with self._lock:
            key = self._subscription_index.get(subscription_id)
            if key is None:
                return
            record = self._records.get(key)
            if record is None:
                return
            self._update_record_snapshots(record, snapshots)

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
            clone.snapshots = _clone_snapshot_map(record.snapshots)
            clone.subscribers = [
                _normalize_subscriber_entry(entry) for entry in record.subscribers
            ]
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

    async def _stop_subscriptions(
        self, releases: Sequence[tuple[str, str]]
    ) -> None:
        for subscription_id, owner_id in releases:
            try:
                request = MarketDataSubscriptionStopRequest(
                    subscription_id=subscription_id,
                    owner_id=owner_id,
                    source=owner_id,
                    enable_dom=False,
                    enable_ticker=False,
                    enable_bars=False,
                )
                await self._client.stop_subscription(request)
                LOGGER.info(
                    "Stopped market data subscription %s for owner %s",
                    subscription_id,
                    owner_id,
                )
            except MarketDataServiceError as exc:
                LOGGER.warning(
                    "Failed to stop market data subscription %s: %s",
                    subscription_id,
                    exc,
                )

    def _collect_snapshots(
        self,
        record: SubscriptionRecord,
        requested_features: set[str],
    ) -> tuple[dict[str, Any], set[str]]:
        snapshots: dict[str, Any] = {}
        missing: set[str] = set()

        for feature in requested_features:
            entry = record.snapshots.get(feature)
            if entry is None:
                missing.add(feature)
                continue
            snapshots[feature] = _clone_snapshot_value(entry)

        metadata_entry = record.snapshots.get("metadata")
        if metadata_entry is not None:
            snapshots["metadata"] = _clone_snapshot_value(metadata_entry)

        if "bars" in requested_features:
            historical = record.snapshots.get("historical")
            if historical is not None:
                snapshots["historical"] = _clone_snapshot_value(historical)

        for key, value in record.snapshots.items():
            if key in snapshots:
                continue
            if key in requested_features:
                continue
            if key == "historical" and "bars" not in requested_features:
                continue
            snapshots[key] = _clone_snapshot_value(value)

        return snapshots, missing

    async def _fetch_missing_snapshots(
        self,
        record: SubscriptionRecord,
        missing_features: set[str],
    ) -> dict[str, Any]:
        results: dict[str, Any] = {}
        subscription_id = record.subscription_id
        try:
            if "dom" in missing_features:
                dom = await self._client.fetch_latest_dom(subscription_id)
                dom_payload = dom.model_dump()
                dom_metadata = dom_payload.pop("metadata", None)
                entry: dict[str, Any] = {"payload": dom_payload}
                if isinstance(dom_metadata, Mapping):
                    entry["metadata"] = dict(dom_metadata)
                results["dom"] = entry
            if "ticker" in missing_features:
                ticker = await self._client.fetch_latest_ticker(subscription_id)
                ticker_payload = ticker.model_dump()
                ticker_metadata = ticker_payload.pop("metadata", None)
                entry = {"payload": ticker_payload}
                if isinstance(ticker_metadata, Mapping):
                    entry["metadata"] = dict(ticker_metadata)
                results["ticker"] = entry
            if "bars" in missing_features:
                bar = await self._client.fetch_latest_bar(subscription_id)
                bar_payload = bar.model_dump()
                bar_metadata = bar_payload.pop("metadata", None)
                entry = {"payload": bar_payload}
                if isinstance(bar_metadata, Mapping):
                    entry["metadata"] = dict(bar_metadata)
                results["bars"] = entry
        except MarketDataServiceError as exc:
            LOGGER.debug(
                "Failed to fetch snapshot for subscription %s: %s",
                subscription_id,
                exc,
            )
        return results

    def _apply_response_snapshots(
        self,
        record: SubscriptionRecord,
        response: MarketDataSubscriptionResponse,
    ) -> None:
        snapshot_payload: dict[str, Any] = {}
        streams = response.streams or {}
        if isinstance(streams, Mapping):
            try:
                normalized_streams = _normalize_snapshot_payload(streams)
            except Exception:  # pragma: no cover - defensive against serialization bugs
                normalized_streams = {}
        else:
            normalized_streams = {}
        snapshot_payload.update(normalized_streams)
        if snapshot_payload:
            self._update_record_snapshots(record, snapshot_payload)

    def _apply_response_subscribers(
        self,
        record: SubscriptionRecord,
        response: MarketDataSubscriptionResponse,
    ) -> None:
        try:
            subscriber_entries = [
                entry.model_dump()
                if isinstance(entry, MarketDataSubscriptionSubscriber)
                else entry
                for entry in response.subscribers
            ]
        except Exception:
            subscriber_entries = list(response.subscribers or [])
        record.subscribers = _normalize_subscribers(subscriber_entries)

    def _apply_response_features(
        self,
        record: SubscriptionRecord,
        response: MarketDataSubscriptionResponse,
    ) -> None:
        features = getattr(response, "features", None)
        if isinstance(features, Mapping):
            record.features = _clone_snapshot_value(features)
            dom_state = features.get("dom")
            if isinstance(dom_state, Mapping) and "enabled" in dom_state:
                record.enable_dom = bool(dom_state.get("enabled"))
            ticker_state = features.get("ticker")
            if isinstance(ticker_state, Mapping) and "enabled" in ticker_state:
                record.enable_ticker = bool(ticker_state.get("enabled"))
            bar_state = features.get("bars")
            if isinstance(bar_state, Mapping) and "enabled" in bar_state:
                record.enable_bars = bool(bar_state.get("enabled"))
        elif features:
            record.features = _clone_snapshot_value(features)

        self._synchronise_feature_toggles(record)

    def _synchronise_feature_toggles(self, record: SubscriptionRecord) -> None:
        """Ensure feature toggles mirror the latest enablement state."""

        features: dict[str, Any] = {}
        if isinstance(record.features, Mapping):
            for key, value in record.features.items():
                if isinstance(value, Mapping):
                    features[key] = dict(value)
                else:
                    features[key] = value
        for stream_name, attr in (
            ("dom", "enable_dom"),
            ("ticker", "enable_ticker"),
            ("bars", "enable_bars"),
        ):
            enabled_flag = bool(getattr(record, attr))
            entry = features.get(stream_name)
            if isinstance(entry, Mapping):
                updated = dict(entry)
                updated["enabled"] = enabled_flag
            else:
                updated = {"enabled": enabled_flag}
            features[stream_name] = updated
        record.features = features

    def _update_record_snapshots(
        self,
        record: SubscriptionRecord,
        snapshots: Mapping[str, Any],
    ) -> None:
        if hasattr(snapshots, "model_dump") and callable(
            getattr(snapshots, "model_dump")
        ):
            try:
                snapshots = snapshots.model_dump(mode="python", exclude_none=True)
            except TypeError:
                snapshots = snapshots.model_dump()  # type: ignore[assignment]
        if not isinstance(snapshots, Mapping):
            return
        normalized = _normalize_snapshot_payload(snapshots)
        if not normalized:
            return
        record.snapshots.update(normalized)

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
                enable_dom=record.enable_dom,
                enable_ticker=record.enable_ticker,
                enable_bars=record.enable_bars,
                metadata=dict(record.metadata),
                subscribers=[
                    _normalize_subscriber_entry(entry) for entry in record.subscribers
                ],
                features=_clone_snapshot_value(record.features)
                if record.features
                else {},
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
