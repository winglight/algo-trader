"""Utilities for bootstrapping market data subscriptions for internal services."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Collection, FrozenSet, Mapping, TypeVar

import httpx

from src.server.market_data import (
    MarketDataServiceClient,
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
)

__all__ = [
    "MarketDataSubscriptionBootstrapper",
    "RetryPolicy",
    "SubscriptionEnsureResult",
    "SubscriptionReleaseResult",
]


@dataclass(slots=True, frozen=True)
class _SubscriptionKey:
    """Internal key used to deduplicate subscriptions per owner."""

    owner_id: str
    symbol: str
    timeframe: str | None


_T = TypeVar("_T")


_STREAM_FRIENDLY_NAMES: Mapping[str, str] = {
    "dom": "Depth of Market",
    "ticker": "Ticker Quotes",
    "bar": "Bar Data",
}


def _normalise_stream_name(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"bar", "bars", "candle", "candles"}:
        return "bar"
    if text in {"dom", "depth", "order_book", "book"}:
        return "dom"
    if text in {"ticker", "tick", "ticks"}:
        return "ticker"
    return text


def _normalise_streams(streams: Collection[str] | None) -> FrozenSet[str]:
    if not streams:
        return frozenset()
    normalised = {
        stream
        for stream in (_normalise_stream_name(value) for value in streams)
        if stream
    }
    return frozenset(normalised)


def _build_subscriber_entry(
    owner_id: str,
    timeframe: str | None,
    streams: Collection[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "owner_id": owner_id,
    }
    if streams:
        normalised_streams = {
            stream
            for stream in (_normalise_stream_name(value) for value in streams)
            if stream
        }
        if normalised_streams:
            entry["streams"] = sorted(normalised_streams)
    if timeframe:
        entry["timeframe"] = timeframe
    if metadata:
        normalised_metadata = {
            str(key): str(value)
            for key, value in metadata.items()
            if value is not None
        }
        if normalised_metadata:
            entry["metadata"] = normalised_metadata
    return entry


def _normalise_subscriber_entries(
    value: object,
    owner_id: str,
    timeframe: str | None,
    default_streams: FrozenSet[str],
    *,
    assign_default_streams: bool = True,
) -> list[dict[str, Any]]:
    if isinstance(value, (str, bytes)):
        return []
    if not isinstance(value, Collection):
        return []
    entries: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            continue
        entry: dict[str, Any] = {}
        raw_owner = raw.get("owner_id") or raw.get("ownerId")
        owner_text = str(raw_owner).strip() if raw_owner is not None else ""
        if owner_text:
            entry["owner_id"] = owner_text
        raw_timeframe = raw.get("timeframe")
        timeframe_text = str(raw_timeframe).strip() if raw_timeframe else ""
        if timeframe_text:
            entry["timeframe"] = timeframe_text
        raw_streams = raw.get("streams")
        if raw_streams is not None:
            normalised_streams = _normalise_streams(
                raw_streams if isinstance(raw_streams, Collection) else [raw_streams]
            )
            if normalised_streams:
                entry["streams"] = sorted(normalised_streams)
        raw_metadata = raw.get("metadata")
        if isinstance(raw_metadata, Mapping):
            metadata_payload = {
                str(key): str(value)
                for key, value in raw_metadata.items()
                if value is not None
            }
            if metadata_payload:
                entry["metadata"] = metadata_payload
        for key, value in raw.items():
            if key in {"owner_id", "ownerId", "timeframe", "streams", "metadata"}:
                continue
            if value is None:
                continue
            entry[str(key)] = str(value)
        if "owner_id" not in entry and owner_id:
            entry["owner_id"] = owner_id
        if timeframe and "timeframe" not in entry:
            entry["timeframe"] = timeframe
        if assign_default_streams and "streams" not in entry:
            entry["streams"] = sorted(default_streams)
        entries.append(entry)
    return entries


def _append_unique_entry(
    entries: list[dict[str, Any]], candidate: dict[str, Any]
) -> None:
    for existing in entries:
        if existing == candidate:
            return
    entries.append(candidate)


def _compose_metadata_payload(
    owner_id: str,
    timeframe: str | None,
    streams: FrozenSet[str],
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"owner_id": owner_id}
    if timeframe:
        payload["timeframe"] = timeframe

    canonical_streams = {stream for stream in streams}
    stream_overrides: dict[str, dict[str, Any]] = {}
    subscribers: list[dict[str, Any]] = []
    per_stream_subscribers: dict[str, list[dict[str, Any]]] = {
        stream: [] for stream in canonical_streams
    }
    extra_metadata: dict[str, Any] = {}

    if metadata:
        for raw_key, value in metadata.items():
            if value is None:
                continue
            if raw_key == "subscribers":
                subscribers.extend(
                    _normalise_subscriber_entries(
                        value, owner_id, timeframe, streams
                    )
                )
                continue
            stream_key = _normalise_stream_name(raw_key)
            if stream_key in canonical_streams and isinstance(value, Mapping):
                stream_overrides[stream_key] = dict(value)
                raw_subscribers = value.get("subscribers")
                if raw_subscribers is not None:
                    per_stream_subscribers.setdefault(stream_key, []).extend(
                        _normalise_subscriber_entries(
                            raw_subscribers,
                            owner_id,
                            timeframe,
                            frozenset({stream_key}),
                            assign_default_streams=False,
                        )
                    )
                continue
            extra_metadata[str(raw_key)] = value

    if extra_metadata:
        for key, value in extra_metadata.items():
            key_text = str(key)
            if isinstance(value, Mapping):
                payload[key_text] = {
                    str(sub_key): (
                        list(sub_value)
                        if isinstance(sub_value, (list, tuple, set))
                        else (
                            dict(sub_value)
                            if isinstance(sub_value, Mapping)
                            else str(sub_value)
                        )
                    )
                    for sub_key, sub_value in value.items()
                    if sub_value is not None
                }
            elif isinstance(value, (list, tuple, set)):
                payload[key_text] = [item for item in value]
            else:
                payload[key_text] = str(value)

    default_metadata = {
        str(key): str(value)
        for key, value in extra_metadata.items()
        if value is not None and not isinstance(value, (Mapping, list, tuple, set))
    }
    default_entry = _build_subscriber_entry(
        owner_id,
        timeframe,
        streams,
        default_metadata if default_metadata else None,
    )
    _append_unique_entry(subscribers, default_entry)

    for entry in list(subscribers):
        stream_list = entry.get("streams")
        if stream_list:
            target_streams = {
                stream
                for stream in (
                    _normalise_stream_name(value) for value in stream_list
                )
                if stream in canonical_streams
            }
        else:
            target_streams = canonical_streams
        for stream in target_streams:
            stream_entry = dict(entry)
            stream_entry.pop("streams", None)
            _append_unique_entry(per_stream_subscribers.setdefault(stream, []), stream_entry)

    for stream, overrides in stream_overrides.items():
        raw_stream_subscribers = overrides.get("subscribers")
        if raw_stream_subscribers is not None:
            overrides = dict(overrides)
            overrides.pop("subscribers", None)
        stream_overrides[stream] = overrides

    stream_payloads: dict[str, dict[str, Any]] = {}
    for stream in canonical_streams:
        block = dict(stream_overrides.get(stream, {}))
        friendly_name = _STREAM_FRIENDLY_NAMES.get(stream)
        if friendly_name and not block.get("friendly_name"):
            block["friendly_name"] = friendly_name
        entries = per_stream_subscribers.get(stream, [])
        if entries:
            block["subscribers"] = entries
        stream_payloads[stream] = block

    if subscribers:
        payload["subscribers"] = subscribers

    for stream, block in stream_payloads.items():
        metadata_key = "bars" if stream == "bar" else stream
        payload[metadata_key] = block
        if stream == "bar":
            payload.setdefault("bar", block)

    return payload


def _select_throttles(
    streams: FrozenSet[str], throttles: Mapping[str, float | None]
) -> Mapping[str, float | None]:
    if not throttles:
        return {}
    return {stream: throttles.get(stream) for stream in streams if stream in throttles}


def _normalise_channels(channels: Mapping[str, str] | None) -> Mapping[str, str]:
    if not channels:
        return {}
    normalised: dict[str, str] = {}
    for stream_name, channel in channels.items():
        stream = _normalise_stream_name(stream_name)
        if not stream:
            continue
        if channel is None:
            continue
        text = str(channel).strip()
        if not text:
            continue
        normalised[stream] = text
    return normalised


def _select_channels(
    streams: FrozenSet[str], channels: Mapping[str, str] | None
) -> Mapping[str, str]:
    if not channels:
        return {}
    return {
        stream: channels[stream]
        for stream in streams
        if stream in channels and channels[stream]
    }


def _throttles_match(
    expected: Mapping[str, float | None],
    candidate: Mapping[str, float | None],
    streams: FrozenSet[str],
) -> bool:
    if not streams:
        return True
    for stream in streams:
        if expected.get(stream) != candidate.get(stream):
            return False
    return True


def _channels_match(
    expected: Mapping[str, str],
    candidate: Mapping[str, str],
    streams: FrozenSet[str],
) -> bool:
    if not streams:
        return True
    for stream in streams:
        expected_value = expected.get(stream)
        candidate_value = candidate.get(stream)
        if (expected_value or "") != (candidate_value or ""):
            return False
    return True


@dataclass(slots=True)
class _SubscriptionRecord:
    """Track active subscriptions, streams and local reference counts."""

    subscription_id: str
    count: int = 0
    streams: FrozenSet[str] = field(default_factory=frozenset)
    throttles: Mapping[str, float | None] = field(default_factory=dict)
    channels: Mapping[str, str] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class RetryPolicy:
    """Simple retry policy with exponential backoff."""

    max_attempts: int = 3
    initial_delay: float = 0.5
    backoff_multiplier: float = 2.0
    max_delay: float | None = 5.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.initial_delay < 0:
            raise ValueError("initial_delay must be non-negative")
        if self.backoff_multiplier < 1.0:
            raise ValueError("backoff_multiplier must be >= 1.0")
        if self.max_delay is not None and self.max_delay < 0:
            raise ValueError("max_delay must be non-negative when provided")

    def delay_for_attempt(self, attempt: int) -> float | None:
        """Return the delay (in seconds) before *attempt* + 1."""

        if attempt >= self.max_attempts:
            return None
        if self.max_attempts == 1:
            return None
        delay = self.initial_delay * (self.backoff_multiplier ** max(attempt - 1, 0))
        if self.max_delay is not None:
            delay = min(delay, self.max_delay)
        return max(delay, 0.0)


@dataclass(slots=True, frozen=True)
class SubscriptionEnsureResult:
    """Outcome returned when ensuring a market data subscription."""

    success: bool
    subscription_id: str | None
    attempts: int
    error: Exception | None = None
    enabled_streams: FrozenSet[str] = field(default_factory=frozenset)

    def __bool__(self) -> bool:  # pragma: no cover - convenience boolean conversion
        return self.success


@dataclass(slots=True, frozen=True)
class SubscriptionReleaseResult:
    """Outcome returned when releasing a market data subscription."""

    success: bool
    subscription_id: str | None
    attempts: int
    error: Exception | None = None
    enabled_streams: FrozenSet[str] = field(default_factory=frozenset)

    def __bool__(self) -> bool:  # pragma: no cover - convenience boolean conversion
        return self.success


class MarketDataSubscriptionBootstrapper:
    """Ensure downstream market data subscriptions are provisioned when needed."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        client: MarketDataServiceClient | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        effective_timeout: float | httpx.Timeout
        if timeout is None:
            effective_timeout = 20.0
        else:
            effective_timeout = timeout
        if client is None:
            self._client = MarketDataServiceClient(
                base_url,
                timeout=effective_timeout,
                base_url_resolver=base_url_resolver,
            )
        else:
            self._client = client
            if base_url_resolver is not None:
                with contextlib.suppress(AttributeError):
                    client.set_base_url_resolver(base_url_resolver)
        self._owns_client = client is None
        self._lock = asyncio.Lock()
        self._subscriptions: dict[_SubscriptionKey, _SubscriptionRecord] = {}
        self._retry_policy = retry_policy or RetryPolicy()

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        """Update the resolver used to refresh the market data base URL."""

        with contextlib.suppress(AttributeError):
            self._client.set_base_url_resolver(resolver)

    async def _execute_with_retry(
        self, operation: Callable[[], Awaitable[_T]]
    ) -> tuple[bool, _T | None, int, Exception | None]:
        """Execute *operation* with retry semantics."""

        policy = self._retry_policy
        attempts = 0
        last_error: Exception | None = None

        while attempts < policy.max_attempts:
            attempts += 1
            try:
                result = await operation()
            except MarketDataServiceUnavailable as exc:
                last_error = exc
                if not getattr(exc, "retryable", True) or attempts >= policy.max_attempts:
                    return False, None, attempts, exc
                delay = policy.delay_for_attempt(attempts)
                if delay:
                    await asyncio.sleep(delay)
                continue
            return True, result, attempts, None

        return False, None, attempts, last_error

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles: Mapping[str, float | None],
        *,
        streams: Collection[str],
        metadata: Mapping[str, str] | None = None,
        channels: Mapping[str, str] | None = None,
    ) -> SubscriptionEnsureResult:
        """Create or update a market data subscription."""

        normalized_symbol = symbol.strip().upper()
        subscription_key = _SubscriptionKey(
            owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe
        )
        requested_streams = _normalise_streams(streams)
        if not requested_streams:
            raise ValueError("At least one market data stream must be enabled")

        selected_throttles = _select_throttles(requested_streams, throttles)
        provided_channels = _normalise_channels(channels)
        selected_channels = dict(
            _select_channels(requested_streams, provided_channels)
        )

        metadata_payload = _compose_metadata_payload(
            owner_id, timeframe, requested_streams, metadata
        )

        async with self._lock:
            record = self._subscriptions.get(subscription_key)
            if record is not None:
                if (
                    record.streams == requested_streams
                    and _throttles_match(record.throttles, selected_throttles, requested_streams)
                    and _channels_match(record.channels, selected_channels, requested_streams)
                ):
                    record.count += 1
                    return SubscriptionEnsureResult(
                        success=True,
                        subscription_id=record.subscription_id,
                        attempts=0,
                        enabled_streams=record.streams,
                    )

                async def _restart() -> _T:
                    request = MarketDataSubscriptionStartRequest(
                        subscription_id=record.subscription_id,
                        owner_id=owner_id,
                        source=owner_id,
                        symbol=normalized_symbol,
                        enable_dom="dom" in requested_streams,
                        enable_ticker="ticker" in requested_streams,
                        enable_bars="bar" in requested_streams,
                        dom_throttle_seconds=selected_throttles.get("dom"),
                        ticker_throttle_seconds=selected_throttles.get("ticker"),
                        bar_throttle_seconds=selected_throttles.get("bar"),
                        dom_channel=selected_channels.get("dom"),
                        ticker_channel=selected_channels.get("ticker"),
                        bar_channel=selected_channels.get("bar"),
                        metadata=metadata_payload,
                    )
                    return await self._client.start_subscription(request)

                success, response, attempts, error = await self._execute_with_retry(
                    _restart
                )
                if not success or response is None:
                    return SubscriptionEnsureResult(
                        success=False,
                        subscription_id=record.subscription_id,
                        attempts=attempts,
                        error=error,
                        enabled_streams=record.streams,
                    )

                subscription_id = getattr(response, "subscription_id", None)
                if isinstance(subscription_id, str) and subscription_id.strip():
                    record.subscription_id = subscription_id.strip()
                record.streams = requested_streams
                record.throttles = dict(selected_throttles)
                record.channels = dict(selected_channels)
                record.count += 1
                return SubscriptionEnsureResult(
                    success=True,
                    subscription_id=record.subscription_id,
                    attempts=attempts,
                    enabled_streams=record.streams,
                )

        async def _start() -> _T:
            request = MarketDataSubscriptionStartRequest(
                owner_id=owner_id,
                source=owner_id,
                symbol=normalized_symbol,
                enable_dom="dom" in requested_streams,
                enable_ticker="ticker" in requested_streams,
                enable_bars="bar" in requested_streams,
                dom_throttle_seconds=selected_throttles.get("dom"),
                ticker_throttle_seconds=selected_throttles.get("ticker"),
                bar_throttle_seconds=selected_throttles.get("bar"),
                dom_channel=selected_channels.get("dom"),
                ticker_channel=selected_channels.get("ticker"),
                bar_channel=selected_channels.get("bar"),
                metadata=metadata_payload,
            )
            return await self._client.start_subscription(request)

        success, response, attempts, error = await self._execute_with_retry(_start)
        if not success or response is None:
            return SubscriptionEnsureResult(
                success=False,
                subscription_id=None,
                attempts=attempts,
                error=error,
                enabled_streams=frozenset(),
            )

        subscription_id = getattr(response, "subscription_id", None)
        if not isinstance(subscription_id, str) or not subscription_id.strip():
            failure = RuntimeError("Market data service returned an empty subscription id")
            return SubscriptionEnsureResult(
                success=False,
                subscription_id=None,
                attempts=attempts,
                error=failure,
                enabled_streams=frozenset(),
            )

        subscription_id = subscription_id.strip()

        async with self._lock:
            record = self._subscriptions.setdefault(
                subscription_key,
                _SubscriptionRecord(subscription_id=subscription_id),
            )
            record.count += 1
            record.streams = requested_streams
            record.throttles = dict(selected_throttles)
            record.channels = dict(selected_channels)

        return SubscriptionEnsureResult(
            success=True,
            subscription_id=subscription_id,
            attempts=attempts,
            enabled_streams=requested_streams,
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        streams: Collection[str] | None = None,
        throttles: Mapping[str, float | None] | None = None,
        channels: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SubscriptionReleaseResult:
        """Release or downgrade a previously ensured subscription."""

        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(
            owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe
        )

        async with self._lock:
            record = self._subscriptions.get(key)
            if record is None:
                return SubscriptionReleaseResult(
                    success=True,
                    subscription_id=None,
                    attempts=0,
                )

            remaining_streams = record.streams
            if streams is not None:
                remaining_streams = _normalise_streams(streams)
            new_count = record.count - 1

            if new_count <= 0 or not remaining_streams:
                self._subscriptions.pop(key, None)
                subscription_id = record.subscription_id
                restore_record = _SubscriptionRecord(
                    subscription_id=subscription_id,
                    count=1,
                    streams=record.streams,
                    throttles=dict(record.throttles),
                    channels=dict(record.channels),
                )
            else:
                effective_throttles = throttles or record.throttles
                selected_throttles = _select_throttles(remaining_streams, effective_throttles)
                effective_channels = (
                    _normalise_channels(channels)
                    if channels is not None
                    else dict(record.channels)
                )
                selected_channels = dict(
                    _select_channels(remaining_streams, effective_channels)
                )
                needs_update = (
                    remaining_streams != record.streams
                    or not _throttles_match(record.throttles, selected_throttles, remaining_streams)
                    or not _channels_match(record.channels, selected_channels, remaining_streams)
                )
                if not needs_update:
                    record.count = new_count
                    return SubscriptionReleaseResult(
                        success=True,
                        subscription_id=record.subscription_id,
                        attempts=0,
                        enabled_streams=record.streams,
                    )

                metadata_payload = _compose_metadata_payload(
                    owner_id, timeframe, remaining_streams, metadata
                )

                async def _restart() -> _T:
                    request = MarketDataSubscriptionStartRequest(
                        subscription_id=record.subscription_id,
                        owner_id=owner_id,
                        source=owner_id,
                        symbol=normalized_symbol,
                        enable_dom="dom" in remaining_streams,
                        enable_ticker="ticker" in remaining_streams,
                        enable_bars="bar" in remaining_streams,
                        dom_throttle_seconds=selected_throttles.get("dom"),
                        ticker_throttle_seconds=selected_throttles.get("ticker"),
                        bar_throttle_seconds=selected_throttles.get("bar"),
                        dom_channel=selected_channels.get("dom"),
                        ticker_channel=selected_channels.get("ticker"),
                        bar_channel=selected_channels.get("bar"),
                        metadata=metadata_payload,
                    )
                    return await self._client.start_subscription(request)

                success, response, attempts, error = await self._execute_with_retry(
                    _restart
                )
                if not success or response is None:
                    return SubscriptionReleaseResult(
                        success=False,
                        subscription_id=record.subscription_id,
                        attempts=attempts,
                        error=error,
                        enabled_streams=record.streams,
                    )

                subscription_id = getattr(response, "subscription_id", None)
                if isinstance(subscription_id, str) and subscription_id.strip():
                    record.subscription_id = subscription_id.strip()
                record.count = new_count
                record.streams = remaining_streams
                record.throttles = dict(selected_throttles)
                record.channels = dict(selected_channels)
                return SubscriptionReleaseResult(
                    success=True,
                    subscription_id=record.subscription_id,
                    attempts=attempts,
                    enabled_streams=record.streams,
                )

        stop_request = MarketDataSubscriptionStopRequest(
            subscription_id=restore_record.subscription_id,
            owner_id=owner_id,
            source=owner_id,
            enable_dom=False,
            enable_ticker=False,
            enable_bars=False,
        )

        async def _stop() -> _T:
            try:
                return await self._client.stop_subscription(stop_request)
            except TypeError as exc:  # pragma: no cover - legacy clients without owner kwarg
                message = str(exc)
                if "owner_id" not in message:
                    raise
                return await self._client.stop_subscription(
                    restore_record.subscription_id,
                    owner_id=owner_id,
                    source=owner_id,
                )

        try:
            success, _, attempts, error = await self._execute_with_retry(_stop)
        except MarketDataServiceResponseError as exc:
            if exc.status_code == httpx.codes.NOT_FOUND:
                return SubscriptionReleaseResult(
                    success=True,
                    subscription_id=restore_record.subscription_id,
                    attempts=1,
                    enabled_streams=frozenset(),
                )
            async with self._lock:
                self._subscriptions.setdefault(key, restore_record)
            raise
        except Exception:
            async with self._lock:
                self._subscriptions.setdefault(key, restore_record)
            raise

        if success:
            return SubscriptionReleaseResult(
                success=True,
                subscription_id=restore_record.subscription_id,
                attempts=attempts,
                enabled_streams=frozenset(),
            )

        async with self._lock:
            if key not in self._subscriptions:
                self._subscriptions[key] = restore_record

        return SubscriptionReleaseResult(
            success=False,
            subscription_id=restore_record.subscription_id,
            attempts=attempts,
            error=error,
            enabled_streams=frozenset(),
        )

    async def refresh_dom_snapshot(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> Mapping[str, Any] | None:
        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe)
        async with self._lock:
            record = self._subscriptions.get(key)
            subscription_id = record.subscription_id if record is not None else None
        if subscription_id is None:
            return None

        async def _refresh() -> Mapping[str, Any]:
            response = await self._client.fetch_latest_dom(subscription_id)
            return response.model_dump()

        success, payload, _attempts, _error = await self._execute_with_retry(_refresh)
        if not success or payload is None:
            return None
        payload.setdefault("subscription_id", subscription_id)
        payload.setdefault("symbol", normalized_symbol)
        return payload

    async def refresh_bar_snapshot(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> Mapping[str, Any] | None:
        """Fetch the latest bar snapshot for an ensured subscription.

        Mirrors ``refresh_dom_snapshot`` but queries the bar endpoint.
        Returns ``None`` when no local subscription record exists.
        """
        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe)
        async with self._lock:
            record = self._subscriptions.get(key)
            subscription_id = record.subscription_id if record is not None else None
        if subscription_id is None:
            return None

        async def _refresh() -> Mapping[str, Any]:
            response = await self._client.fetch_latest_bar(subscription_id)
            return response.model_dump()

        success, payload, _attempts, _error = await self._execute_with_retry(_refresh)
        if not success or payload is None:
            return None
        payload.setdefault("subscription_id", subscription_id)
        payload.setdefault("symbol", normalized_symbol)
        return payload

    async def aclose(self) -> None:
        """Close the underlying HTTP client when the bootstrapper owns it."""

        if self._owns_client:
            await self._client.aclose()
