"""Utilities for bootstrapping market data subscriptions during service startup."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Dict, Iterable, Mapping, MutableMapping

from ...server.market_data import (
    MarketDataServiceClient,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
)

__all__ = ["SubscriptionThrottles", "MarketDataBootstrapper"]


LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class SubscriptionThrottles:
    """Feature flags and throttle overrides for market data subscriptions."""

    enable_dom: bool = False
    enable_ticker: bool = True
    enable_bars: bool = False
    dom_throttle_seconds: float | None = None
    ticker_throttle_seconds: float | None = None
    bar_throttle_seconds: float | None = None

    def merged_with(self, other: "SubscriptionThrottles") -> "SubscriptionThrottles":
        """Combine two throttle configurations, preferring more permissive values."""

        return SubscriptionThrottles(
            enable_dom=self.enable_dom or other.enable_dom,
            enable_ticker=self.enable_ticker or other.enable_ticker,
            enable_bars=self.enable_bars or other.enable_bars,
            dom_throttle_seconds=_merge_seconds(
                self.dom_throttle_seconds, other.dom_throttle_seconds
            ),
            ticker_throttle_seconds=_merge_seconds(
                self.ticker_throttle_seconds, other.ticker_throttle_seconds
            ),
            bar_throttle_seconds=_merge_seconds(
                self.bar_throttle_seconds, other.bar_throttle_seconds
            ),
        )


@dataclass(slots=True)
class _SubscriptionRecord:
    """Bookkeeping for a managed market data subscription."""

    subscription_id: str
    owner_id: str
    symbol: str
    timeframe: str | None
    throttles: SubscriptionThrottles
    metadata: Dict[str, str]
    ref_count: int = 0


@dataclass(slots=True, frozen=True)
class _SubscriptionKey:
    """Lookup key combining the logical owner, symbol and timeframe."""

    owner_id: str
    symbol: str
    timeframe: str | None


def _merge_seconds(
    existing: float | None, requested: float | None
) -> float | None:
    if existing is None:
        return requested
    if requested is None:
        return existing
    return requested if requested < existing else existing


class MarketDataBootstrapper:
    """Ensure required market data subscriptions are available for a service."""

    def __init__(
        self,
        client: MarketDataServiceClient,
        *,
        owns_client: bool = True,
    ) -> None:
        self._client = client
        self._owns_client = owns_client
        self._lock = asyncio.Lock()
        self._records: MutableMapping[_SubscriptionKey, _SubscriptionRecord] = {}
        self._subscription_index: MutableMapping[str, _SubscriptionKey] = {}

    @property
    def client(self) -> MarketDataServiceClient:
        """Expose the underlying market data client."""

        return self._client

    async def ensure_subscription(
        self,
        owner_id: str,
        *,
        symbol: str,
        timeframe: str | None,
        throttles: SubscriptionThrottles,
        metadata: Mapping[str, str] | None = None,
    ) -> MarketDataSubscriptionResponse:
        """Ensure a subscription exists for the requested symbol/timeframe."""

        if not (throttles.enable_dom or throttles.enable_ticker or throttles.enable_bars):
            raise ValueError("At least one market data stream must be enabled")

        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(owner_id, normalized_symbol, timeframe)
        base_metadata = {"owner": owner_id}
        if timeframe:
            base_metadata["timeframe"] = timeframe
        if metadata:
            base_metadata.update({k: v for k, v in metadata.items() if v is not None})

        async with self._lock:
            record = self._records.get(key)
            if record is None:
                request = MarketDataSubscriptionStartRequest(
                    symbol=symbol,
                    enable_dom=throttles.enable_dom,
                    enable_ticker=throttles.enable_ticker,
                    enable_bars=throttles.enable_bars,
                    dom_throttle_seconds=throttles.dom_throttle_seconds,
                    ticker_throttle_seconds=throttles.ticker_throttle_seconds,
                    bar_throttle_seconds=throttles.bar_throttle_seconds,
                    metadata=base_metadata or None,
                )
                response = await self._client.start_subscription(request)
                record = _SubscriptionRecord(
                    subscription_id=response.subscription_id,
                    owner_id=owner_id,
                    symbol=symbol,
                    timeframe=timeframe,
                    throttles=throttles,
                    metadata=dict(base_metadata),
                    ref_count=1,
                )
                self._records[key] = record
                self._subscription_index[response.subscription_id] = key
                return response

            merged = record.throttles.merged_with(throttles)
            requires_update = (
                merged != record.throttles or record.metadata != dict(base_metadata)
            )
            record.ref_count += 1
            if requires_update:
                request = MarketDataSubscriptionStartRequest(
                    subscription_id=record.subscription_id,
                    symbol=record.symbol,
                    enable_dom=merged.enable_dom,
                    enable_ticker=merged.enable_ticker,
                    enable_bars=merged.enable_bars,
                    dom_throttle_seconds=merged.dom_throttle_seconds,
                    ticker_throttle_seconds=merged.ticker_throttle_seconds,
                    bar_throttle_seconds=merged.bar_throttle_seconds,
                    metadata=base_metadata or None,
                )
                response = await self._client.start_subscription(request)
                record.throttles = merged
                record.metadata = dict(base_metadata)
                if record.timeframe != timeframe:
                    record.timeframe = timeframe
                return response

            return MarketDataSubscriptionResponse(
                subscription_id=record.subscription_id,
                historical_bars=[],
                latest_bar=None,
                latest_dom=None,
                latest_ticker=None,
            )

    async def release_subscription(
        self,
        owner_id: str,
        *,
        symbol: str,
        timeframe: str | None,
    ) -> None:
        """Decrease the reference count and stop when no consumers remain."""

        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(owner_id, normalized_symbol, timeframe)

        async with self._lock:
            record = self._records.get(key)
            if record is None:
                return
            record.ref_count -= 1
            if record.ref_count > 0:
                return
            self._records.pop(key, None)
            self._subscription_index.pop(record.subscription_id, None)

        try:
            await self._client.stop_subscription(
                MarketDataSubscriptionStopRequest(
                    subscription_id=record.subscription_id
                )
            )
        except Exception:  # pragma: no cover - defensive cleanup
            LOGGER.exception(
                "Failed to stop market data subscription %s", record.subscription_id
            )

    async def aclose(self) -> None:
        """Release the underlying HTTP client if owned by the helper."""

        if not self._owns_client:
            return
        try:
            await self._client.aclose()
        except Exception:  # pragma: no cover - defensive cleanup
            LOGGER.exception("Failed to close market data client")

    async def active_subscriptions(self) -> Iterable[str]:
        """Return subscription identifiers managed by the helper."""

        async with self._lock:
            return tuple(record.subscription_id for record in self._records.values())
