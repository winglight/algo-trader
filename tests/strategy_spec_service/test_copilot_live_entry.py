import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.copilot_live_entry import LiveEntryMonitor


@pytest.mark.asyncio
async def test_confirmed_plans_share_native_last_and_release_the_stream():
    now = datetime(2026, 11, 26, 5, 45, 5, tzinfo=timezone.utc)
    queue = asyncio.Queue()
    closed = asyncio.Event()

    async def ticks():
        try:
            while True:
                yield await queue.get()
        finally:
            closed.set()

    contract = {"symbol":"MNQ", "secType":"FUT", "conId":42, "localSymbol":"MNQZ6", "exchange":"CME"}
    broker = SimpleNamespace(qualify_contract=AsyncMock(return_value=contract),
                             stream_tick_by_tick_data=AsyncMock(return_value=ticks()))
    plans = {op:{"operationId":op, "status":"waiting_entry", "expiresAt":(now+timedelta(minutes=10)).timestamp(),
                 "liveEntrySince":(now-timedelta(seconds=3)).isoformat(), "conditionalPlan":{
                     "symbol":"MNQ", "side":"sell", "stopLossPrice":"26416.50", "takeProfitPrice":"26321.50",
                     "breakoutPrice":"26369.25", "entryPriceBoundary":"26355", "tickSize":".25",
                     "priceEvidence":"live_trade_after_close", "contract":{"id":42, "localSymbol":"MNQZ6"},
                 }} for op in ("one", "two")}
    traded = []

    async def on_trade(operation, identity, trade):
        traded.append((operation, identity, str(trade.price)))
        monitor.update({**plans[operation], "status":"submitted"})

    unavailable = AsyncMock()
    monitor = LiveEntryMonitor(broker, lambda: now, on_trade, unavailable)
    try:
        for plan in plans.values():
            monitor.update(plan)
        for price, timestamp in ((26356, now-timedelta(seconds=3)), (26354.75, now), (26355, now)):
            await queue.put({"time":timestamp.isoformat(), "price":price, "size":1})
        await asyncio.wait_for(closed.wait(), 2)
        broker.stream_tick_by_tick_data.assert_awaited_once_with(contract, tick_type="Last", number_of_ticks=0)
        assert traded == [(op, ("MNQ", 42, "MNQZ6"), "26355") for op in plans]
        unavailable.assert_not_awaited()
    finally:
        await monitor.close()
