import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.ib import (
    IBAsyncClient,
    IBGatewaySettings,
    IBConnectionError,
    IBOrderError,
    IBMarketDataError,
    FutureOrderRequest,
    StockOrderRequest,
)
from src.ib.client import (
    AccountSummaryItem,
    PositionItem,
    _build_realtime_price,
    _parse_ib_datetime,
)
from src.ib.market_data import (
    DOMLevel,
    HistoricalTickBidAsk,
    TickByTickBidAsk,
)
from src.orders.trade_update import TradeUpdate


class DummyEvent:
    def __init__(self, value=None):
        self._value = value
        self.handlers: list = []
        self._async_event: asyncio.Event = asyncio.Event()
        self._last_payload = None
        self.await_count = 0

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def emit(self, value=None):
        payload = self._value if value is None else value
        self._last_payload = payload
        for handler in list(self.handlers):
            if isinstance(payload, tuple):
                handler(*payload)
            else:
                handler(payload)
        if not self._async_event.is_set():
            self._async_event.set()

    async def _wait_for_emit(self):
        self.await_count += 1
        await self._async_event.wait()
        payload = self._last_payload
        self._async_event.clear()
        return payload

    def __await__(self):
        return self._wait_for_emit().__await__()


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


def test_build_realtime_price_filters_invalid_values() -> None:
    ticker = SimpleNamespace(
        contract=SimpleNamespace(symbol="AAPL"),
        bid=-1,
        ask="-1",
        last=float("nan"),
        lastSize="-1",
        close=-1,
        bidSize="-1",
        askSize=-1,
        open="4100.5",
        high=4105,
        low=-2,
        volume=float("inf"),
    )

    result = _build_realtime_price(ticker)

    assert result.symbol == "AAPL"
    assert result.bid is None
    assert result.ask is None
    assert result.last is None
    assert result.last_size is None
    assert result.close is None
    assert result.bid_size is None
    assert result.ask_size is None
    assert result.open == pytest.approx(4100.5)
    assert result.high == pytest.approx(4105.0)
    assert result.low is None
    assert result.volume is None


def test_parse_ib_datetime_converts_eastern_string_to_utc() -> None:
    dt = _parse_ib_datetime("20251204 06:06:22")
    assert dt.tzinfo is timezone.utc
    assert dt == datetime(2025, 12, 4, 11, 6, 22, tzinfo=timezone.utc)


def test_parse_ib_datetime_converts_naive_datetime_to_utc() -> None:
    naive = datetime(2025, 6, 15, 15, 30, 0)
    dt = _parse_ib_datetime(naive)
    # June is during daylight saving, so Eastern is UTC-4
    assert dt == datetime(2025, 6, 15, 19, 30, 0, tzinfo=timezone.utc)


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
        self.errorEvent = DummyEvent()
        self.commissionReportEvent = DummyEvent()
        self.pnlEvent = DummyEvent()
        self.req_pnl_calls: list[tuple[str, str]] = []
        self.cancel_pnl_calls: list[tuple[str, str]] = []
        self.execution_requests: list = []
        self.execution_results: list = []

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

    def reqMktDepth(self, contract, numRows, *, isSmartDepth=False):
        req_id = None
        if not self.force_missing_depth_req_id:
            req_id = self._allocate_req_id()
        ticker = DummyTicker(contract, req_id=req_id, pending_event=None)
        if req_id is not None:
            self.wrapper.register(req_id, ticker, "mktDepth")
        ticker.isSmartDepth = isSmartDepth
        self.depth_requests.append((contract, numRows, isSmartDepth))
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

    def reqPnL(self, account, modelCode=""):
        self.req_pnl_calls.append((account, modelCode))
        return SimpleNamespace(account=account, modelCode=modelCode, updateEvent=DummyEvent())

    def cancelPnL(self, account, modelCode=""):
        self.cancel_pnl_calls.append((account, modelCode))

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

    async def waitOnUpdateAsync(self):
        await asyncio.sleep(0)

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

    async def reqExecutionsAsync(self, exec_filter=None):
        self.execution_requests.append(exec_filter)
        return list(self.execution_results)


