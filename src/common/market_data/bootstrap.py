"""Utilities for bootstrapping market data subscriptions for internal services."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Awaitable, Callable, Mapping

import httpx

from src.server.market_data import (
    MarketDataServiceClient,
    MarketDataSubscriptionStartRequest,
)

__all__ = ["MarketDataSubscriptionBootstrapper"]


@dataclass(slots=True, frozen=True)
class _SubscriptionKey:
    """Internal key used to deduplicate subscriptions per owner."""

    owner_id: str
    symbol: str
    timeframe: str | None


@dataclass(slots=True)
class _SubscriptionRecord:
    """Track active subscriptions and local reference counts."""

    subscription_id: str
    count: int = 0


class MarketDataSubscriptionBootstrapper:
    """Ensure downstream market data subscriptions are provisioned when needed."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        client: MarketDataServiceClient | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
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

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        """Update the resolver used to refresh the market data base URL."""

        with contextlib.suppress(AttributeError):
            self._client.set_base_url_resolver(resolver)

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles: Mapping[str, float | None],
        metadata: Mapping[str, str] | None = None,
    ) -> str:
        """Create a market data subscription if it does not already exist."""

        normalized_symbol = symbol.strip().upper()
        subscription_key = _SubscriptionKey(
            owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe
        )

        async with self._lock:
            record = self._subscriptions.get(subscription_key)
            if record is not None:
                record.count += 1
                return record.subscription_id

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
                symbol=normalized_symbol,
                enable_dom=enable_dom,
                enable_ticker=enable_ticker,
                enable_bars=enable_bars,
                dom_throttle_seconds=throttles.get("dom"),
                ticker_throttle_seconds=throttles.get("ticker"),
                bar_throttle_seconds=throttles.get("bar", throttles.get("bars")),
                metadata=metadata_payload,
            )

            response = await self._client.start_subscription(request)
            subscription_id = response.subscription_id
            status = getattr(response, "status", None)
            if status is not None and status.lower() == "attached":
                # Defensive: ensure counters stay consistent even if server reuses streams.
                record = self._subscriptions.get(subscription_key)
                if record is not None:
                    record.count += 1
                    return record.subscription_id
            self._subscriptions[subscription_key] = _SubscriptionRecord(
                subscription_id=subscription_id, count=1
            )
            return subscription_id

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> None:
        """Release a previously ensured subscription if it exists."""

        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe)

        async with self._lock:
            record = self._subscriptions.get(key)
            if record is None:
                return
            if record.count > 1:
                record.count -= 1
                return
            self._subscriptions.pop(key, None)
            subscription_id = record.subscription_id

        await self._client.stop_subscription(subscription_id)

    async def aclose(self) -> None:
        """Close the underlying HTTP client when the bootstrapper owns it."""

        if self._owns_client:
            await self._client.aclose()

