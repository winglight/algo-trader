import asyncio
from datetime import datetime, timezone

import pytest

from src.strategy.dom_service import RedisDomService
from src.dom.service import DomSymbolConfig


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
        self.ensured: list[tuple[str, str, str | None, dict[str, float | None]]] = []
        self.released: list[tuple[str, str, str | None]] = []

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,
    ) -> str:
        payload = dict(throttles or {})
        self.ensured.append((owner_id, symbol, timeframe, payload))
        return f"{symbol}-subscription"

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> None:
        self.released.append((owner_id, symbol, timeframe))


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

    await asyncio.sleep(0.1)
    assert snapshots, "Expected DOM snapshot to be dispatched"
    snapshot = snapshots[0]
    assert snapshot.symbol == "ES"
    assert float(snapshot.bids[0].size) == pytest.approx(5.0)
    assert snapshot.received_at.tzinfo is not None

    assert bootstrapper.ensured == [
        ("strategy-dom", "ES", None, {"dom": 0.05}),
    ]

    await service.stop_symbol("ES")
    await service.stop()

    assert bootstrapper.released == [("strategy-dom", "ES", None)]
    assert pubsub.listen_calls == ["market.dom"]
