import asyncio
from datetime import datetime, timezone
from typing import Any
from types import SimpleNamespace

import pytest

from src.ib import (
    IBAsyncClient,
    IBGatewaySettings,
    IBConnectionError,
    IBOrderError,
    FutureOrderRequest,
    StockOrderRequest,
)
from src.ib.orders import OrderResult
from src.orders import (
    OrderExecutionService,
    OrderSide,
    OrderSource,
    OrderSubmission,
    OrderType,
    OrdersServiceSettings,
)
from tests.orders.test_service import _create_repository, DummyIBClient, DummyPublisher
from src.ib.client import AccountSummaryItem, PositionItem
from src.ib.market_data import (
    DOMLevel,
    HistoricalTickBidAsk,
    TickByTickBidAsk,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class DummyEvent:
    def __init__(self, value=None):
        self._value = value
        self.handlers: list = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def emit(self, value=None):
        payload = self._value if value is None else value
        for handler in list(self.handlers):
            if isinstance(payload, tuple):
                handler(*payload)
            else:
                handler(payload)


class DummyTicker:
    def __init__(
        self,
        contract=None,
        *,
        req_id: int | None = None,
        pending_event: DummyEvent | None = None,
    ):
        self.contract = contract
        self.reqId = req_id
        self.tickerId = req_id
        self.updateEvent = DummyEvent(self)
        self._pending_event = pending_event
        self.domBids: list = []
        self.domAsks: list = []
        self.bid = None
        self.ask = None
        self.last = None
        self.lastSize = None
        self.close = None
        self.bidSize = None
        self.askSize = None
        self.open = None
        self.high = None
        self.low = None
        self.volume = None
        self.tickByTicks: list = []
        self.isSmartDepth = False  # Add this attribute for cancellation tests

    def push_dom(self, bids, asks):
        self.domBids = bids
        self.domAsks = asks
        self.updateEvent.emit()

    def push_price(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)
        self.updateEvent.emit()
        if self._pending_event is not None:
            self._pending_event.emit([self])

    def push_tick_by_tick(self, tick):
        self.tickByTicks = [tick]
        self.updateEvent.emit()
        if self._pending_event is not None:
            self._pending_event.emit([self])


class DummyWrapper:
    def __init__(self):
        self.reqId2Ticker: dict[int, DummyTicker] = {}
        self.ticker2ReqId: dict[str, dict[DummyTicker, int]] = {}

    def register(self, req_id: int, ticker: DummyTicker, tick_type: str) -> None:
        self.reqId2Ticker[req_id] = ticker
        self.ticker2ReqId.setdefault(tick_type, {})[ticker] = req_id


class FakeIB:
    def __init__(self):
        self.connect_calls: list[tuple] = []
        self.disconnect_called = False
        self.account_values: list = []
        self.positions_data: list = []
        self.historical_data: list = []
        self.orders: list = []
        self.depth_requests: list = []
        self.market_data_requests: list = []
        self.cancel_depth: list = []
        self.cancel_market_data: list = []
        self.tick_by_tick_requests: list = []
        self.cancel_tick_by_tick: list = []
        self.last_depth_ticker: DummyTicker | None = None
        self.last_market_ticker: DummyTicker | None = None
        self.last_tick_ticker: DummyTicker | None = None
        self.depth_event = asyncio.Event()
        self.market_event = asyncio.Event()
        self.tick_event = asyncio.Event()
        self.next_order_id = 9001
        self.account_id = "DU123"
        self.pendingTickersEvent = DummyEvent()
        self.depth_exchange_calls = 0
        self.depth_exchanges = [
            SimpleNamespace(
                exchange="CME",
                secType="FUT",
                listingExchange="CME",
                description="CME Futures",
                dataType="DEEP",
                aggGroup=2,
            )
        ]
        self._tickers_by_id: dict[int, DummyTicker] = {}
        self.historical_ticks: list = []
        self.historical_tick_requests: list = []
        self._next_req_id = 1
        self.wrapper = DummyWrapper()
        self.force_missing_depth_req_id = False
        self.force_missing_market_req_id = False

    def _allocate_req_id(self) -> int:
        req_id = self._next_req_id
        self._next_req_id += 1
        return req_id

    async def connectAsync(self, host, port, clientId, timeout, readonly):
        self.connect_calls.append((host, port, clientId, timeout, readonly))

    def disconnect(self):
        self.disconnect_called = True

    def managedAccounts(self):
        return [self.account_id]

    def accountSummary(self, account):
        return self.account_values

    async def accountSummaryAsync(self, account):
        return self.account_values

    def positions(self):
        return self.positions_data

    async def reqPositionsAsync(self):
        return self.positions_data

    def reqHistoricalData(self, contract, **kwargs):
        return list(self.historical_data)

    async def reqHistoricalDataAsync(self, contract, **kwargs):
        return list(self.historical_data)

    def reqMktDepth(self, contract, numRows):
        req_id = None
        if not self.force_missing_depth_req_id:
            req_id = self._allocate_req_id()
        ticker = DummyTicker(contract, req_id=req_id, pending_event=None)
        if req_id is not None:
            self.wrapper.register(req_id, ticker, "mktDepth")
        self.depth_requests.append((contract, numRows))
        self.last_depth_ticker = ticker
        self.depth_event.set()
        self._tickers_by_id[id(contract)] = ticker
        return ticker

    def cancelMktDepth(self, contract, isSmartDepth=False):
        self.cancel_depth.append(contract)

    def reqMktDepthExchanges(self):
        self.depth_exchange_calls += 1
        return list(self.depth_exchanges)

    def reqMktData(self, contract, genericTickList, snapshot, regulatorySnapshot):
        req_id = None
        if not self.force_missing_market_req_id:
            req_id = self._allocate_req_id()
        ticker = DummyTicker(contract, req_id=req_id, pending_event=self.pendingTickersEvent)
        if req_id is not None:
            self.wrapper.register(req_id, ticker, "mktData")
        self.market_data_requests.append((contract, genericTickList, snapshot, regulatorySnapshot))
        self.last_market_ticker = ticker
        self.market_event.set()
        self._tickers_by_id[id(contract)] = ticker
        return ticker

    def cancelMktData(self, contract):
        self.cancel_market_data.append(contract)

    def ticker(self, contract):
        return self._tickers_by_id.get(id(contract))

    def reqTickByTickData(self, contract, tickType, numberOfTicks, ignoreSize):
        req_id = self._allocate_req_id()
        ticker = DummyTicker(contract, req_id=req_id, pending_event=self.pendingTickersEvent)
        self.wrapper.register(req_id, ticker, "tickByTick")
        self.tick_by_tick_requests.append((contract, tickType, numberOfTicks, ignoreSize))
        self.last_tick_ticker = ticker
        self.tick_event.set()
        self._tickers_by_id[id(contract)] = ticker
        return ticker

    def cancelTickByTickData(self, contract, tickType):
        self.cancel_tick_by_tick.append((contract, tickType))

    def placeOrder(self, contract, order):
        order.orderId = self.next_order_id
        self.next_order_id += 1
        status = SimpleNamespace(
            status="Submitted",
            filled=0.0,
            remaining=float(getattr(order, "totalQuantity", 0.0) or 0.0),
            avgFillPrice=0.0,
        )
        trade = SimpleNamespace(contract=contract, order=order, orderStatus=status)
        self.orders.append(trade)
        return trade

    async def reqHistoricalTicksAsync(
        self,
        contract,
        startDateTime,
        endDateTime,
        numberOfTicks,
        whatToShow,
        useRth=False,
        ignoreSize=False,
        miscOptions=None,
    ):
        self.historical_tick_requests.append(
            (
                contract,
                startDateTime,
                endDateTime,
                numberOfTicks,
                whatToShow,
                useRth,
                ignoreSize,
            )
        )
        return list(self.historical_ticks)


async def instant_runner(func, ib):
    return func(ib)


async def _prepare_order_service(order_id: int) -> tuple[OrderExecutionService, Any, DummyIBClient, Any]:
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    stock_result = OrderResult(
        order_id=order_id,
        status="Submitted",
        filled=0.0,
        remaining=0.0,
        avg_fill_price=None,
        contract={"symbol": "AAPL", "secType": "STK", "exchange": "SMART"},
    )
    ib_client = DummyIBClient(stock_result=stock_result)
    settings = OrdersServiceSettings(redis_channel_prefix="test.ib.")
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        order_source=OrderSource.MANUAL,
    )

    record = await service.submit_order(submission)
    return service, engine, ib_client, record


