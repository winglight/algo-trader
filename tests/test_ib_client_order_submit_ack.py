from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings
from algo_trader_broker_adapter_ibkr_paper.client import IBAsyncClient, _build_execution_update, _trade_to_update


class _PendingTrade:
    def __init__(self) -> None:
        self.order = SimpleNamespace(orderId=0, permId=None)
        self.orderStatus = SimpleNamespace(
            status="",
            filled=0.0,
            remaining=1.0,
            avgFillPrice=None,
        )
        self.contract = {"symbol": "MNQ", "exchange": "CME"}

    def isDone(self) -> bool:
        return False


class _AckingIB:
    def __init__(self, trade: _PendingTrade) -> None:
        self.trade = trade
        self.wait_calls = 0

    async def placeOrderAsync(self, contract, order):
        return self.trade

    async def waitOnUpdateAsync(self) -> None:
        self.wait_calls += 1
        if self.wait_calls == 1:
            self.trade.order.orderId = 321
            self.trade.orderStatus.status = "Submitted"
        await asyncio.sleep(0)


class _ExecutionsIB:
    def __init__(self) -> None:
        self.filters: list[object] = []

    async def reqExecutionsAsync(self, execution_filter=None):
        self.filters.append(execution_filter)
        return []


class _Event:
    def __init__(self) -> None:
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self


class _ConnectableIB:
    def __init__(self, *, connected: bool = True) -> None:
        self.connected = connected
        self.errorEvent = _Event()
        self.disconnect_calls = 0

    async def connectAsync(self, *_args, **_kwargs):
        self.connected = True

    def isConnected(self) -> bool:
        return self.connected

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False


@pytest.mark.asyncio
async def test_place_order_returns_after_submission_ack_without_waiting_for_fill() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    trade = _PendingTrade()
    ib = _AckingIB(trade)

    result = await asyncio.wait_for(
        client._place_order_async(ib, object(), SimpleNamespace(orderId=0, permId=None)),
        timeout=0.2,
    )

    assert result.order_id == 321
    assert result.status == "Submitted"
    assert ib.wait_calls == 1


@pytest.mark.asyncio
async def test_request_executions_formats_since_in_ib_timestamp_timezone(monkeypatch) -> None:
    client = IBAsyncClient(IBGatewaySettings(account="DU9956252"))
    ib = _ExecutionsIB()

    async def fake_run(func):
        return await func(ib)

    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)

    await client.request_executions(datetime(2026, 6, 19, 15, 20, tzinfo=timezone.utc))

    assert len(ib.filters) == 1
    execution_filter = ib.filters[0]
    assert execution_filter is not None
    assert execution_filter.time == "20260619 11:20:00"
    assert execution_filter.acctCode == "DU9956252"


@pytest.mark.asyncio
async def test_request_executions_formats_string_since_for_ib_timezone(monkeypatch) -> None:
    client = IBAsyncClient(IBGatewaySettings())
    ib = _ExecutionsIB()

    async def fake_run(func):
        return await func(ib)

    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)

    await client.request_executions("2026-06-19T15:20:00+00:00")

    execution_filter = ib.filters[0]
    assert execution_filter is not None
    assert execution_filter.time == "20260619 11:20:00"


@pytest.mark.asyncio
async def test_stale_connected_event_emits_restored_after_reconnect() -> None:
    stale_ib = _ConnectableIB(connected=False)
    fresh_ib = _ConnectableIB(connected=True)
    client = IBAsyncClient(
        IBGatewaySettings(host="ib-gateway", port=4004, client_id=40),
        ib_factory=lambda: fresh_ib,
        reconnect_cooldown=0.0,
    )
    client._ib = stale_ib
    client._connected.set()
    states: list[tuple[str, str | None]] = []

    def listener(state, payload):
        states.append((state, payload.get("reconnect_reason")))

    client.add_connection_listener(listener)

    connected = await client.ensure_connected()

    assert connected is fresh_ib
    assert ("reconnecting", "stale_connection") in states
    assert ("restored", "stale_connection") in states


def test_trade_update_does_not_treat_order_id_as_perm_id_identifier() -> None:
    trade = SimpleNamespace(
        order=SimpleNamespace(orderId=290, permId=None),
        orderStatus=SimpleNamespace(
            status="Submitted",
            filled=0.0,
            remaining=1.0,
            avgFillPrice=None,
            lastFillPrice=None,
            lastFillQty=None,
            commission=None,
            whyHeld=None,
            warningText=None,
        ),
        contract=SimpleNamespace(symbol="MES", exchange="CME"),
        commissionReport=None,
        advancedError=None,
        warningText=None,
        log=[],
    )

    update = _trade_to_update(trade, "orderStatusEvent")

    assert update.adapter_order_id == "290"
    assert isinstance(update.message, dict)
    assert "order_identifier" not in update.message


