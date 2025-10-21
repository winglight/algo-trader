"""Utilities for bootstrapping market data subscriptions for internal services."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Awaitable, Callable, Mapping, TypeVar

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


@dataclass(slots=True)
class _SubscriptionRecord:
    """Track active subscriptions and local reference counts."""

    subscription_id: str
    count: int = 0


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

    def __bool__(self) -> bool:  # pragma: no cover - convenience boolean conversion
        return self.success


@dataclass(slots=True, frozen=True)
class SubscriptionReleaseResult:
    """Outcome returned when releasing a market data subscription."""

    success: bool
    subscription_id: str | None
    attempts: int
    error: Exception | None = None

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
        metadata: Mapping[str, str] | None = None,
    ) -> SubscriptionEnsureResult:
        """Create a market data subscription if it does not already exist."""

        normalized_symbol = symbol.strip().upper()
        subscription_key = _SubscriptionKey(
            owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe
        )

        async with self._lock:
            record = self._subscriptions.get(subscription_key)
            if record is not None:
                record.count += 1
                return SubscriptionEnsureResult(
                    success=True,
                    subscription_id=record.subscription_id,
                    attempts=0,
                )

            enable_dom = "dom" in throttles
            enable_ticker = "ticker" in throttles
            enable_bars = "bar" in throttles or "bars" in throttles

            if not (enable_dom or enable_ticker or enable_bars):
                raise ValueError("At least one market data stream must be enabled")

            metadata_payload: dict[str, str] = {"owner_id": owner_id}
            if timeframe:
                metadata_payload["timeframe"] = timeframe
            if metadata:
                for meta_key, value in metadata.items():
                    if value is None:
                        continue
                    metadata_payload[str(meta_key)] = str(value)

            request = MarketDataSubscriptionStartRequest(
                owner_id=owner_id,
                symbol=normalized_symbol,
                enable_dom=enable_dom,
                enable_ticker=enable_ticker,
                enable_bars=enable_bars,
                dom_throttle_seconds=throttles.get("dom"),
                ticker_throttle_seconds=throttles.get("ticker"),
                bar_throttle_seconds=throttles.get("bar", throttles.get("bars")),
                metadata=metadata_payload,
            )

            async def _start() -> _T:
                return await self._client.start_subscription(request)

            success, response, attempts, error = await self._execute_with_retry(_start)
            if not success or response is None:
                return SubscriptionEnsureResult(
                    success=False,
                    subscription_id=None,
                    attempts=attempts,
                    error=error,
                )

            subscription_id = getattr(response, "subscription_id", None)
            if not isinstance(subscription_id, str) or not subscription_id.strip():
                failure = RuntimeError(
                    "Market data service returned an empty subscription id"
                )
                return SubscriptionEnsureResult(
                    success=False,
                    subscription_id=None,
                    attempts=attempts,
                    error=failure,
                )

            subscription_id = subscription_id.strip()
            status = getattr(response, "status", None)
            if status is not None and isinstance(status, str):
                if status.lower() == "attached":
                    # Defensive: ensure counters stay consistent even if server reuses streams.
                    record = self._subscriptions.get(subscription_key)
                    if record is not None:
                        record.count += 1
                        return SubscriptionEnsureResult(
                            success=True,
                            subscription_id=record.subscription_id,
                            attempts=attempts,
                        )

            self._subscriptions[subscription_key] = _SubscriptionRecord(
                subscription_id=subscription_id, count=1
            )
            return SubscriptionEnsureResult(
                success=True,
                subscription_id=subscription_id,
                attempts=attempts,
            )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> SubscriptionReleaseResult:
        """Release a previously ensured subscription if it exists."""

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
            if record.count > 1:
                record.count -= 1
                return SubscriptionReleaseResult(
                    success=True,
                    subscription_id=record.subscription_id,
                    attempts=0,
                )
            self._subscriptions.pop(key, None)
            subscription_id = record.subscription_id

        async def _stop() -> _T:
            try:
                return await self._client.stop_subscription(
                    subscription_id, owner_id=owner_id
                )
            except TypeError as exc:  # pragma: no cover - legacy clients without owner kwarg
                message = str(exc)
                if "owner_id" not in message:
                    raise
                return await self._client.stop_subscription(subscription_id)

        try:
            success, _, attempts, error = await self._execute_with_retry(_stop)
        except MarketDataServiceResponseError as exc:
            if exc.status_code == httpx.codes.NOT_FOUND:
                return SubscriptionReleaseResult(
                    success=True,
                    subscription_id=subscription_id,
                    attempts=1,
                )
            async with self._lock:
                self._subscriptions.setdefault(
                    key,
                    _SubscriptionRecord(subscription_id=subscription_id, count=1),
                )
            raise
        except Exception:
            async with self._lock:
                self._subscriptions.setdefault(
                    key,
                    _SubscriptionRecord(subscription_id=subscription_id, count=1),
                )
            raise

        if success:
            return SubscriptionReleaseResult(
                success=True,
                subscription_id=subscription_id,
                attempts=attempts,
            )

        async with self._lock:
            if key not in self._subscriptions:
                self._subscriptions[key] = _SubscriptionRecord(
                    subscription_id=subscription_id, count=1
                )

        return SubscriptionReleaseResult(
            success=False,
            subscription_id=subscription_id,
            attempts=attempts,
            error=error,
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

    async def aclose(self) -> None:
        """Close the underlying HTTP client when the bootstrapper owns it."""

        if self._owns_client:
            await self._client.aclose()
