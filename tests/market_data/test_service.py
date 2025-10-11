from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.market_data import MarketDataService, MarketDataServiceSettings, MarketDataSubscription
from src.ib.market_data import DOMLevel, DOMSnapshot, RealTimePrice


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class RecordingPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict]] = []

    async def publish(self, channel: str, message: dict) -> int:
        self.messages.append((channel, message))
        return 1


_STOP = object()


class FakeIBClient:
    def __init__(self) -> None:
        self.connected = False
        self.depth_streams: dict[object, asyncio.Queue] = {}
        self.price_streams: dict[object, asyncio.Queue] = {}
        self.depth_ready: dict[object, asyncio.Event] = {}
        self.price_ready: dict[object, asyncio.Event] = {}

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def stream_market_depth(self, contract: object, *, depth: int | None = None):
        queue = self.depth_streams.setdefault(contract, asyncio.Queue())
        self.depth_ready.setdefault(contract, asyncio.Event()).set()
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            yield item

    async def stream_real_time_price(self, contract: object, *, snapshot: bool = False):
        queue = self.price_streams.setdefault(contract, asyncio.Queue())
        self.price_ready.setdefault(contract, asyncio.Event()).set()
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            yield item

    async def push_depth(self, contract: object, snapshot: DOMSnapshot) -> None:
        await self.depth_streams[contract].put(snapshot)

    async def push_price(self, contract: object, tick: RealTimePrice) -> None:
        await self.price_streams[contract].put(tick)

    async def wait_for_depth(self, contract: object) -> None:
        event = self.depth_ready.setdefault(contract, asyncio.Event())
        await event.wait()

    async def wait_for_price(self, contract: object) -> None:
        event = self.price_ready.setdefault(contract, asyncio.Event())
        await event.wait()

    async def stop_depth(self, contract: object) -> None:
        await self.depth_streams[contract].put(_STOP)

    async def stop_price(self, contract: object) -> None:
        await self.price_streams[contract].put(_STOP)


@pytest.mark.anyio
async def test_market_data_service_publishes_depth_and_price() -> None:
    settings = MarketDataServiceSettings(
        redis_dom_channel="market.dom",
        redis_ticker_channel="market.ticker",
        redis_channel_prefix="md.",
        default_depth_rows=5,
        dom_throttle_seconds=0.0,
        price_throttle_seconds=0.0,
        auto_restart=False,
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    dom_subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract="ES-CONTRACT",
        enable_ticker=False,
        depth_rows=3,
        metadata={"venue": "CME"},
    )
    price_subscription = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract="AAPL-CONTRACT",
        enable_dom=False,
        enable_ticker=True,
        metadata={"venue": "NASDAQ"},
    )

    dom_id = await service.upsert_subscription(dom_subscription)
    price_id = await service.upsert_subscription(price_subscription)

    await fake_ib.wait_for_depth("ES-CONTRACT")
    await fake_ib.wait_for_price("AAPL-CONTRACT")

    snapshot = DOMSnapshot(
        bids=(
            DOMLevel(price=4520.25, size=3, market_maker="MM1", position=0),
            DOMLevel(price=4520.0, size=2, market_maker="MM2", position=1),
        ),
        asks=(
            DOMLevel(price=4520.75, size=1.5, market_maker="MM3", position=0),
            DOMLevel(price=4521.0, size=1.0, market_maker="MM4", position=1),
        ),
        timestamp=datetime(2024, 5, 21, tzinfo=timezone.utc),
    )
    await fake_ib.push_depth("ES-CONTRACT", snapshot)

    price_tick = RealTimePrice(
        symbol="AAPL",
        bid=190.1,
        ask=190.2,
        last=190.15,
        last_size=50,
        close=189.5,
        timestamp=datetime(2024, 5, 21, 12, 30, tzinfo=timezone.utc),
    )
    await fake_ib.push_price("AAPL-CONTRACT", price_tick)

    await asyncio.sleep(0.05)

    assert len(publisher.messages) == 2
    dom_channel, dom_payload = publisher.messages[0]
    assert dom_channel == "md.market.dom"
    assert dom_payload["subscription_id"] == dom_id
    assert dom_payload["symbol"] == "ES"
    assert dom_payload["best_bid"]["price"] == 4520.25
    assert dom_payload["best_ask"]["price"] == 4520.75
    assert dom_payload["mid_price"] == pytest.approx((4520.25 + 4520.75) / 2)
    assert dom_payload["total_bid_size"] == pytest.approx(5)
    assert dom_payload["metadata"]["venue"] == "CME"

    price_channel, price_payload = publisher.messages[1]
    assert price_channel == "md.market.ticker"
    assert price_payload["subscription_id"] == price_id
    assert price_payload["symbol"] == "AAPL"
    assert price_payload["mid_price"] == pytest.approx((190.1 + 190.2) / 2)
    assert price_payload["spread"] == pytest.approx(0.10000000000002274)
    assert price_payload["metadata"]["venue"] == "NASDAQ"

    latest_dom = await service.get_latest_dom(dom_id)
    latest_price = await service.get_latest_price(price_id)
    assert latest_dom == dom_payload
    assert latest_price == price_payload

    await service.shutdown()


@pytest.mark.anyio
async def test_throttle_controls_publish_frequency() -> None:
    settings = MarketDataServiceSettings(
        dom_throttle_seconds=0.05,
        price_throttle_seconds=0.05,
        auto_restart=False,
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    subscription = MarketDataSubscription(
        symbol="ES",
        contract="ES-CONTRACT",
        enable_ticker=False,
        dom_throttle_seconds=0.05,
    )
    sub_id = await service.upsert_subscription(subscription)
    await fake_ib.wait_for_depth("ES-CONTRACT")

    base_time = datetime(2024, 5, 21, tzinfo=timezone.utc)
    snapshot1 = DOMSnapshot(
        bids=(DOMLevel(price=100.0, size=1, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=100.5, size=2, market_maker="MM2", position=0),),
        timestamp=base_time,
    )
    snapshot2 = DOMSnapshot(
        bids=(DOMLevel(price=100.1, size=1, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=100.6, size=2, market_maker="MM2", position=0),),
        timestamp=base_time + timedelta(milliseconds=10),
    )
    snapshot3 = DOMSnapshot(
        bids=(DOMLevel(price=100.2, size=1, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=100.7, size=2, market_maker="MM2", position=0),),
        timestamp=base_time + timedelta(milliseconds=120),
    )

    await fake_ib.push_depth("ES-CONTRACT", snapshot1)
    await fake_ib.push_depth("ES-CONTRACT", snapshot2)
    await asyncio.sleep(0.06)
    await fake_ib.push_depth("ES-CONTRACT", snapshot3)

    await asyncio.sleep(0.1)

    assert len(publisher.messages) == 2
    first_payload = publisher.messages[0][1]
    second_payload = publisher.messages[1][1]
    assert first_payload["timestamp"] == snapshot1.timestamp.isoformat()
    assert second_payload["timestamp"] == snapshot3.timestamp.isoformat()

    latest_dom = await service.get_latest_dom(sub_id)
    assert latest_dom == second_payload

    await service.shutdown()
