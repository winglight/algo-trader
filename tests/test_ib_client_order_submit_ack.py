from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.common.ib_gateway import IBGatewaySettings
from src.ib.client import IBAsyncClient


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
