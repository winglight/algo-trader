"""Synthetic IB transport for the existing four-service cash main flow.

Uses actual ib_async callbacks and the installed adapter's account/control ports.
No Gateway connection, native certification or external order is involved.
"""

import asyncio
from datetime import datetime, timezone
from itertools import count

from ib_async import IB, Stock, Order, OrderState, Execution, ContractDetails

from algo_trader_broker_adapter_ibkr_paper import IBKRPaperAdapter
from algo_trader_broker_adapter_ibkr_paper.client import IBAsyncClient
from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings
from algo_trader_broker_adapter_ibkr_paper.cash_control import validate_close


class IBCashNativeFixture:
    def __init__(self, monkeypatch, account, entry_ref, close_ref, entry_status, close_status, position, activities, deletes, extra_order=None):
        self.ib = ib = IB()
        self.client = client = IBAsyncClient(IBGatewaySettings())
        client._ib, client._connected_since = ib, datetime.now(timezone.utc)
        client._connected.set()
        self.adapter = IBKRPaperAdapter({}, client=client)
        ids = count(1000)
        monkeypatch.setattr(ib, "isConnected", lambda: True)
        monkeypatch.setattr(ib, "managedAccounts", lambda: [account])
        monkeypatch.setattr(ib.client, "getReqId", lambda: next(ids))
        ib.client.clientId = ib.wrapper.clientId = 40
        ib.client.connState, ib.client._serverVersion = ib.client.CONNECTED, 178
        contract = Stock("SPY", "SMART", "USD", conId=100)

        async def details(request):
            assert request.symbol == "SPY" and request.secType == "STK"
            return [ContractDetails(contract=contract, minTick=.01, minSize=1, sizeIncrement=1)]
        monkeypatch.setattr(ib, "reqContractDetailsAsync", details)

        statuses = {"new": "Submitted", "pending_cancel": "PendingCancel", "filled": "Filled"}
        def orders(done):
            values = [(990, entry_ref, "BUY", entry_status, 1), (991, close_ref, "SELL", close_status, 1)]
            if extra_order:
                values.append((extra_order['order_id'], extra_order['ref'], extra_order['side'], extra_order['status'], extra_order['quantity']))
            for order_id, ref, side, status, quantity in values:
                # The close only exists after the flow has acquired its owned allocation.
                if order_id == 991 and not self.closing:
                    continue
                if (status[0] == "filled") != done:
                    continue
                order = Order(orderId=0 if done else order_id, clientId=0 if done else 40,
                    permId=20000 + order_id, orderRef=ref, account=account, action=side, orderType="LMT",
                    totalQuantity=quantity, lmtPrice=20, tif="DAY", filledQuantity=quantity if done else 0)
                state = OrderState(status=statuses[status[0]])
                if done:
                    ib.wrapper.completedOrder(contract, order, state)
                else:
                    ib.wrapper.openOrder(order_id, contract, order, state)
            if done:
                ib.wrapper.completedOrdersEnd()
            else:
                ib.wrapper.openOrderEnd()
        def completed(api_only):
            assert api_only is False  # Account-wide reconciliation includes manual orders.
            asyncio.get_running_loop().call_soon(orders, True)
        monkeypatch.setattr(ib.client, "reqAllOpenOrders", lambda: asyncio.get_running_loop().call_soon(orders, False))
        monkeypatch.setattr(ib.client, "reqCompletedOrders", completed)

        def executions(req_id, query):
            assert query.acctCode == account
            for activity in activities:
                closing = activity["side"] == "sell"
                order_id = int(activity['order_id'])
                ref = entry_ref if order_id == 990 else close_ref if order_id == 991 else extra_order['ref']
                ib.wrapper.execDetails(req_id, contract, Execution(execId=activity["id"].rsplit("::", 1)[-1],
                    time=datetime.fromisoformat(activity["transaction_time"].replace("Z", "+00:00")),
                    acctNumber=account, side="SLD" if closing else "BOT", shares=float(activity['qty']), price=20.,
                    permId=20000 + order_id, orderRef=ref))
            ib.wrapper.execDetailsEnd(req_id)
        monkeypatch.setattr(ib.client, "reqExecutions", executions)

        def positions(req_id, native_account, model):
            assert native_account == account and not model
            ib.wrapper.positionMulti(req_id, account, "", contract, position[0], 20.)
            ib.wrapper.positionMultiEnd(req_id)
        def funds(req_id, native_account, model, ledger):
            assert native_account == account and not model
            for tag, value, currency in (("Currency", "USD", "BASE"), ("NetLiquidation", "100", "USD"),
                    ("TotalCashValue", "80", "USD"), ("AvailableFunds", "80", "USD"), ("accountReady", "true", "")):
                ib.wrapper.accountUpdateMulti(req_id, account, "", tag, value, currency)
            ib.wrapper.accountUpdateMultiEnd(req_id)
        monkeypatch.setattr(ib.client, "reqPositionsMulti", positions)
        monkeypatch.setattr(ib.client, "cancelPositionsMulti", lambda _: None)
        monkeypatch.setattr(ib.client, "reqAccountUpdatesMulti", funds)
        monkeypatch.setattr(ib.client, "cancelAccountUpdatesMulti", lambda _: None)
        def socket_send(raw):
            fields = raw[4:].split(b"\0")
            assert fields[0] == b"4" and fields[2] == b"990"
            deletes.append(raw)
            entry_status[0] = "pending_cancel"
        monkeypatch.setattr(ib.client.conn, "sendMsg", socket_send)
        self.closing = False

    async def validate(self, request):
        await validate_close(self.ib, Stock(request.symbol, "SMART", request.currency, conId=100),
            Order(account=request.account, action=request.side, totalQuantity=request.quantity))
        self.closing = True

    async def close(self):
        self.client._connected.clear()
        self.client._ib = None
        self.ib.client.connState = self.ib.client.DISCONNECTED
        await self.client._shutdown_sync_executor()
