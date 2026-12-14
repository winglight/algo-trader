"""Native IB callback fixture with outbound result queries disabled."""

from datetime import datetime, timezone
from itertools import count

from ib_async import IB, ContractDetails, Execution, Order, OrderState, Stock

from algo_trader_broker_adapter_ibkr_paper import IBKRPaperAdapter
from algo_trader_broker_adapter_ibkr_paper.cash_control import validate_close
from algo_trader_broker_adapter_ibkr_paper.client import IBAsyncClient
from algo_trader_broker_adapter_ibkr_paper.options_account_native import PortfolioSubscription
from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings


class IBCashNativeFixture:
    def __init__(self, monkeypatch, account, deletes):
        self.account = account
        self.contract = Stock("SPY", "SMART", "USD", conId=100)
        self.updates = []
        self.ib = ib = IB()
        self.client = client = IBAsyncClient(IBGatewaySettings())
        client._ib, client._connected_since = ib, datetime.now(timezone.utc)
        client._connected.set()
        self.adapter = IBKRPaperAdapter({}, client=client)
        ids = count(1000)
        monkeypatch.setattr(ib, "isConnected", lambda: True)
        monkeypatch.setattr(ib, "managedAccounts", lambda: [account])
        monkeypatch.setattr(ib.client, "getReqId", lambda: next(ids))
        monkeypatch.setattr(client, "_dispatch_trade_update", self.updates.append)
        ib.orderStatusEvent += client._on_order_status_event
        ib.execDetailsEvent += client._on_exec_details_event
        ib.client.clientId = ib.wrapper.clientId = 40
        ib.client.connState, ib.client._serverVersion = ib.client.CONNECTED, 178
        def portfolio_subscription(subscribe, native_account):
            assert subscribe is True and native_account == account
            ib.wrapper.accountDownloadEnd(account)

        monkeypatch.setattr(ib.client, "reqAccountUpdates", portfolio_subscription)
        ib.ati_positions = PortfolioSubscription(ib, account, lambda: None)

        async def details(request):
            assert request.symbol == "SPY" and request.secType == "STK"
            return [ContractDetails(contract=self.contract, minTick=.01, minSize=1, sizeIncrement=1)]

        monkeypatch.setattr(ib, "reqContractDetailsAsync", details)

        for method in ("reqOpenOrders", "reqAllOpenOrders", "reqCompletedOrders", "reqExecutions",
                       "reqPositions", "reqPositionsMulti"):
            def reject(*args, method=method):
                raise AssertionError(f"Unexpected outbound broker result request: {method}")

            monkeypatch.setattr(ib.client, method, reject)

        def funds(req_id, native_account, model, ledger):
            assert native_account == account and not model
            for tag, value, currency in (
                ("Currency", "USD", "BASE"), ("NetLiquidation", "100", "USD"),
                ("TotalCashValue", "80", "USD"), ("AvailableFunds", "80", "USD"), ("accountReady", "true", ""),
            ):
                ib.wrapper.accountUpdateMulti(req_id, account, "", tag, value, currency)
            ib.wrapper.accountUpdateMultiEnd(req_id)

        monkeypatch.setattr(ib.client, "reqAccountUpdatesMulti", funds)
        monkeypatch.setattr(ib.client, "cancelAccountUpdatesMulti", lambda _: None)

        def socket_send(raw):
            fields = raw[4:].split(b"\0")
            assert fields[0] == b"4" and fields[2] == b"990"
            deletes.append(raw)

        monkeypatch.setattr(ib.client.conn, "sendMsg", socket_send)

    def position(self, quantity):
        self.ib.wrapper.updatePortfolio(self.contract, quantity, 20.0, quantity * 20.0, 20.0, 0.0, 0.0, self.account)

    def publish(self, native_id, reference, side, quantity, status, *, filled=0, execution_id=None, position=None):
        order_id = int(native_id)
        permanent = 20000 + order_id
        native_status = {"new": "Submitted", "pending_cancel": "PendingCancel", "filled": "Filled",
                         "partially_filled": "Submitted", "canceled": "Cancelled"}[status]
        order = Order(orderId=order_id, clientId=40, permId=permanent, orderRef=reference,
                      account=self.account, action=side, orderType="LMT", totalQuantity=quantity,
                      lmtPrice=20, tif="DAY")
        self.ib.wrapper.openOrder(order_id, self.contract, order, OrderState(status="PendingSubmit"))
        self.ib.wrapper.orderStatus(order_id, native_status, filled, quantity - filled, 20.0 if filled else 0.0,
                                    permanent, 0, 20.0 if filled else 0.0, 40, "", 0.0)
        if execution_id is not None:
            self.ib.wrapper.execDetails(-1, self.contract, Execution(
                execId=execution_id, time=datetime.now(timezone.utc), acctNumber=self.account,
                side="BOT" if side == "BUY" else "SLD", shares=filled, price=20.0,
                permId=permanent, clientId=40, orderId=order_id, cumQty=filled,
                avgPrice=20.0, orderRef=reference,
            ))
        if position is not None:
            self.position(position)
        collected, self.updates[:] = tuple(self.updates), []
        return collected

    async def validate(self, request):
        await validate_close(self.ib, self.contract,
                             Order(account=request.account, action=request.side, totalQuantity=request.quantity))

    async def close(self):
        self.client._connected.clear()
        self.client._close_portfolio_stream(self.ib)
        self.client._ib = None
        self.ib.client.connState = self.ib.client.DISCONNECTED
        await self.client._shutdown_sync_executor()