class AsyncFakeIB(FakeIB):
    def __init__(self):
        super().__init__()
        self.place_order_async_called = False
        self._update_event = asyncio.Event()

    async def placeOrderAsync(self, contract, order):
        trade = super().placeOrder(contract, order)
        trade.orderStatusEvent = DummyEvent(trade)
        trade._done = False

        def _is_done() -> bool:
            return bool(getattr(trade, "_done", False))

        trade.isDone = _is_done  # type: ignore[attr-defined]

        async def _complete() -> None:
            await asyncio.sleep(0)
            status = trade.orderStatus
            status.status = "Filled"
            status.filled = float(getattr(order, "totalQuantity", 0.0) or 0.0)
            status.remaining = 0.0
            trade._done = True
            self._update_event.set()
            trade.orderStatusEvent.emit(trade)

        asyncio.create_task(_complete())
        self.place_order_async_called = True
        return trade

    async def waitOnUpdateAsync(self):
        await self._update_event.wait()
        self._update_event = asyncio.Event()


class SyncWaitOnlyIB:
    def __init__(self) -> None:
        self.wait_calls = 0
        self._trade_done = False
        self._trade = None
        self.updateEvent = DummyEvent()

    def placeOrder(self, contract, order):
        status = SimpleNamespace(
            status="Submitted",
            filled=0.0,
            remaining=float(getattr(order, "totalQuantity", 0.0) or 0.0),
            avgFillPrice=0.0,
        )
        trade = SimpleNamespace(contract=contract, order=order, orderStatus=status)
        self._trade = trade

        def _is_done():
            return self._trade_done

        trade.isDone = _is_done  # type: ignore[attr-defined]

        loop = asyncio.get_running_loop()

        async def _complete() -> None:
            await asyncio.sleep(0)
            self._trade_done = True
            status = trade.orderStatus
            status.status = "Filled"
            status.filled = float(status.remaining or 0.0)
            status.remaining = 0.0
            self.updateEvent.emit(trade)

        loop.create_task(_complete())
        return trade

    def waitOnUpdate(self):
        self.wait_calls += 1
        if not self._trade_done and self._trade is not None:
            status = self._trade.orderStatus
            status.status = "Filled"
            status.filled = float(status.remaining or 0.0)
            status.remaining = 0.0
            self._trade_done = True
            self.updateEvent.emit(self._trade)
        return True


async def instant_runner(func, ib):
    return func(ib)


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


def test_request_executions_applies_since_filter():
    async def main():
        settings = IBGatewaySettings(account="DU123")
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib)

        since = datetime(2024, 5, 3, 8, 34, tzinfo=timezone(timedelta(hours=-4)))
        await client.request_executions(since=since)
        await client.disconnect()

        assert fake_ib.execution_requests, "Expected execution filter to be captured"
        filter_arg = fake_ib.execution_requests[-1]
        assert filter_arg is not None
        assert getattr(filter_arg, "time", None) == "20240503 12:34:00"
        assert getattr(filter_arg, "acctCode", None) == "DU123"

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


def test_submit_order_async_emits_updates_without_cross_loop(caplog):
    caplog.set_level(logging.WARNING)

    updates: list = []
    fake_ib_holder: list[AsyncFakeIB] = []

    async def main():
        settings = IBGatewaySettings()
        fake_ib = AsyncFakeIB()
        fake_ib_holder.append(fake_ib)
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib)

        async def handler(update):
            updates.append(update)

        await client.connect()
        client.set_trade_update_handler(handler)

        contract = SimpleNamespace(symbol="ES", secType="FUT", exchange="CME")
        order = SimpleNamespace(totalQuantity=1)

        result = await client._submit_order(contract, order)

        await asyncio.sleep(0)
        await asyncio.sleep(0)

        await client.disconnect()
        return result

    result = asyncio.run(main())
    fake_ib = fake_ib_holder[0]

    assert fake_ib.place_order_async_called
    assert result.status == "Filled"
    assert any(
        getattr(update, "message", {}) and update.message.get("source") == "trade.orderStatusEvent"
        for update in updates
    )
    assert any(
        getattr(update, "message", {}) and update.message.get("source") == "trade.placeOrder"
        for update in updates
    )
    assert "IB trade wait loop interrupted" not in caplog.text