def test_connect_and_disconnect():
    async def main():
        settings = IBGatewaySettings(host="ib", port=4002, client_id=7)
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib)

        await client.connect()
        assert fake_ib.connect_calls == [("ib", 4002, 7, settings.connect_timeout, settings.read_only)]
        await client.disconnect()
        assert fake_ib.disconnect_called

    asyncio.run(main())


def test_connect_failure_disconnects_client():
    async def main():
        settings = IBGatewaySettings()

        class FailingIB(FakeIB):
            async def connectAsync(self, host, port, clientId, timeout, readonly):  # type: ignore[override]
                await super().connectAsync(host, port, clientId, timeout, readonly)
                raise TimeoutError("connect timeout")

        failing_ib = FailingIB()
        client = IBAsyncClient(settings, ib_factory=lambda: failing_ib)

        with pytest.raises(IBConnectionError):
            await client.connect()

        assert failing_ib.disconnect_called

    asyncio.run(main())


def test_connect_retries_on_client_id_conflict():
    async def main():
        settings = IBGatewaySettings(
            host="ib",
            port=4002,
            client_id=7,
            client_id_fallbacks=(107,),
        )

        class ConflictIB(FakeIB):
            def __init__(self, *, should_fail: bool) -> None:
                super().__init__()
                self.should_fail = should_fail
                self.errorEvent = DummyEvent()

            async def connectAsync(self, host, port, clientId, timeout, readonly):  # type: ignore[override]
                await super().connectAsync(host, port, clientId, timeout, readonly)
                if self.should_fail:
                    self.errorEvent.emit((-1, 326, "Unable to connect as the client id is already in use.", None))
                    raise TimeoutError("client id already in use")

        first = ConflictIB(should_fail=True)
        second = ConflictIB(should_fail=False)
        instances = [first, second]

        client = IBAsyncClient(settings, ib_factory=lambda: instances.pop(0))

        await client.connect()

        assert first.disconnect_called
        assert first.connect_calls == [
            ("ib", 4002, 7, settings.connect_timeout, settings.read_only)
        ]
        assert second.connect_calls == [
            ("ib", 4002, 107, settings.connect_timeout, settings.read_only)
        ]
        assert client.client_id == 107

    asyncio.run(main())


