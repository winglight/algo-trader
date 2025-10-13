"""Market Data subscription orchestration built on top of IB client streams."""

from __future__ import annotations

import asyncio
import logging
import inspect
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping

from ..ib.client import IBAsyncClient
from ..ib.market_data import DOMLevel, DOMSnapshot, HistoricalBar, RealTimePrice
from ..redis_client.pubsub import PubSubChannel
from .config import MarketDataServiceSettings, MarketDataSubscription
from .persistence import ParquetPersistenceWorker

LOGGER = logging.getLogger(__name__)

__all__ = [
    "MarketDataServiceError",
    "SubscriptionNotFoundError",
    "MarketDataService",
]


class MarketDataServiceError(RuntimeError):
    """Base exception raised when coordinating subscriptions fails."""


class SubscriptionNotFoundError(MarketDataServiceError):
    """Raised when attempting to manage a subscription that is not registered."""


@dataclass(slots=True)
class _SubscriptionHandle:
    """Internal runtime representation of a single subscription."""

    service: "MarketDataService"
    config: MarketDataSubscription
    contract: Any
    bar_task: asyncio.Task[None] | None = None
    dom_task: asyncio.Task[None] | None = None
    ticker_task: asyncio.Task[None] | None = None
    last_bar_monotonic: float = 0.0
    last_dom_monotonic: float = 0.0
    last_ticker_monotonic: float = 0.0

    async def start(self) -> None:
        if self.config.enable_bars:
            self.bar_task = asyncio.create_task(
                self._run_bar_stream(), name=f"md-bar-{self.config.subscription_id}"
            )
        if self.config.enable_dom:
            self.dom_task = asyncio.create_task(self._run_dom_stream(), name=f"md-dom-{self.config.subscription_id}")
        if self.config.enable_ticker:
            self.ticker_task = asyncio.create_task(
                self._run_price_stream(), name=f"md-price-{self.config.subscription_id}"
            )

    async def stop(self) -> None:
        tasks = [
            task
            for task in (self.bar_task, self.dom_task, self.ticker_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    async def _run_bar_stream(self) -> None:
        while True:
            client = await self.service._ensure_ib_client()
            try:
                async for bar in client.stream_historical_bars(
                    self.contract,
                    end_datetime="",
                    duration=self.config.resolved_bar_duration(self.service.settings),
                    bar_size=self.config.resolved_bar_size(self.service.settings),
                    what_to_show=self.config.resolved_bar_what_to_show(self.service.settings),
                    use_rth=self.config.resolved_bar_use_rth(self.service.settings),
                    keep_up_to_date=self.config.keep_up_to_date,
                    emit_history=False,
                ):
                    await self.service._handle_bar_update(self, bar)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Bar stream failed for %s", self.config.subscription_id)
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))
                continue
            else:
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))

    async def _run_dom_stream(self) -> None:
        depth = self.config.depth_rows or self.service.settings.default_depth_rows
        while True:
            client = await self.service._ensure_ib_client()
            try:
                async for snapshot in client.stream_market_depth(self.contract, depth=depth):
                    await self.service._handle_dom_snapshot(self, snapshot)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Depth stream failed for %s", self.config.subscription_id)
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))
                continue
            else:
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))

    async def _run_price_stream(self) -> None:
        snapshot_flag = self.config.ticker_snapshot
        while True:
            client = await self.service._ensure_ib_client()
            try:
                async for tick in client.stream_real_time_price(self.contract, snapshot=snapshot_flag):
                    await self.service._handle_price_tick(self, tick)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Real-time price stream failed for %s", self.config.subscription_id)
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))
                continue
            else:
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))