def test_place_order_fallback_awaits_update_event():
    async def main():
        client = IBAsyncClient(IBGatewaySettings())
        ib = SyncWaitOnlyIB()
        contract = SimpleNamespace(symbol="ES", secType="FUT", exchange="CME")
        order = SimpleNamespace(totalQuantity=1)
        result = await client._place_order_async(ib, contract, order)
        return result, ib, ib.updateEvent.await_count

    result, ib, await_count = asyncio.run(main())

    assert ib.wait_calls == 0
    assert await_count >= 1
    assert result.status == "Filled"
    assert result.remaining == 0.0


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


def test_get_account_pnl_uses_global_event_listener():
    async def main():
        settings = IBGatewaySettings()
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)

        await client.connect()

        async def emit_pnl() -> None:
            await asyncio.sleep(0)
            fake_ib.pnlEvent.emit(SimpleNamespace(account="OTHER", modelCode="", realizedPnL=5.0, unrealizedPnL=6.0))
            fake_ib.pnlEvent.emit(
                SimpleNamespace(
                    account=fake_ib.account_id,
                    modelCode="",
                    realizedPnL=1.25,
                    unrealizedPnL=-0.75,
                )
            )

        emitter = asyncio.create_task(emit_pnl())
        snapshot = await client.get_account_pnl()
        await emitter
        return snapshot, fake_ib

    snapshot, fake_ib = asyncio.run(main())

    assert snapshot == {"RealizedPnL": 1.25, "UnrealizedPnL": -0.75}
    assert fake_ib.req_pnl_calls == [(fake_ib.account_id, "")]
    assert fake_ib.cancel_pnl_calls == []


def test_get_account_pnl_reuses_existing_subscription():
    async def main():
        settings = IBGatewaySettings()
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)

        await client.connect()

        async def emit_snapshot() -> None:
            await asyncio.sleep(0)
            fake_ib.pnlEvent.emit(
                SimpleNamespace(
                    account=fake_ib.account_id,
                    modelCode="",
                    realizedPnL=4.5,
                    unrealizedPnL=1.25,
                )
            )

        first_task = asyncio.create_task(client.get_account_pnl())
        emitter = asyncio.create_task(emit_snapshot())
        first_snapshot = await first_task
        await emitter

        second_snapshot = await client.get_account_pnl()
        return first_snapshot, second_snapshot, fake_ib

    first_snapshot, second_snapshot, fake_ib = asyncio.run(main())

    assert first_snapshot == {"RealizedPnL": 4.5, "UnrealizedPnL": 1.25}
    assert second_snapshot == first_snapshot
    assert fake_ib.req_pnl_calls == [(fake_ib.account_id, "")]