def test_account_summary_and_positions():
    async def main():
        settings = IBGatewaySettings()
        fake_ib = FakeIB()
        fake_ib.account_values = [
            SimpleNamespace(account="DU123", tag="TotalCashValue", value="1000", currency="USD")
        ]
        fake_ib.positions_data = [
            SimpleNamespace(
                account="DU123",
                contract=SimpleNamespace(
                    conId=1,
                    symbol="AAPL",
                    secType="STK",
                    exchange="SMART",
                    currency="USD",
                ),
                position=10,
                avgCost=150.5,
            )
        ]

        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        summary = await client.get_account_summary()
        assert summary == [AccountSummaryItem(account="DU123", tag="TotalCashValue", value="1000", currency="USD")]

        positions = await client.get_positions()
        assert positions == [
            PositionItem(
                account="DU123",
                contract_id=1,
                symbol="AAPL",
                sec_type="STK",
                exchange="SMART",
                currency="USD",
                position=10.0,
                avg_cost=150.5,
            )
        ]

    asyncio.run(main())


def test_place_orders_and_errors(monkeypatch):
    async def main():
        settings = IBGatewaySettings()
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        stock_request = StockOrderRequest(
            symbol="AAPL",
            side="BUY",
            quantity=5,
            order_type="MKT",
        )
        stock_result = await client.place_stock_order(stock_request)
        assert stock_result.status == "Submitted"
        assert stock_result.order_id == 9001

        future_request = FutureOrderRequest(
            symbol="ES",
            side="SELL",
            quantity=2,
            order_type="LMT",
            limit_price=4300.5,
        )
        future_result = await client.place_future_order(future_request)
        assert future_result.order_id == 9002

        bad_request = FutureOrderRequest(
            symbol="ES",
            side="BUY",
            quantity=1,
            order_type="LMT",
        )
        with pytest.raises(IBOrderError):
            await client.place_future_order(bad_request)

    monkeypatch.setattr(
        "src.ib.orders._nearest_future_expiry",
        lambda symbol, today=None: "20240621",
    )

    asyncio.run(main())


def test_historical_data_conversion():
    async def main():
        settings = IBGatewaySettings()
        fake_ib = FakeIB()
        fake_ib.historical_data = [
            SimpleNamespace(
                date="20240101 10:00:00",
                open=1.0,
                high=2.0,
                low=0.5,
                close=1.5,
                volume=100,
                wap=1.2,
                barCount=10,
            )
        ]

        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        bars = await client.get_historical_data(SimpleNamespace(symbol="AAPL"))
        assert len(bars) == 1
        bar = bars[0]
        assert bar.open == 1.0
        assert bar.volume == 100.0

    asyncio.run(main())