def test_execution_update_extracts_dict_commission_report_metrics() -> None:
    update = _build_execution_update(
        {
            "orderId": 5837,
            "execId": "0000e1a7.6a434733.01.01",
            "time": "20260615 03:17:11",
            "price": 30214.25,
            "shares": 1,
            "cumQty": 1,
            "avgPrice": 30214.25,
            "permId": 1527727119,
        },
        source="commissionReportEvent",
        commission_report={
            "execId": "0000e1a7.6a434733.01.01",
            "commission": 0.62,
            "currency": "USD",
            "realizedPNL": 129.88,
        },
    )

    assert update is not None
    assert update.adapter_order_id == "5837"
    assert update.commission == pytest.approx(0.62)
    assert update.realized_pnl == pytest.approx(129.88)
    assert update.message["execution"]["execId"] == "0000e1a7.6a434733.01.01"
    assert update.message["execution"]["permId"] == 1527727119
    assert update.message["commissionReport"]["realizedPNL"] == pytest.approx(129.88)


def test_execution_update_ignores_empty_zero_commission_report_placeholder() -> None:
    update = _build_execution_update(
        {
            "orderId": 5837,
            "execId": "0000e1a7.6a434733.01.01",
            "time": "20260615 03:17:11",
            "price": 30214.25,
            "shares": 1,
            "cumQty": 1,
            "avgPrice": 30214.25,
            "permId": 1527727119,
        },
        source="commissionReportEvent",
        commission_report={
            "execId": "",
            "commission": 0.0,
            "currency": "USD",
            "realizedPNL": 0.0,
        },
    )

    assert update is not None
    assert update.commission is None
    assert update.realized_pnl is None
    assert update.message["commissionReport"]["commission"] == pytest.approx(0.0)
    assert update.message["commissionReport"]["realizedPNL"] == pytest.approx(0.0)


def test_execution_update_preserves_commission_but_ignores_zero_realized_placeholder() -> None:
    update = _build_execution_update(
        {
            "orderId": 5837,
            "execId": "0000e1a7.6a434733.01.01",
            "time": "20260615 03:17:11",
            "price": 30214.25,
            "shares": 1,
            "cumQty": 1,
            "avgPrice": 30214.25,
            "permId": 1527727119,
        },
        source="commissionReportEvent",
        commission_report={
            "execId": "0000e1a7.6a434733.01.01",
            "commission": 0.62,
            "currency": "USD",
            "realizedPNL": 0.0,
        },
    )

    assert update is not None
    assert update.commission == pytest.approx(0.62)
    assert update.realized_pnl is None


def test_trade_update_ignores_empty_zero_commission_report_placeholder() -> None:
    trade = SimpleNamespace(
        order=SimpleNamespace(orderId=5837, permId=1527727119),
        orderStatus=SimpleNamespace(
            status="Filled",
            filled=1.0,
            remaining=0.0,
            avgFillPrice=30214.25,
            lastFillPrice=30214.25,
            lastFillQty=1.0,
            commission=None,
            whyHeld=None,
            warningText=None,
        ),
        contract=SimpleNamespace(symbol="MNQ", exchange="CME", secType="FUT"),
        commissionReport={
            "execId": "",
            "commission": 0.0,
            "currency": "USD",
            "realizedPNL": 0.0,
        },
        advancedError=None,
        warningText=None,
        log=[],
    )

    update = _trade_to_update(trade, "commissionReportEvent")

    assert update.commission is None
    assert update.realized_pnl is None
    assert update.message["commissionReport"]["commission"] == pytest.approx(0.0)
    assert update.message["commissionReport"]["realizedPNL"] == pytest.approx(0.0)


def test_trade_place_order_empty_inactive_update_is_non_terminal() -> None:
    trade = SimpleNamespace(
        order=SimpleNamespace(orderId=17624, permId=None, openClose="O"),
        orderStatus=SimpleNamespace(
            status="Inactive",
            filled=0.0,
            remaining=0.0,
            avgFillPrice=0.0,
            lastFillPrice=0.0,
            lastFillQty=0.0,
            commission=None,
            whyHeld=None,
            warningText=None,
        ),
        contract=SimpleNamespace(symbol="MNQ", exchange="CME", secType="FUT"),
        commissionReport=None,
        advancedError=None,
        warningText=None,
        log=[],
    )

    update = _trade_to_update(trade, "trade.placeOrder")

    assert update.status == "PendingSubmit"
    assert update.adapter_metadata["diagnostics"] == {
        "initialNativeStatus": "Inactive"
    }