def test_disconnect_cancels_pnl_subscription():
    async def main():
        settings = IBGatewaySettings()
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)

        await client.connect()

        async def emit_snapshot() -> None:
            await asyncio.sleep(0)
            fake_ib.pnlEvent.emit(
                SimpleNamespace(
                    account=fake_ib.account_id,
                    modelCode="",
                    realizedPnL=2.0,
                    unrealizedPnL=3.0,
                )
            )

        task = asyncio.create_task(client.get_account_pnl())
        emitter = asyncio.create_task(emit_snapshot())
        await task
        await emitter

        await client.disconnect()
        return fake_ib

    fake_ib = asyncio.run(main())

    assert fake_ib.cancel_pnl_calls == [(fake_ib.account_id, "")]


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

        contract = SimpleNamespace(
            symbol="AAPL",
            exchange="SMART",
            primaryExchange="NASDAQ",
        )
        stream = client.stream_market_depth(contract, depth=5)
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.depth_event.wait()
        fake_ib.depth_event.clear()
        assert len(fake_ib.depth_requests) == 1
        request_contract, request_rows, request_flag = fake_ib.depth_requests[0]
        assert request_rows == 5
        assert request_flag is False
        assert request_contract is not contract
        assert getattr(request_contract, "exchange", None) == "NASDAQ"
        assert getattr(request_contract, "primaryExchange", None) == "NASDAQ"
        ticker = fake_ib.last_depth_ticker
        assert ticker is not None
        assert ticker.isSmartDepth is False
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

        contract = SimpleNamespace(symbol="AAPL", exchange="SMART")
        stream = client.stream_market_depth(contract, depth=5)
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.depth_event.wait()
        fake_ib.depth_event.clear()
        assert len(fake_ib.depth_requests) == 1
        request_contract, request_rows, request_flag = fake_ib.depth_requests[0]
        assert request_rows == 5
        assert request_flag is True
        assert request_contract is contract
        ticker = fake_ib.last_depth_ticker
        assert ticker is not None
        assert ticker.isSmartDepth is True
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


def test_stream_market_depth_permission_error_triggers_cleanup(caplog):
    caplog.set_level(logging.DEBUG)

    async def main():
        settings = IBGatewaySettings(market_data_queue_size=2)
        fake_ib = FakeIB()
        client = IBAsyncClient(settings, ib_factory=lambda: fake_ib, call_runner=instant_runner)
        await client.connect()

        contract = SimpleNamespace(symbol="AAPL", exchange="SMART", primaryExchange="NASDAQ")
        stream = client.stream_market_depth(contract, depth=5)
        agen = stream.__aiter__()
        task = asyncio.create_task(agen.__anext__())

        await fake_ib.depth_event.wait()
        fake_ib.depth_event.clear()
        ticker = fake_ib.last_depth_ticker
        assert ticker is not None
        assert ticker.reqId is not None

        fake_ib.errorEvent.emit((ticker.reqId, 10089, "Insufficient market depth permissions", None))

        with pytest.raises(IBMarketDataError) as exc:
            await asyncio.wait_for(task, 0.2)

        assert "Error 10089" in str(exc.value)
        await asyncio.sleep(0)

        assert len(fake_ib.cancel_depth) == 1
        cancel_arg = fake_ib.cancel_depth[0]
        assert cancel_arg is fake_ib.depth_requests[0][0]

    asyncio.run(main())

    warning_records = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and record.message == "Market depth subscription failed"
    ]
    assert warning_records, "Expected warning log for market depth permission error"
    assert not any(
        record.levelno == logging.ERROR and record.message == "Market depth subscription failed"
        for record in caplog.records
    )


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


