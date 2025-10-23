from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Sequence

import pytest

from src.data_layer import (
    BusSubscriptionToken,
    DataSourceError,
    DataSubscriptionRequest,
    DataSubscriptionToken,
    EventEnvelope,
)

_CANDLE_SPEC = importlib.util.spec_from_file_location(
    "_candle_module",
    Path(__file__).resolve().parents[2] / "src" / "strategies" / "candle.py",
)
assert _CANDLE_SPEC is not None
_CANDLE_MODULE = importlib.util.module_from_spec(_CANDLE_SPEC)
sys.modules.setdefault("_candle_module", _CANDLE_MODULE)
assert _CANDLE_SPEC.loader is not None
_CANDLE_SPEC.loader.exec_module(_CANDLE_MODULE)
CandleSubscriptionStrategy = _CANDLE_MODULE.CandleSubscriptionStrategy


class RecordingCandleStrategy(CandleSubscriptionStrategy):
    def __post_init__(self) -> None:  # noqa: D401 - defer to parent docstring
        super().__post_init__()
        self.observed: List[Mapping[str, Any]] = []

    def on_candle(self, candle: Mapping[str, Any]) -> None:
        self.observed.append(dict(candle))


class FakeEventBus:
    def __init__(self) -> None:
        self.callbacks: Dict[str, Callable[[EventEnvelope], Any]] = {}
        self.counter = 0

    def subscribe(
        self, pattern: str, callback: Callable[[EventEnvelope], Any]
    ) -> BusSubscriptionToken:
        identifier = f"token-{self.counter}"
        self.counter += 1
        self.callbacks[identifier] = callback
        return BusSubscriptionToken(topic=pattern, identifier=identifier)

    def unsubscribe(self, token: BusSubscriptionToken) -> None:
        self.callbacks.pop(token.identifier, None)

    def emit(self, topic: str, payload: Mapping[str, Any], *, symbol: str) -> None:
        envelope = EventEnvelope(topic=topic, symbol=symbol, payload=dict(payload), ts_ns=1)
        for callback in list(self.callbacks.values()):
            callback(envelope)


class FakeDataLayerManager:
    def __init__(self, history: Sequence[Mapping[str, Any]] | None = None) -> None:
        self.event_bus = FakeEventBus()
        self.history_calls: List[DataSubscriptionRequest] = []
        self.subscribe_calls: List[DataSubscriptionRequest] = []
        self.unsubscribe_calls: List[DataSubscriptionToken] = []
        self._history = list(history or [])
        self._available = True
        self._counter = 0

    @property
    def available(self) -> bool:
        return self._available

    @available.setter
    def available(self, value: bool) -> None:
        self._available = value

    def set_history(self, history: Sequence[Mapping[str, Any]]) -> None:
        self._history = list(history)

    async def history(self, request: DataSubscriptionRequest) -> Sequence[Mapping[str, Any]]:
        self.history_calls.append(request)
        return list(self._history)

    async def subscribe(self, request: DataSubscriptionRequest) -> DataSubscriptionToken:
        self.subscribe_calls.append(request)
        if not self._available:
            raise DataSourceError("IBKR connection is not active")
        self._counter += 1
        token = DataSubscriptionToken(
            channel=request.channel,
            symbol=request.symbol,
            identifier=(request.symbol or "").upper(),
            options=request.options,
        )
        return token

    async def unsubscribe(self, token: DataSubscriptionToken) -> None:
        self.unsubscribe_calls.append(token)


class FakeConnectionManager:
    def __init__(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def set_connected(self, value: bool) -> None:
        self._connected = value


def test_unified_subscription_loads_history_and_handles_events(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        history = [
            {
                "symbol": "ES",
                "start": datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc),
                "open": 100.0,
                "high": 101.0,
                "low": 99.5,
                "close": 100.5,
                "volume": 10.0,
                "is_closed": True,
            }
        ]
        manager = FakeDataLayerManager(history)
        events: List[Mapping[str, Any]] = []

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            events.append(dict(payload))

        strategy = RecordingCandleStrategy(name="unified", symbol="ES")
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
        )

        assert strategy.start() is True
        assert manager.history_calls
        assert all(request.channel == "market.candle" for request in manager.history_calls)
        assert manager.subscribe_calls
        assert all(request.channel == "market.candle" for request in manager.subscribe_calls)
        candles = strategy.get_candles()
        assert len(candles) == 1
        assert candles[0]["is_closed"] is True

        payload = {
            "symbol": "ES",
            "start": datetime(2024, 1, 1, 0, 1, tzinfo=timezone.utc),
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.0,
            "volume": 8.0,
            "is_closed": True,
        }
        manager.event_bus.emit(
            topic=f"market.candle.{strategy.interval}", payload=payload, symbol="ES"
        )
        await asyncio.sleep(0)

        assert strategy.observed
        assert events
        dispatched = events[-1]
        assert dispatched["symbol"] == "ES"
        assert dispatched["is_closed"] is True

        assert strategy.stop() is True
        assert manager.unsubscribe_calls

    asyncio.run(_run())


def test_unified_subscription_retries_until_connection_restored(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager()
        manager.available = False
        connection = FakeConnectionManager()

        strategy = RecordingCandleStrategy(name="retry", symbol="ES")
        strategy.set_dependencies(
            event_dispatcher=lambda *_: None,
            data_layer_manager=manager,
            connection_manager=connection,
        )

        assert strategy.start() is True
        assert strategy._subscription_retry_thread is not None
        assert strategy._data_layer_subscription is None

        manager.available = True
        connection.set_connected(True)
        await asyncio.sleep(2.2)

        assert strategy._data_layer_subscription is not None
        assert manager.subscribe_calls

        assert strategy.stop() is True

    asyncio.run(_run())


class _Sentinel:
    pass


_SENTINEL = _Sentinel()


class FakeStream:
    def __init__(self, queue: asyncio.Queue[Any]) -> None:
        self._queue = queue

    def __aiter__(self) -> "FakeStream":
        return self

    async def __anext__(self) -> Mapping[str, Any]:
        item = await self._queue.get()
        if item is _SENTINEL:
            raise StopAsyncIteration
        return item


class FakePubSub:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()

    async def listen(self, channel: str) -> FakeStream:
        return FakeStream(self.queue)

    def publish(self, message: Mapping[str, Any]) -> None:
        self.queue.put_nowait(dict(message))

    async def close(self) -> None:
        await self.queue.put(_SENTINEL)


def test_legacy_mode_continues_to_dispatch_events(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "legacy")
        pubsub = FakePubSub()
        events: List[Mapping[str, Any]] = []

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            events.append(dict(payload))

        strategy = RecordingCandleStrategy(name="legacy", symbol="ES")
        strategy.set_dependencies(pubsub=pubsub, event_dispatcher=dispatcher)

        assert strategy.start() is True

        now = datetime.now(timezone.utc)
        pubsub.publish({"symbol": "ES", "last": 100.0, "timestamp": now.isoformat()})
        later = now + timedelta(minutes=1, seconds=1)
        pubsub.publish({"symbol": "ES", "last": 101.0, "timestamp": later.isoformat()})

        await asyncio.sleep(0.2)

        assert any(event.get("is_closed") for event in events)

        assert strategy.stop() is True
        await pubsub.close()

    asyncio.run(_run())
