import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.copilot_service.latest_price import LatestPrice
from src.strategy_spec_service.copilot_live_entry import LiveEntryMonitor

IDENTITY = ("MNQ", 42, "MNQZ6")
CONTRACT = dict(symbol="MNQ", secType="FUT", conId=42, localSymbol="MNQZ6", exchange="CME")


def create_monitor(clock, on_price):
    started = asyncio.Event()
    released = asyncio.Event()

    async def start(request):
        assert request.enable_latest_price and not request.enable_bars and not request.enable_ticker
        assert request.contract == CONTRACT
        started.set()
        return SimpleNamespace(subscription_id="MNQ")

    async def stop(request):
        assert request.subscription_id == "MNQ" and request.enable_latest_price is False
        assert request.enable_bars is None
        released.set()

    broker = SimpleNamespace(qualify_contract=AsyncMock(return_value=CONTRACT))
    market = SimpleNamespace(start_subscription=AsyncMock(side_effect=start), stop_subscription=AsyncMock(side_effect=stop))
    monitor = LiveEntryMonitor(broker, AsyncMock(return_value=market), clock, on_price, AsyncMock())
    return monitor, market, started, released


@pytest.mark.asyncio
async def test_admission_shares_the_latest_price_subscription_and_rejects_stale_data():
    now = datetime(2026, 12, 10, 20, 0, 5, tzinfo=timezone.utc)
    on_price = AsyncMock()
    monitor, market, started, released = create_monitor(lambda: now, on_price)
    try:
        waiting = asyncio.gather(*(monitor.price_for_admission(IDENTITY) for _ in range(2)))
        await asyncio.wait_for(started.wait(), 1)
        monitor.observe(("MNQ", 99, "MNQH7"), LatestPrice(now, Decimal("26200")))
        monitor.observe(IDENTITY, LatestPrice(now-timedelta(seconds=16), Decimal("26070")))
        monitor.observe(IDENTITY, LatestPrice(now, Decimal("26103.75")))
        first, second = await waiting
        assert first == second and first.price == Decimal("26103.75")
        await asyncio.wait_for(released.wait(), 1)
        market.start_subscription.assert_awaited_once()
        market.stop_subscription.assert_awaited_once()
        on_price.assert_not_awaited()
    finally:
        await monitor.close()


@pytest.mark.asyncio
async def test_confirmed_plans_share_latest_price_and_release_the_subscription():
    now = datetime(2026, 11, 26, 5, 45, 5, tzinfo=timezone.utc)
    plans = {op:{"operationId":op, "status":"waiting_entry", "expiresAt":(now+timedelta(minutes=10)).timestamp(),
                 "liveEntrySince":(now-timedelta(seconds=3)).isoformat(), "conditionalPlan":{
                     "symbol":"MNQ", "side":"sell", "stopLossPrice":"26416.50", "takeProfitPrice":"26321.50",
                     "breakoutPrice":"26369.25", "entryPriceBoundary":"26355", "tickSize":".25",
                     "priceEvidence":source, "contract":{"id":42, "localSymbol":"MNQZ6"},
                 }} for op, source in (("one", "market_data_latest_price_after_close"), ("two", "live_trade_after_close"))}
    observed = []

    async def on_price(operation, identity, quote):
        observed.append((operation, identity, quote.price))
        monitor.update({**plans[operation], "status":"submitted"})

    monitor, market, started, released = create_monitor(lambda: now, on_price)
    try:
        for plan in plans.values():
            monitor.update(plan)
        await asyncio.wait_for(started.wait(), 1)
        for price, timestamp in (("26356", now-timedelta(seconds=3)), ("26354.75", now), ("26355", now)):
            monitor.observe(IDENTITY, LatestPrice(timestamp, Decimal(price)))
        await asyncio.wait_for(released.wait(), 1)
        market.start_subscription.assert_awaited_once()
        assert observed == [(op, IDENTITY, Decimal("26355")) for op in plans]
        monitor.on_unavailable.assert_not_awaited()
    finally:
        await monitor.close()
