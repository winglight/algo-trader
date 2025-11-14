import asyncio
import logging
from datetime import datetime, timezone
from typing import Mapping

import pytest

from src.common.market_data.bootstrap import (
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
from src.strategy.dom_service import RedisDomService
from src.dom.service import DomSymbolConfig


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _StubPubSub:
    def __init__(self, messages):
        self._messages = list(messages)
        self.listen_calls = []

    async def listen(self, channel):
        self.listen_calls.append(channel)

        async def _generator():
            try:
                for item in list(self._messages):
                    yield item
                while True:
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                raise

        return _generator()


class _StubBootstrapper:
    def __init__(self) -> None:
        self.ensured: list[tuple[str, str, str | None, dict[str, float | None], frozenset[str]]] = []
        self.released: list[tuple[str, str, str | None, frozenset[str]]] = []
        self._ids: dict[tuple[str, str | None], str] = {}
        self.refreshes: list[tuple[str, str, str | None]] = []
        self._next_snapshot: dict[str, object] | None = None

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,
        *,
        source,
        streams,
        metadata=None,
    ) -> SubscriptionEnsureResult:
        payload = dict(throttles or {})
        stream_set = frozenset(streams)
        self.ensured.append((owner_id, symbol, timeframe, payload, stream_set))
        subscription_id = f"{symbol}-subscription"
        self._ids[(symbol, timeframe)] = subscription_id
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
            enabled_streams=stream_set,
            symbol_state={"symbol": symbol},
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source,
        streams=None,
        throttles=None,
    ) -> SubscriptionReleaseResult:
        stream_set = frozenset(streams or [])
        self.released.append((owner_id, symbol, timeframe, stream_set))
        subscription_id = self._ids.get((symbol, timeframe)) or f"{symbol}-subscription"
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
            enabled_streams=stream_set,
        )

    def queue_snapshot(self, payload: Mapping[str, object]) -> None:
        self._next_snapshot = dict(payload)

    async def refresh_dom_snapshot(
        self, owner_id: str, symbol: str, timeframe: str | None
    ) -> Mapping[str, object] | None:
        self.refreshes.append((owner_id, symbol, timeframe))
        snapshot = self._next_snapshot
        self._next_snapshot = None
        return snapshot


@pytest.mark.anyio("asyncio")
async def test_redis_dom_service_dispatches_snapshots():
    timestamp = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    pubsub = _StubPubSub(
        [
            {
                "symbol": "ES",
                "subscription_id": "ES-subscription",
                "timestamp": timestamp.isoformat(),
                "bids": [{"price": 100.0, "size": 5.0}],
                "asks": [{"price": 100.25, "size": 3.0}],
                "metadata": {"source": "test"},
                "dom_subscribers": [
                    {
                        "owner_id": "strategy-dom",
                        "source": "strategy-dom",
                        "stream": "dom",
                    }
                ],
            }
        ]
    )
    bootstrapper = _StubBootstrapper()
    service = RedisDomService(
        pubsub,
        channel="market.dom",
        bootstrapper=bootstrapper,
        owner_id="strategy-dom",
        dom_throttle=0.05,
    )

    snapshots = []

    def _listener(snapshot):
        snapshots.append(snapshot)

    service.register_listener(_listener)
    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="ES"))

    async with service._lock:
        state = service._symbols.get("ES")
    assert state is not None
    assert state.symbol_state == {"symbol": "ES"}

    await asyncio.sleep(0.1)
    assert snapshots, "Expected DOM snapshot to be dispatched"
    snapshot = snapshots[0]
    assert snapshot.symbol == "ES"
    assert float(snapshot.bids[0].size) == pytest.approx(5.0)
    assert snapshot.received_at.tzinfo is not None

    assert bootstrapper.ensured == [
        ("strategy-dom", "ES", None, {"dom": 0.05}, frozenset({"dom"})),
    ]

    await service.stop_symbol("ES")
    await service.stop()

    assert bootstrapper.released == [
        ("strategy-dom", "ES", None, frozenset())
    ]
    assert pubsub.listen_calls == ["market.dom-*"]


