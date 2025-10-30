import asyncio
from datetime import datetime, timezone
from typing import Any, Iterable

import pytest
from ib_async import Contract

from src.ib.market_data import DOMLevel, DOMSnapshot, HistoricalBar
from src.market_data import MarketDataService, MarketDataSubscription


class RecordingPersistenceWorker:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.bar_batches: list[tuple[str, list[dict[str, Any]], str]] = []
        self.dom_payloads: list[tuple[str, dict[str, Any]]] = []
        self.dom_metrics: list[tuple[str, dict[str, Any]]] = []

    async def start(self) -> None:
        self.started = True

    async def shutdown(self) -> None:
        self.stopped = True

    async def enqueue_bars(
        self,
        subscription: MarketDataSubscription,
        bars: Iterable[dict[str, Any]],
        *,
        timeframe: str,
    ) -> None:
        self.bar_batches.append((subscription.subscription_id, list(bars), timeframe))

    async def enqueue_dom(
        self,
        subscription: MarketDataSubscription,
        payload: Any,
    ) -> None:
        self.dom_payloads.append((subscription.subscription_id, dict(payload)))

    async def enqueue_dom_metrics(
        self,
        subscription: MarketDataSubscription,
        metrics: Any,
    ) -> None:
        self.dom_metrics.append((subscription.subscription_id, dict(metrics)))


_STOP = object()


class FakeIBClient:
    def __init__(self) -> None:
        self.connected = False
        self.historical_data: dict[object, list[HistoricalBar]] = {}
        self.bar_streams: dict[object, asyncio.Queue] = {}
        self.depth_streams: dict[object, asyncio.Queue] = {}
        self.bar_ready: dict[object, asyncio.Event] = {}
        self.depth_ready: dict[object, asyncio.Event] = {}

    def _contract_key(self, contract: object) -> object:
        con_id = getattr(contract, "conId", None)
        return con_id if con_id is not None else contract

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def get_historical_data(self, contract: object, **_: Any) -> list[HistoricalBar]:
        key = self._contract_key(contract)
        return list(self.historical_data.get(key, []))

    async def stream_historical_bars(self, contract: object, **_: Any):
        key = self._contract_key(contract)
        queue = self.bar_streams.setdefault(key, asyncio.Queue())
        self.bar_ready.setdefault(key, asyncio.Event()).set()
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            yield item

    async def stream_market_depth(self, contract: object, **_: Any):
        key = self._contract_key(contract)
        queue = self.depth_streams.setdefault(key, asyncio.Queue())
        self.depth_ready.setdefault(key, asyncio.Event()).set()
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            yield item

    async def push_bar(self, contract: object, bar: HistoricalBar) -> None:
        key = self._contract_key(contract)
        queue = self.bar_streams.setdefault(key, asyncio.Queue())
        await queue.put(bar)

    async def push_depth(self, contract: object, snapshot: DOMSnapshot) -> None:
        key = self._contract_key(contract)
        queue = self.depth_streams.setdefault(key, asyncio.Queue())
        await queue.put(snapshot)

    async def wait_for_bars(self, contract: object) -> None:
        key = self._contract_key(contract)
        await self.bar_ready.setdefault(key, asyncio.Event()).wait()

    async def wait_for_depth(self, contract: object) -> None:
        key = self._contract_key(contract)
        await self.depth_ready.setdefault(key, asyncio.Event()).wait()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_market_data_service_persists_dom_and_bars(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    persistence = RecordingPersistenceWorker()
    client = FakeIBClient()

    contract = Contract(symbol="ES", secType="FUT", exchange="CME", currency="USD")
    contract.conId = 12345
    history = [
        HistoricalBar(
            time=datetime(2024, 5, 21, 12, 0, tzinfo=timezone.utc),
            open=4200.0,
            high=4201.0,
            low=4199.5,
            close=4200.5,
            volume=1000,
            wap=None,
            count=None,
        )
    ]
    client.historical_data[contract.conId] = history

    service = MarketDataService(
        settings,
        ib_client_factory=lambda: client,
        publisher=None,
        persistence=persistence,
    )

    await service.startup()
    assert persistence.started

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=contract,
        enable_dom=True,
        enable_bars=True,
        enable_ticker=False,
    )

    await service.upsert_subscription(subscription)

    assert persistence.bar_batches
    batch_id, batch_records, timeframe = persistence.bar_batches[0]
    assert batch_id == subscription.subscription_id
    assert batch_records[0]["open"] == pytest.approx(history[0].open)
    assert timeframe == subscription.resolved_bar_timeframe(settings)

    await client.wait_for_depth(contract)
    snapshot = DOMSnapshot(
        bids=(DOMLevel(price=4200.0, size=2.0, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=4200.5, size=1.5, market_maker="MM2", position=0),),
        timestamp=datetime(2024, 5, 21, 12, 0, 5, tzinfo=timezone.utc),
    )
    await client.push_depth(contract, snapshot)
    await asyncio.sleep(0)

    assert persistence.dom_payloads
    dom_id, dom_payload = persistence.dom_payloads[0]
    assert dom_id == subscription.subscription_id
    assert dom_payload["bids"][0]["price"] == pytest.approx(snapshot.bids[0].price)
    assert persistence.dom_metrics
    metrics_id, dom_metrics = persistence.dom_metrics[0]
    assert metrics_id == subscription.subscription_id
    assert "obi" in dom_metrics

    await client.wait_for_bars(contract)
    await client.push_bar(
        contract,
        HistoricalBar(
            time=datetime(2024, 5, 21, 12, 0, 10, tzinfo=timezone.utc),
            open=4201.0,
            high=4202.0,
            low=4200.5,
            close=4201.5,
            volume=800,
            wap=None,
            count=None,
        ),
    )
    await asyncio.sleep(0)

    assert len(persistence.bar_batches) >= 2

    await service.shutdown()
    assert persistence.stopped