def test_stream_real_time_price():
    async def main():
        settings = IBGatewaySettings(market_data_queue_size=2)
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        stream = client.stream_real_time_price(SimpleNamespace(symbol="AAPL"))
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.market_event.wait()
        fake_ib.market_event.clear()
        ticker = fake_ib.last_market_ticker
        assert ticker is not None
        await asyncio.sleep(0)
        assert len(fake_ib.pendingTickersEvent.handlers) == 1
        ticker.push_price(
            bid=101.0,
            ask=101.5,
            last=101.2,
            lastSize=3,
            close=100.5,
            bidSize=10,
            askSize=12,
            open=99.5,
            high=102.0,
            low=98.75,
            volume=5000,
        )

        tick = await asyncio.wait_for(task, 0.2)
        assert tick.bid == 101.0
        assert tick.bid_size == 10
        assert tick.volume == 5000
        await agen.aclose()
        assert len(fake_ib.cancel_market_data) == 1
        cancel_arg = fake_ib.cancel_market_data[0]
        assert cancel_arg is fake_ib.market_data_requests[0][0]
        assert len(fake_ib.pendingTickersEvent.handlers) == 0

    asyncio.run(main())


def test_stream_real_time_price_without_req_id():
    async def main():
        settings = IBGatewaySettings(market_data_queue_size=2)
        fake_ib = FakeIB()
        fake_ib.force_missing_market_req_id = True
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        stream = client.stream_real_time_price(SimpleNamespace(symbol="AAPL"))
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.market_event.wait()
        fake_ib.market_event.clear()
        ticker = fake_ib.last_market_ticker
        assert ticker is not None
        await asyncio.sleep(0)
        assert len(fake_ib.pendingTickersEvent.handlers) == 1
        ticker.push_price(
            bid=101.0,
            ask=101.5,
            last=101.2,
            lastSize=3,
            close=100.5,
            bidSize=10,
            askSize=12,
            open=99.5,
            high=102.0,
            low=98.75,
            volume=5000,
        )

        tick = await asyncio.wait_for(task, 0.2)
        assert tick.ask == 101.5
        await agen.aclose()
        assert len(fake_ib.cancel_market_data) == 1
        cancel_arg = fake_ib.cancel_market_data[0]
        assert cancel_arg is fake_ib.market_data_requests[0][0]
        assert len(fake_ib.pendingTickersEvent.handlers) == 0

    asyncio.run(main())


def test_stream_market_depth():
    async def main():
        settings = IBGatewaySettings(market_data_queue_size=2)
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        stream = client.stream_market_depth(SimpleNamespace(symbol="AAPL"), depth=5)
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.depth_event.wait()
        fake_ib.depth_event.clear()
        ticker = fake_ib.last_depth_ticker
        assert ticker is not None
        await asyncio.sleep(0)
        assert fake_ib.depth_exchange_calls == 1
        bids = [SimpleNamespace(price=100.0, size=1.0, marketMaker="MM1", position=0)]
        asks = [SimpleNamespace(price=101.0, size=2.0, marketMaker="MM2", position=0)]
        ticker.push_dom(bids, asks)

        snapshot = await asyncio.wait_for(task, 0.2)
        assert snapshot.bids[0] == DOMLevel(price=100.0, size=1.0, market_maker="MM1", position=0)
        assert snapshot.exchanges == (
            {
                "exchange": "CME",
                "secType": "FUT",
                "listingExchange": "CME",
                "description": "CME Futures",
                "dataType": "DEEP",
                "aggGroup": 2,
            },
        )
        await agen.aclose()
        assert len(fake_ib.cancel_depth) == 1
        cancel_arg = fake_ib.cancel_depth[0]
        assert cancel_arg is fake_ib.depth_requests[0][0]

    asyncio.run(main())


def test_stream_market_depth_without_req_id():
    async def main():
        settings = IBGatewaySettings(market_data_queue_size=2)
        fake_ib = FakeIB()
        fake_ib.force_missing_depth_req_id = True
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        stream = client.stream_market_depth(SimpleNamespace(symbol="AAPL"), depth=5)
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.depth_event.wait()
        fake_ib.depth_event.clear()
        ticker = fake_ib.last_depth_ticker
        assert ticker is not None
        await asyncio.sleep(0)
        bids = [SimpleNamespace(price=100.0, size=1.0, marketMaker="MM1", position=0)]
        asks = [SimpleNamespace(price=101.0, size=2.0, marketMaker="MM2", position=0)]
        ticker.push_dom(bids, asks)

        await asyncio.wait_for(task, 0.2)
        await agen.aclose()
        assert len(fake_ib.cancel_depth) == 1
        cancel_arg = fake_ib.cancel_depth[0]
        assert cancel_arg is fake_ib.depth_requests[0][0]

    asyncio.run(main())