def test_trade_payload_generates_enriched_update():
    settings = IBGatewaySettings()
    client = IBAsyncClient(settings)
    updates: list = []
    client._dispatch_trade_update = updates.append  # type: ignore[assignment]

    status = SimpleNamespace(
        orderId="9001",
        status="Filled",
        filled=10,
        remaining=0,
        avgFillPrice=101.5,
        lastFillPrice=101.5,
        lastFillQty=5,
        realizedPNL=2.0,
        unrealizedPNL=0.0,
        commission=0.5,
        whyHeld="Margin",
    )
    order = SimpleNamespace(orderId="9001", orderRef="client-123", permId=555)
    contract = SimpleNamespace(conId=1, symbol="AAPL", secType="STK", currency="USD")
    commission_report = SimpleNamespace(
        execId="E1",
        commission=0.2,
        currency="USD",
        realizedPNL=1.1,
        unrealizedPNL=-0.5,
    )
    trade = SimpleNamespace(
        orderStatus=status,
        order=order,
        contract=contract,
        commissionReport=commission_report,
        advancedError="Advanced failure",
        log=[SimpleNamespace(message="Rejected: margin", time="20240301 12:00:00")],
    )
    fill_report = SimpleNamespace(commission=0.1, realizedPNL=0.4, unrealizedPNL=0.0, currency="USD")
    execution = SimpleNamespace(
        orderId=9001,
        price=101.75,
        shares=5,
        cumQty=10,
        avgPrice=101.6,
        permId=555,
        clientId=7,
        time="20240301 12:34:56",
        side="BOT",
        lastLiquidity=1,
    )
    fill = SimpleNamespace(
        time="20240301 12:34:56",
        execution=execution,
        commissionReport=fill_report,
    )

    client._on_exec_details_event(trade, fill)
    assert updates, "Trade update was not dispatched"

    update = updates[-1]
    assert isinstance(update.ib_order_id, int)
    assert update.ib_order_id == 9001
    assert update.client_order_id == "client-123"
    assert update.commission == pytest.approx(0.5 + 0.2 + 0.1)
    assert update.realized_pnl == pytest.approx(2.0 + 1.1 + 0.4)
    assert update.unrealized_pnl == pytest.approx(-0.5)
    assert update.last_fill_price == pytest.approx(101.75)
    assert update.filled == pytest.approx(10)
    assert update.event_time == datetime(2024, 3, 1, 12, 34, 56, tzinfo=timezone.utc)

    message = update.message
    assert message["contract"]["symbol"] == "AAPL"
    assert message["commissionReport"]["commission"] == pytest.approx(0.2)
    assert message["fill"]["commissionReport"]["commission"] == pytest.approx(0.1)
    assert message["rejection"]["advancedError"] == "Advanced failure"
    assert message["rejection"]["log"]["message"] == "Rejected: margin"


def test_order_status_warning_text_sets_rejection_reason():
    client = IBAsyncClient(IBGatewaySettings())
    updates: list[TradeUpdate] = []
    client._dispatch_trade_update = updates.append  # type: ignore[assignment]

    status = SimpleNamespace(orderId="5001", status="Inactive", warningText="Order rejected: price too far")
    order = SimpleNamespace(orderId="5001")
    trade = SimpleNamespace(orderStatus=status, order=order)

    client._on_order_status_event(trade)

    assert updates, "Warning text should produce a trade update"
    update = updates[-1]
    assert update.rejection_reason == "Order rejected: price too far"
    assert update.message and update.message["rejection"]["warningText"] == "Order rejected: price too far"


def test_commission_report_event_emits_update():
    client = IBAsyncClient(IBGatewaySettings())
    updates: list[TradeUpdate] = []
    client._dispatch_trade_update = updates.append  # type: ignore[assignment]

    status = SimpleNamespace(orderId="1002", status="Filled")
    order = SimpleNamespace(orderId="1002", orderRef="ref-1")
    contract = SimpleNamespace(conId=5, symbol="ES", secType="FUT", currency="USD")
    commission_report = SimpleNamespace(
        commission=0.75,
        realizedPNL=1.5,
        unrealizedPNL=-0.25,
        currency="USD",
    )
    trade = SimpleNamespace(
        orderStatus=status,
        order=order,
        contract=contract,
        commissionReport=commission_report,
    )

    client._on_commission_report_event(trade)

    assert updates, "Commission report did not dispatch an update"
    update = updates[-1]
    assert update.ib_order_id == 1002
    assert update.commission == pytest.approx(0.75)
    assert update.realized_pnl == pytest.approx(1.5)
    assert update.unrealized_pnl == pytest.approx(-0.25)
    assert update.client_order_id == "ref-1"
    assert update.message and update.message["commissionReport"]["commission"] == pytest.approx(0.75)


