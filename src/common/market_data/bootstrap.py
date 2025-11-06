"""Utilities for bootstrapping market data subscriptions for internal services."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Collection, FrozenSet, Mapping, TypeVar

import httpx

from src.server.market_data import (
    MarketDataServiceClient,
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
    MarketDataSubscriptionStartRequest,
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

        metadata_payload: dict[str, str] = {"owner_id": owner_id}
        if timeframe:
            metadata_payload["timeframe"] = timeframe
        if metadata:
            for meta_key, value in metadata.items():
                if value is None:
                    continue
                metadata_payload[str(meta_key)] = str(value)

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

                async def _restart() -> _T:
                    request = MarketDataSubscriptionStartRequest(
                        subscription_id=record.subscription_id,
                        owner_id=owner_id,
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
                        metadata={"owner_id": owner_id, "timeframe": timeframe}
                        if timeframe
                        else {"owner_id": owner_id},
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

        async def _stop() -> _T:
            try:
                return await self._client.stop_subscription(
                    restore_record.subscription_id, owner_id=owner_id
                )
            except TypeError as exc:  # pragma: no cover - legacy clients without owner kwarg
                message = str(exc)
                if "owner_id" not in message:
                    raise
                return await self._client.stop_subscription(
                    restore_record.subscription_id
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