def test_stream_tick_by_tick_data():
    async def main():
        settings = IBGatewaySettings(market_data_queue_size=2)
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        stream = client.stream_tick_by_tick_data(SimpleNamespace(symbol="EURUSD"))
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.tick_event.wait()
        fake_ib.tick_event.clear()
        ticker = fake_ib.last_tick_ticker
        assert ticker is not None
        attrib = SimpleNamespace(bidPastLow=True, askPastHigh=False)
        tick = SimpleNamespace(
            time=datetime(2024, 5, 1, 12, 0, tzinfo=timezone.utc),
            bidPrice=1.1,
            askPrice=1.2,
            bidSize=1_000_000,
            askSize=2_000_000,
            tickAttribBidAsk=attrib,
        )
        ticker.push_tick_by_tick(tick)

        payload = await asyncio.wait_for(task, 0.2)
        assert isinstance(payload, TickByTickBidAsk)
        assert payload.bid_price == 1.1
        assert payload.bid_past_low is True
        await agen.aclose()
        assert fake_ib.cancel_tick_by_tick
        contract, tick_type = fake_ib.cancel_tick_by_tick[0]
        assert getattr(contract, "symbol", None) == "EURUSD"
        assert tick_type == "BidAsk"

    asyncio.run(main())


def test_get_historical_ticks():
    async def main():
        settings = IBGatewaySettings()
        fake_ib = FakeIB()
        fake_ib.historical_ticks = [
            SimpleNamespace(
                time=datetime(2024, 5, 1, 12, 0, tzinfo=timezone.utc),
                priceBid=1.1,
                priceAsk=1.2,
                sizeBid=1_000_000,
                sizeAsk=2_000_000,
                tickAttribBidAsk=SimpleNamespace(bidPastLow=False, askPastHigh=True),
            )
        ]

        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        ticks = await client.get_historical_ticks(SimpleNamespace(symbol="EURUSD"), what_to_show="BID_ASK")
        assert len(ticks) == 1
        assert isinstance(ticks[0], HistoricalTickBidAsk)
        assert ticks[0].ask_past_high is True
        assert fake_ib.historical_tick_requests[0][4] == "BID_ASK"

    asyncio.run(main())


@pytest.mark.anyio
async def test_order_status_event_handles_trade_object_and_matches_order():
    service, engine, _ib_client, record = await _prepare_order_service(321)
    try:
        client = IBAsyncClient(IBGatewaySettings())
        updates: list[Any] = []

        def capture(update):
            updates.append(update)

        client._dispatch_trade_update = capture  # type: ignore[assignment]

        trade = SimpleNamespace(
            order=SimpleNamespace(orderId=321, clientId=1),
            orderStatus=SimpleNamespace(
                status="Filled",
                filled=float(record.quantity or 0.0),
                remaining=0.0,
                avgFillPrice=170.25,
                lastFillPrice=170.25,
                clientId=1,
            ),
        )

        client._on_order_status_event(trade)
        assert updates, "trade updates should be captured"
        update = updates[-1]
        assert isinstance(update.ib_order_id, (int, str))
        assert int(update.ib_order_id) == 321

        updated_record = await service.handle_trade_update(update)
        assert updated_record is not None
        assert updated_record.filled_quantity == pytest.approx(float(record.quantity or 0.0))
    finally:
        await service.shutdown()
        await engine.dispose()


@pytest.mark.anyio
async def test_order_status_event_handles_raw_arguments_and_matches_order():
    service, engine, _ib_client, record = await _prepare_order_service(654)
    try:
        client = IBAsyncClient(IBGatewaySettings())
        updates: list[Any] = []

        def capture(update):
            updates.append(update)

        client._dispatch_trade_update = capture  # type: ignore[assignment]

        client._on_order_status_event(654, "Filled", float(record.quantity or 0.0), 0.0, 171.5, 0, 0, 171.5, 1)
        assert updates, "trade updates should be captured"
        update = updates[-1]
        assert isinstance(update.ib_order_id, (int, str))
        assert int(update.ib_order_id) == 654

        updated_record = await service.handle_trade_update(update)
        assert updated_record is not None
        assert updated_record.filled_quantity == pytest.approx(float(record.quantity or 0.0))
    finally:
        await service.shutdown()
        await engine.dispose()