def test_commission_report_event_with_standalone_report():
    client = IBAsyncClient(IBGatewaySettings())
    updates: list[TradeUpdate] = []
    client._dispatch_trade_update = updates.append  # type: ignore[assignment]

    status = SimpleNamespace(orderId="2001", status="Filled")
    order = SimpleNamespace(orderId="2001")
    contract = SimpleNamespace(conId=8, symbol="CL", secType="FUT", currency="USD")
    trade = SimpleNamespace(
        orderStatus=status,
        order=order,
        contract=contract,
        commissionReport=None,
    )

    fill = SimpleNamespace(
        execution=SimpleNamespace(orderId=2001, price=82.5, shares=1),
        commissionReport=None,
    )

    commission_report = SimpleNamespace(
        commission=0.42,
        realizedPNL=1.23,
        unrealizedPNL=0.0,
        currency="USD",
    )

    client._on_commission_report_event(trade, fill, commission_report)

    assert updates, "Standalone commission report should dispatch an update"
    update = updates[-1]
    assert update.ib_order_id == 2001
    assert update.commission == pytest.approx(0.42)
    assert update.realized_pnl == pytest.approx(1.23)
    assert update.message and update.message["commissionReport"]["commission"] == pytest.approx(0.42)


def test_commission_report_event_supports_mixed_pnl_casing():
    client = IBAsyncClient(IBGatewaySettings())
    updates: list[TradeUpdate] = []
    client._dispatch_trade_update = updates.append  # type: ignore[assignment]

    status = SimpleNamespace(
        orderId="3001",
        status="Filled",
        commission=0.1,
        realizedPnL=1.5,
        unrealizedPnL=-0.25,
    )
    order = SimpleNamespace(orderId="3001")
    contract = SimpleNamespace(conId=9, symbol="YM", secType="FUT", currency="USD")
    commission_report = SimpleNamespace(
        commission=0.2,
        realizedPnL=0.75,
        unrealizedPnL=0.5,
        currency="USD",
    )
    trade = SimpleNamespace(
        orderStatus=status,
        order=order,
        contract=contract,
        commissionReport=commission_report,
    )

    client._on_commission_report_event(trade)

    assert updates, "Commission report with mixed casing should dispatch an update"
    update = updates[-1]
    assert update.commission == pytest.approx(0.3)
    assert update.realized_pnl == pytest.approx(1.5 + 0.75)
    assert update.unrealized_pnl == pytest.approx(-0.25 + 0.5)


def test_commission_report_event_ignores_missing_values():
    client = IBAsyncClient(IBGatewaySettings())
    updates: list[TradeUpdate] = []
    client._dispatch_trade_update = updates.append  # type: ignore[assignment]

    status = SimpleNamespace(orderId="1003", status="Submitted")
    order = SimpleNamespace(orderId="1003")
    contract = SimpleNamespace(conId=6, symbol="NQ", secType="FUT", currency="USD")
    commission_report = SimpleNamespace(commission=None, realizedPNL=None, unrealizedPNL=None)
    trade = SimpleNamespace(
        orderStatus=status,
        order=order,
        contract=contract,
        commissionReport=commission_report,
    )

    client._on_commission_report_event(trade)

    assert updates, "Commission report without values should still dispatch"
    update = updates[-1]
    assert update.ib_order_id == 1003
    assert update.commission is None
    assert update.realized_pnl is None
    assert update.unrealized_pnl is None


def test_order_status_tuple_path_still_emits_update():
    client = IBAsyncClient(IBGatewaySettings())
    updates: list = []
    client._dispatch_trade_update = updates.append  # type: ignore[assignment]

    client._on_order_status_event(1001, "Filled", "5", "0", "100.5", None, None, None, 77)

    assert updates, "Legacy tuple event did not dispatch an update"
    update = updates[-1]
    assert update.ib_order_id == 1001
    assert update.status == "Filled"
    assert update.filled == pytest.approx(5.0)
    assert "raw" in update.message