class MarketDataService:
    """Coordinate market data subscriptions and Redis publications."""

    def __init__(
        self,
        settings: MarketDataServiceSettings,
        *,
        ib_client_factory: Callable[[], IBAsyncClient] | None = None,
        publisher: PubSubChannel | None = None,
        persistence: ParquetPersistenceWorker | None = None,
        contract_resolver: Callable[[MarketDataSubscription], Awaitable[Any] | Any] | None = None,
    ) -> None:
        self.settings = settings
        self._ib_client_factory = ib_client_factory
        self._publisher = publisher
        self._persistence = persistence
        self._contract_resolver = contract_resolver
        self._ib_client: Any | None = None
        self._ib_lock = asyncio.Lock()
        self._subscriptions: dict[str, _SubscriptionHandle] = {}
        self._subscriptions_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._latest_dom: dict[str, Mapping[str, Any]] = {}
        self._latest_price: dict[str, Mapping[str, Any]] = {}
        self._latest_bar: dict[str, Mapping[str, Any]] = {}
        self._historical_bars: dict[str, list[Mapping[str, Any]]] = {}

    async def startup(self) -> None:
        """Optionally warm up the IB connection."""

        if self._ib_client_factory is None:
            return
        await self._ensure_ib_client()
        if self._persistence is not None:
            await self._persistence.start()

    async def shutdown(self) -> None:
        """Terminate streams and release resources."""

        async with self._subscriptions_lock:
            handles = list(self._subscriptions.values())
            self._subscriptions.clear()
        for handle in handles:
            await handle.stop()
        client = self._ib_client
        self._ib_client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to disconnect IB client during market data shutdown")
        if self._persistence is not None:
            try:
                await self._persistence.shutdown()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to shut down market data persistence worker")

    async def upsert_subscription(self, config: MarketDataSubscription) -> str:
        """Create or update a subscription and start corresponding streams."""

        subscription_id = config.subscription_id
        contract = await self._resolve_contract(config)
        handle = _SubscriptionHandle(self, config, contract)

        async with self._subscriptions_lock:
            previous = self._subscriptions.get(subscription_id)
            self._subscriptions[subscription_id] = handle

        if previous is not None:
            await previous.stop()

        await self._bootstrap_subscription(handle)
        await handle.start()
        return subscription_id

    async def remove_subscription(self, subscription_id: str) -> None:
        """Stop and remove a subscription."""

        async with self._subscriptions_lock:
            handle = self._subscriptions.pop(subscription_id, None)
        if handle is None:
            raise SubscriptionNotFoundError(f"subscription {subscription_id} not found")
        await handle.stop()
        async with self._state_lock:
            self._latest_dom.pop(subscription_id, None)
            self._latest_price.pop(subscription_id, None)
            self._latest_bar.pop(subscription_id, None)
            self._historical_bars.pop(subscription_id, None)

    async def get_latest_dom(self, subscription_id: str) -> Mapping[str, Any] | None:
        async with self._state_lock:
            return self._latest_dom.get(subscription_id)

    async def get_latest_price(self, subscription_id: str) -> Mapping[str, Any] | None:
        async with self._state_lock:
            return self._latest_price.get(subscription_id)

    async def get_latest_bar(self, subscription_id: str) -> Mapping[str, Any] | None:
        async with self._state_lock:
            return self._latest_bar.get(subscription_id)

    async def get_historical_bars(self, subscription_id: str) -> list[Mapping[str, Any]] | None:
        async with self._state_lock:
            history = self._historical_bars.get(subscription_id)
            return list(history) if history is not None else None

    async def list_active(self) -> list[MarketDataSubscription]:
        async with self._subscriptions_lock:
            return [handle.config for handle in self._subscriptions.values()]

    async def _bootstrap_subscription(self, handle: _SubscriptionHandle) -> None:
        if not handle.config.enable_bars:
            async with self._state_lock:
                self._historical_bars.setdefault(handle.config.subscription_id, [])
            return

        client = await self._ensure_ib_client()
        try:
            bars = await client.get_historical_data(
                handle.contract,
                end_datetime="",
                duration=handle.config.resolved_bar_duration(self.settings),
                bar_size=handle.config.resolved_bar_size(self.settings),
                what_to_show=handle.config.resolved_bar_what_to_show(self.settings),
                use_rth=handle.config.resolved_bar_use_rth(self.settings),
            )
        except Exception:
            LOGGER.exception(
                "Failed to fetch historical bars for %s",
                handle.config.subscription_id,
            )
            async with self._state_lock:
                self._historical_bars.setdefault(handle.config.subscription_id, [])
            return

        bar_dicts = [_bar_to_dict(bar) for bar in bars]
        async with self._state_lock:
            self._historical_bars[handle.config.subscription_id] = list(bar_dicts)
            if bar_dicts:
                self._latest_bar[handle.config.subscription_id] = bar_dicts[-1]

        if bar_dicts:
            await self._persist_bars(handle, bar_dicts)
            payload = self._serialize_bar_snapshot(handle, bar_dicts)
            await self._publish(handle.config.bar_channel_name(self.settings), payload)

    async def _ensure_ib_client(self) -> Any:
        client = self._ib_client
        if client is not None:
            return client
        if self._ib_client_factory is None:
            raise MarketDataServiceError("IB client factory is not configured")
        async with self._ib_lock:
            if self._ib_client is None:
                client = self._ib_client_factory()
                connect = getattr(client, "connect", None)
                if connect is None:
                    raise MarketDataServiceError(
                        "IB client factory returned object without connect()"
                    )
                await connect()
                self._ib_client = client
            else:
                client = self._ib_client
        assert client is not None
        return client

    async def _resolve_contract(self, config: MarketDataSubscription) -> Any:
        if config.contract is not None:
            return config.contract
        if self._contract_resolver is None:
            raise MarketDataServiceError(
                f"contract_resolver is required for subscription {config.subscription_id}"
            )
        result = self._contract_resolver(config)
        if inspect.isawaitable(result):
            return await result  # type: ignore[return-value]
        return result

    async def _handle_bar_update(self, handle: _SubscriptionHandle, bar: HistoricalBar) -> None:
        throttle = handle.config.bar_throttle(self.settings)
        if not self._should_publish(handle, "bar", throttle):
            return
        bar_dict = _bar_to_dict(bar)
        payload = self._serialize_bar_update(handle, bar_dict)
        async with self._state_lock:
            self._latest_bar[handle.config.subscription_id] = bar_dict
            history = self._historical_bars.setdefault(handle.config.subscription_id, [])
            history.append(bar_dict)
        await self._persist_bars(handle, [bar_dict])
        await self._publish(handle.config.bar_channel_name(self.settings), payload)

    async def _handle_dom_snapshot(self, handle: _SubscriptionHandle, snapshot: DOMSnapshot) -> None:
        throttle = handle.config.dom_throttle(self.settings)
        if not self._should_publish(handle, "dom", throttle):
            return
        payload = self._serialize_dom_snapshot(handle, snapshot)
        async with self._state_lock:
            self._latest_dom[handle.config.subscription_id] = payload
        await self._persist_dom(handle, payload)
        await self._publish(handle.config.dom_channel_name(self.settings), payload)

    async def _handle_price_tick(self, handle: _SubscriptionHandle, tick: RealTimePrice) -> None:
        throttle = handle.config.price_throttle(self.settings)
        if not self._should_publish(handle, "ticker", throttle):
            return
        payload = self._serialize_price_tick(handle, tick)
        async with self._state_lock:
            self._latest_price[handle.config.subscription_id] = payload
        await self._publish(handle.config.ticker_channel_name(self.settings), payload)

    async def _persist_bars(
        self, handle: _SubscriptionHandle, bars: Iterable[Mapping[str, Any]]
    ) -> None:
        if self._persistence is None:
            return
        timeframe = handle.config.resolved_bar_size(self.settings)
        try:
            await self._persistence.enqueue_bars(handle.config, bars, timeframe=timeframe)
        except Exception:
            LOGGER.exception(
                "Failed to enqueue bar payload for persistence on %s",
                handle.config.subscription_id,
            )

    async def _persist_dom(
        self, handle: _SubscriptionHandle, payload: Mapping[str, Any]
    ) -> None:
        if self._persistence is None:
            return
        try:
            await self._persistence.enqueue_dom(handle.config, payload)
        except Exception:
            LOGGER.exception(
                "Failed to enqueue DOM snapshot for persistence on %s",
                handle.config.subscription_id,
            )

    async def _publish(self, channel: str, payload: Mapping[str, Any]) -> None:
        if self._publisher is None:
            return
        try:
            await self._publisher.publish(channel, payload)
        except Exception:  # pragma: no cover - runtime publish failure
            LOGGER.exception("Failed to publish market data payload to %s", channel)

    def _should_publish(self, handle: _SubscriptionHandle, kind: str, throttle: float) -> bool:
        if throttle <= 0:
            return True
        now = asyncio.get_running_loop().time()
        if kind == "dom":
            last = handle.last_dom_monotonic
            if now - last >= throttle:
                handle.last_dom_monotonic = now
                return True
            return False
        if kind == "bar":
            last = handle.last_bar_monotonic
            if now - last >= throttle:
                handle.last_bar_monotonic = now
                return True
            return False
        last = handle.last_ticker_monotonic
        if now - last >= throttle:
            handle.last_ticker_monotonic = now
            return True
        return False

    def _serialize_dom_snapshot(
        self, handle: _SubscriptionHandle, snapshot: DOMSnapshot
    ) -> Mapping[str, Any]:
        bids = [_dom_level_to_dict(level) for level in snapshot.bids]
        asks = [_dom_level_to_dict(level) for level in snapshot.asks]
        best_bid = bids[0] if bids else None
        best_ask = asks[0] if asks else None
        mid_price = _compute_mid_price(best_bid, best_ask)
        spread = _compute_spread(best_bid, best_ask)
        total_bid = sum(level["size"] for level in bids)
        total_ask = sum(level["size"] for level in asks)
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timestamp": _to_iso(snapshot.timestamp),
            "depth": max(len(bids), len(asks)),
            "bids": bids,
            "asks": asks,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid_price": mid_price,
            "spread": spread,
            "total_bid_size": total_bid,
            "total_ask_size": total_ask,
            "metadata": dict(handle.config.metadata or {}),
            "exchanges": [dict(exchange) for exchange in snapshot.exchanges],
        }
        return payload

    def _serialize_price_tick(
        self, handle: _SubscriptionHandle, tick: RealTimePrice
    ) -> Mapping[str, Any]:
        best_bid = _maybe_price_dict(tick.bid, tick.bid_size)
        best_ask = _maybe_price_dict(tick.ask, tick.ask_size)
        mid_price = _compute_mid_value(tick.bid, tick.ask)
        spread = _compute_spread(best_bid, best_ask)
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timestamp": _to_iso(tick.timestamp),
            "bid": tick.bid,
            "ask": tick.ask,
            "last": tick.last,
            "last_size": tick.last_size,
            "close": tick.close,
            "bid_size": tick.bid_size,
            "ask_size": tick.ask_size,
            "open": tick.open,
            "high": tick.high,
            "low": tick.low,
            "volume": tick.volume,
            "mid_price": mid_price,
            "spread": spread,
            "metadata": dict(handle.config.metadata or {}),
        }
        return payload

    def _serialize_bar_snapshot(
        self, handle: _SubscriptionHandle, bars: list[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        return {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timeframe": handle.config.resolved_bar_size(self.settings),
            "duration": handle.config.resolved_bar_duration(self.settings),
            "bars": bars,
            "is_snapshot": True,
            "metadata": dict(handle.config.metadata or {}),
        }

    def _serialize_bar_update(
        self, handle: _SubscriptionHandle, bar: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timeframe": handle.config.resolved_bar_size(self.settings),
            "duration": handle.config.resolved_bar_duration(self.settings),
            "bar": bar,
            "is_snapshot": False,
            "metadata": dict(handle.config.metadata or {}),
        }
        return payload


def _dom_level_to_dict(level: DOMLevel) -> dict[str, Any]:
    return {
        "price": float(level.price),
        "size": float(level.size),
        "market_maker": level.market_maker,
        "position": int(level.position),
    }


def _compute_mid_price(best_bid: Mapping[str, Any] | None, best_ask: Mapping[str, Any] | None) -> float | None:
    bid = best_bid.get("price") if best_bid else None
    ask = best_ask.get("price") if best_ask else None
    return _compute_mid_value(bid, ask)


def _compute_mid_value(bid: float | None, ask: float | None) -> float | None:
    if bid is None and ask is None:
        return None
    if bid is None:
        return float(ask)
    if ask is None:
        return float(bid)
    return (float(bid) + float(ask)) / 2.0


def _compute_spread(best_bid: Mapping[str, Any] | None, best_ask: Mapping[str, Any] | None) -> float | None:
    bid = best_bid.get("price") if best_bid else None
    ask = best_ask.get("price") if best_ask else None
    if bid is None or ask is None:
        return None
    return float(ask) - float(bid)


def _maybe_price_dict(value: float | None, size: float | None = None) -> Mapping[str, Any] | None:
    if value is None:
        return None
    payload: dict[str, Any] = {"price": float(value)}
    if size is not None:
        payload["size"] = float(size)
    return payload


def _to_iso(timestamp: datetime) -> str:
    return timestamp.isoformat()


def _bar_to_dict(bar: HistoricalBar) -> dict[str, Any]:
    return {
        "timestamp": _to_iso(bar.time),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": float(bar.volume),
        "wap": float(bar.wap) if bar.wap is not None else None,
        "count": int(bar.count) if bar.count is not None else None,
    }