@pytest.mark.asyncio
async def test_exec_details_event_preserves_execution_identity_fields() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    captured = asyncio.Future()

    async def _handle(update):
        if not captured.done():
            captured.set_result(update)

    client._loop = asyncio.get_running_loop()
    client.set_trade_update_handler(_handle)

    execution = SimpleNamespace(
        orderId=6714,
        execId="0000e1a7.6a149c97.01.01",
        time="20260520 12:43:01",
        price=21123.5,
        shares=1,
        cumQty=1,
        avgPrice=21123.5,
        permId=749055353,
        clientId=101,
        side="SLD",
        lastLiquidity=1,
    )
    contract = SimpleNamespace(symbol="MNQ", exchange="CME", secType="FUT")

    client._on_exec_details_event(7, contract, execution)

    update = await asyncio.wait_for(captured, timeout=0.2)

    assert update.adapter_order_id == "6714"
    assert update.last_fill_quantity == 1
    assert update.last_fill_price == pytest.approx(21123.5)
    assert update.message["execution"]["execId"] == "0000e1a7.6a149c97.01.01"
    assert update.message["execution"]["time"] == "20260520 12:43:01"
    assert update.message["execution"]["shares"] == 1
    assert update.message["execution"]["price"] == pytest.approx(21123.5)
    assert update.message["execution"]["cumQty"] == 1
    assert update.message["execution"]["avgPrice"] == pytest.approx(21123.5)
    assert update.suppress_retry is True


@pytest.mark.asyncio
async def test_live_exec_details_event_remains_retryable() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    captured = asyncio.Future()

    async def _handle(update):
        if not captured.done():
            captured.set_result(update)

    client._loop = asyncio.get_running_loop()
    client.set_trade_update_handler(_handle)
    execution = SimpleNamespace(
        orderId=6715,
        execId="0000e1a7.6a149c97.01.02",
        time="20260520 12:44:01",
        price=21124.0,
        shares=1,
        cumQty=1,
        avgPrice=21124.0,
        permId=749055354,
        clientId=101,
        side="BOT",
        lastLiquidity=1,
    )
    contract = SimpleNamespace(symbol="MNQ", exchange="CME", secType="FUT")

    client._on_exec_details_event(-1, contract, execution)

    update = await asyncio.wait_for(captured, timeout=0.2)
    assert update.suppress_retry is False


@pytest.mark.asyncio
async def test_commission_report_event_without_trade_still_dispatches_update() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    captured = asyncio.Future()

    async def _handle(update):
        if not captured.done():
            captured.set_result(update)

    client._loop = asyncio.get_running_loop()
    client.set_trade_update_handler(_handle)

    execution = SimpleNamespace(
        orderId=6714,
        execId="0000e1a7.6a149c97.01.01",
        time="20260520 12:43:01",
        price=21123.5,
        shares=1,
        cumQty=1,
        avgPrice=21123.5,
        permId=749055353,
    )
    commission_report = SimpleNamespace(
        execId="0000e1a7.6a149c97.01.01",
        commission=1.24,
        realizedPNL=83.75,
        unrealizedPNL=0.0,
    )
    fill = SimpleNamespace(
        execution=execution,
        commissionReport=commission_report,
        time=datetime(2026, 5, 20, 12, 43, 1, tzinfo=timezone.utc),
    )

    client._on_commission_report_event(fill, commission_report)

    update = await asyncio.wait_for(captured, timeout=0.2)

    assert update.adapter_order_id == "6714"
    assert update.commission == pytest.approx(1.24)
    assert update.realized_pnl == pytest.approx(83.75)
    assert update.unrealized_pnl == pytest.approx(0.0)
    assert update.message["commissionReport"]["execId"] == "0000e1a7.6a149c97.01.01"
    assert update.message["execution"]["execId"] == "0000e1a7.6a149c97.01.01"