@pytest.mark.anyio("asyncio")
async def test_redis_dom_service_matches_normalized_subscription_id():
    timestamp = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    pubsub = _StubPubSub(
        [
            {
                "symbol": "ES|202406",
                "subscription_id": "|es-subscription",
                "timestamp": timestamp.isoformat(),
                "bids": [{"price": 101.0, "size": 2.0}],
                "asks": [{"price": 101.25, "size": 1.0}],
            }
        ]
    )
    bootstrapper = _StubBootstrapper()
    service = RedisDomService(
        pubsub,
        channel="market.dom",
        bootstrapper=bootstrapper,
        owner_id="strategy-dom",
    )

    snapshots = []

    def _listener(snapshot):
        snapshots.append(snapshot)

    service.register_listener(_listener)
    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="ES"))

    await asyncio.sleep(0.1)
    assert snapshots, "Expected DOM snapshot to be dispatched for normalized subscription id"
    assert snapshots[0].symbol == "ES"

    await service.stop_symbol("ES")
    await service.stop()


@pytest.mark.anyio("asyncio")
async def test_redis_dom_service_uses_metadata_identifiers():
    timestamp = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    pubsub = _StubPubSub(
        [
            {
                "symbol": "ES|202406",
                "timestamp": timestamp.isoformat(),
                "bids": [{"price": 102.0, "size": 4.0}],
                "asks": [{"price": 102.5, "size": 3.0}],
                "metadata": {"symbol": "ES"},
            }
        ]
    )
    bootstrapper = _StubBootstrapper()
    service = RedisDomService(
        pubsub,
        channel="market.dom",
        bootstrapper=bootstrapper,
        owner_id="strategy-dom",
    )

    snapshots = []

    def _listener(snapshot):
        snapshots.append(snapshot)

    service.register_listener(_listener)
    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="ES"))

    await asyncio.sleep(0.1)
    assert snapshots, "Expected DOM snapshot to be dispatched using metadata identifiers"
    assert snapshots[0].symbol == "ES"

    await service.stop_symbol("ES")
    await service.stop()


@pytest.mark.anyio("asyncio")
async def test_redis_dom_service_accepts_payloads_from_any_owner(caplog):
    timestamp = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    pubsub = _StubPubSub(
        [
            {
                "symbol": "ES",
                "subscription_id": "ES-subscription",
                "timestamp": timestamp.isoformat(),
                "bids": [{"price": 99.5, "size": 1.0}],
                "asks": [{"price": 99.75, "size": 2.0}],
                "metadata": {
                    "owner_id": "other-service",
                    "symbol": "ES",
                },
            },
            {
                "symbol": "ES",
                "subscription_id": "ES-subscription",
                "timestamp": timestamp.isoformat(),
                "bids": [{"price": 100.5, "size": 3.0}],
                "asks": [{"price": 100.75, "size": 4.0}],
                "metadata": {
                    "owner": "strategy-dom",
                },
            },
        ]
    )
    bootstrapper = _StubBootstrapper()
    service = RedisDomService(
        pubsub,
        channel="market.dom",
        bootstrapper=bootstrapper,
        owner_id="strategy-dom",
    )

    snapshots: list = []

    def _listener(snapshot):
        snapshots.append(snapshot)

    service.register_listener(_listener)
    caplog.set_level(logging.DEBUG)

    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="ES"))

    await asyncio.sleep(0.1)

    assert len(snapshots) == 2
    assert snapshots[0].symbol == "ES"
    assert float(snapshots[0].bids[0].price) == pytest.approx(99.5)
    assert snapshots[1].symbol == "ES"
    assert float(snapshots[1].bids[0].price) == pytest.approx(100.5)

    assert not any(record.levelno >= logging.WARNING for record in caplog.records)

    await service.stop_symbol("ES")
    await service.stop()


@pytest.mark.anyio("asyncio")
async def test_redis_dom_service_refresh_symbol_without_start():
    timestamp = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    pubsub = _StubPubSub([])
    bootstrapper = _StubBootstrapper()
    bootstrapper.queue_snapshot(
        {
            "symbol": "ES",
            "timestamp": timestamp.isoformat(),
            "bids": [{"price": 100.0, "size": 1.0}],
            "asks": [{"price": 100.25, "size": 2.0}],
        }
    )
    service = RedisDomService(
        pubsub,
        channel="market.dom",
        bootstrapper=bootstrapper,
        owner_id="strategy-dom",
    )

    snapshots = []

    def _listener(snapshot):
        snapshots.append(snapshot)

    service.register_listener(_listener)
    await service.start()

    refreshed = await service.refresh_symbol("ES")

    assert refreshed is True
    assert bootstrapper.refreshes == [("strategy-dom", "ES", None)]
    assert snapshots, "Expected DOM snapshot even without start_symbol"
    assert snapshots[0].symbol == "ES"

    await service.stop()