@pytest.mark.asyncio
async def test_commission_report_event_uses_fill_commission_when_trade_report_missing() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    captured = asyncio.Future()

    async def _handle(update):
        if not captured.done():
            captured.set_result(update)

    client._loop = asyncio.get_running_loop()
    client.set_trade_update_handler(_handle)

    trade = SimpleNamespace(
        order=SimpleNamespace(orderId=6714, permId=749055353),
        orderStatus=SimpleNamespace(
            status="Filled",
            filled=1.0,
            remaining=0.0,
            avgFillPrice=21123.5,
            lastFillPrice=21123.5,
            lastFillQty=1.0,
            commission=None,
            whyHeld=None,
            warningText=None,
        ),
        contract=SimpleNamespace(symbol="MNQ", exchange="CME", secType="FUT"),
        commissionReport=None,
        advancedError=None,
        warningText=None,
        log=[],
    )
    execution = SimpleNamespace(
        orderId=6714,
        execId="0000e1a7.6a149c97.01.01",
        time="20260520 12:43:01",
        price=21123.5,
        shares=1,
        cumQty=1,
        avgPrice=21123.5,
        permId=749055353,
    )
    fill_report = SimpleNamespace(
        execId="0000e1a7.6a149c97.01.01",
        commission=1.24,
        realizedPNL=83.75,
        unrealizedPNL=0.0,
    )
    fill = SimpleNamespace(
        execution=execution,
        commissionReport=fill_report,
        time=datetime(2026, 5, 20, 12, 43, 1, tzinfo=timezone.utc),
    )

    client._on_commission_report_event(trade, fill)

    update = await asyncio.wait_for(captured, timeout=0.2)

    assert update.commission == pytest.approx(1.24)
    assert update.realized_pnl == pytest.approx(83.75)


@pytest.mark.asyncio
async def test_request_completed_orders_converts_completed_trades() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    trade = SimpleNamespace(
        order=SimpleNamespace(orderId=6714, permId=749055353),
        orderStatus=SimpleNamespace(
            status="Filled",
            filled=1.0,
            remaining=0.0,
            avgFillPrice=21123.5,
            lastFillPrice=21123.5,
            lastFillQty=1.0,
            commission=None,
            whyHeld=None,
            warningText=None,
        ),
        contract=SimpleNamespace(symbol="MNQ", exchange="CME", secType="FUT"),
        commissionReport=SimpleNamespace(
            execId="0000e1a7.6a149c97.01.01",
            commission=1.24,
            realizedPNL=83.75,
            unrealizedPNL=0.0,
        ),
        advancedError=None,
        warningText=None,
        log=[],
    )

    class _CompletedIB:
        async def reqCompletedOrdersAsync(self, apiOnly=False):
            assert apiOnly is False
            return [trade]

    client._ib = _CompletedIB()

    async def _fake_runner(func):
        return await func(client._ib)

    client._run_with_ib_async = _fake_runner  # type: ignore[method-assign]

    updates = await client.request_completed_orders()

    assert len(updates) == 1
    assert updates[0].adapter_order_id == "6714"
    assert updates[0].status == "Filled"
    assert updates[0].commission == pytest.approx(1.24)
    assert updates[0].realized_pnl == pytest.approx(83.75)
    assert updates[0].message["source"] == "poll.completed_orders"


@pytest.mark.asyncio
async def test_cancel_order_uses_real_open_order_when_cancel_by_id_is_unavailable() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    real_order = SimpleNamespace(orderId=17617)

    class _IB:
        errorEvent = None

        def __init__(self) -> None:
            self.cancelled = None
            self.trades = [SimpleNamespace(order=real_order)]

        def openTrades(self):
            return self.trades

        def cancelOrder(self, order):
            self.cancelled = order
            self.trades = []

    ib = _IB()

    async def _run(operation):
        return await operation(ib)

    client._run_with_ib_async = _run  # type: ignore[method-assign]

    await client.cancel_order("17617")

    assert ib.cancelled is real_order


@pytest.mark.asyncio
async def test_cancel_order_refreshes_open_orders_before_failing() -> None:
    client = IBAsyncClient(IBGatewaySettings())
    real_order = SimpleNamespace(orderId=17615)

    class _IB:
        errorEvent = None

        def __init__(self) -> None:
            self.cancelled = None
            self.refresh_count = 0

        def openTrades(self):
            return []

        async def reqOpenOrdersAsync(self):
            self.refresh_count += 1
            if self.cancelled is None:
                return [SimpleNamespace(order=real_order)]
            return []

        def cancelOrder(self, order):
            self.cancelled = order

    ib = _IB()

    async def _run(operation):
        return await operation(ib)

    client._run_with_ib_async = _run  # type: ignore[method-assign]

    await client.cancel_order(17615)

    assert ib.cancelled is real_order
