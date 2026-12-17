"""Slow UI projections must not delay source prices or erase a TP crossing."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import PositionState, PriceState
from src.risk_service.subscribers import RiskDataMonitor


@pytest.mark.asyncio
async def test_slow_summary_keeps_every_price_evaluation_and_coalesces_only_projections():
    queue = asyncio.Queue()
    publishing = asyncio.Event()
    release = asyncio.Event()
    published = []
    evaluated = []
    closed = []

    async def listener():
        try:
            while True:
                yield await queue.get()
        finally:
            closed.append(True)

    async def publish(**kwargs):
        published.append(kwargs)
        publishing.set()
        await release.wait()

    service = SimpleNamespace(publish_exit_summary_snapshot=AsyncMock(side_effect=publish))
    store = SimpleNamespace(update_price=AsyncMock(side_effect=lambda payload: PriceState(
        symbol=payload["symbol"], latest_price=payload["price"], timestamp=datetime.now(timezone.utc),
    )))
    pubsub = SimpleNamespace(listen=AsyncMock(return_value=listener()))
    monitor = RiskDataMonitor(RiskServiceSettings(), service, pubsub, store)

    async def evaluate(price):
        evaluated.append(price.latest_price)

    monitor._evaluate_price = evaluate
    consumer = asyncio.create_task(monitor._consume_prices("synthetic.prices"))
    try:
        queue.put_nowait({"symbol": "QQQ", "price": 655.45})
        await asyncio.wait_for(publishing.wait(), 1)
        # A short-lived TP crossing followed by a rebound must still be seen.
        prices = [650.75, 654.0, *range(100, 150)]
        for price in prices:
            queue.put_nowait({"symbol": "QQQ", "price": price})
        for _ in range(20):
            await asyncio.sleep(0)
        assert evaluated == [655.45, *prices]
        assert published == [{"evaluate_positions": False}]
        release.set()
        for _ in range(20):
            await asyncio.sleep(0)
        assert published == [{"evaluate_positions": False}] * 2
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await monitor.stop()
        assert closed == [True]
        assert monitor._summary_task is None
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await monitor.stop()


@pytest.mark.asyncio
async def test_projection_publish_does_not_reevaluate_or_dispatch_exits():
    publisher = SimpleNamespace(publish=AsyncMock())
    service = RiskService(publisher=publisher)
    service._evaluate_cached_positions_for_exit_summary = AsyncMock()
    service.exit_engine_summary = AsyncMock(return_value={"items": [], "timestamp": "retained"})
    await service.publish_exit_summary_snapshot(force=True, evaluate_positions=False)
    service._evaluate_cached_positions_for_exit_summary.assert_not_awaited()
    publisher.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_broker_stop_status_invalidates_only_affected_symbol_and_pushes_without_a_quote():
    queue = asyncio.Queue()
    published = asyncio.Queue()

    async def listener():
        while True:
            yield await queue.get()

    async def publish(**kwargs):
        await published.put(kwargs)

    service = SimpleNamespace(publish_exit_summary_snapshot=publish)
    pubsub = SimpleNamespace(listen=AsyncMock(return_value=listener()))
    monitor = RiskDataMonitor(RiskServiceSettings(), service, pubsub, None)
    consumer = asyncio.create_task(monitor._consume_stop_changes("orders.status", orders_only=True))
    try:
        # First subscription also covers a Redis reconnect that missed a status.
        assert await asyncio.wait_for(published.get(), 1) == {"evaluate_positions": False, "force": True}
        service._native_position_cache = {("MNQ",): "old working", ("QQQ",): "unrelated"}
        await queue.put({"symbol": "MNQ", "order_type": "STP", "rule_id": "spec-ee:manual:broker-stop",
                         "status": "Cancelled"})
        assert await asyncio.wait_for(published.get(), 1) == {"evaluate_positions": False, "force": True}
        assert service._native_position_cache == {("QQQ",): "unrelated"}
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await monitor.stop()


@pytest.mark.asyncio
async def test_monitor_shutdown_cancels_a_blocked_summary_without_leaking_a_task():
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def publish(**kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    service = SimpleNamespace(publish_exit_summary_snapshot=publish)
    monitor = RiskDataMonitor(RiskServiceSettings(), service, None, None)
    monitor._request_summary_publish()
    await asyncio.wait_for(entered.wait(), 1)
    await monitor.stop()
    assert cancelled.is_set()
    assert monitor._summary_task is None
    monitor._request_summary_publish()
    assert monitor._summary_task is None


@pytest.mark.asyncio
async def test_blocked_evaluation_drains_subscription_and_preserves_a_fresh_crossing():
    queue = asyncio.Queue()
    evaluating, release, other_symbol, drained = (asyncio.Event() for _ in range(4))
    evaluated = []
    now = datetime.now(timezone.utc)

    async def listener():
        while True:
            yield await queue.get()

    async def update(payload):
        price = payload["quote"]
        if price.latest_price == 27794.5:
            drained.set()
        return price

    monitor = RiskDataMonitor(
        RiskServiceSettings(), SimpleNamespace(publish_exit_summary_snapshot=AsyncMock()),
        SimpleNamespace(listen=AsyncMock(return_value=listener())), SimpleNamespace(update_price=update),
    )

    async def evaluate(price):
        if price.symbol == "QQQ":
            other_symbol.set()
            return
        evaluated.append(price.latest_price)
        if len(evaluated) == 1:
            evaluating.set()
            await release.wait()

    monitor._evaluate_price = evaluate
    consumer = asyncio.create_task(monitor._consume_prices("market.price.latest-*"))
    try:
        queue.put_nowait({"quote": PriceState(symbol="MNQ", latest_price=27794, timestamp=now)})
        await asyncio.wait_for(evaluating.wait(), 1)
        queue.put_nowait({"quote": PriceState(symbol="MNQ", latest_price=27793, timestamp=now - timedelta(seconds=60))})
        queue.put_nowait({"quote": PriceState(symbol="MNQ", latest_price=27795.5, timestamp=now)})
        queue.put_nowait({"quote": PriceState(symbol="MNQ", latest_price=27794.5, timestamp=now)})
        queue.put_nowait({"quote": PriceState(symbol="QQQ", latest_price=655, timestamp=now)})
        await asyncio.wait_for(drained.wait(), 1)
        await asyncio.wait_for(other_symbol.wait(), 1)
        assert evaluated == [27794]
        release.set()
        await asyncio.wait_for(monitor._price_workers["MNQ"], 1)
        assert evaluated == [27794, 27795.5, 27794.5]
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await monitor.stop()


@pytest.mark.asyncio
async def test_position_reconfirmation_starts_before_expiry_and_does_not_block_prices():
    started, release = asyncio.Event(), asyncio.Event()

    async def refresh(**kwargs):
        started.set()
        await release.wait()

    service = SimpleNamespace(refresh_positions_from_account=AsyncMock(side_effect=refresh))
    monitor = RiskDataMonitor(RiskServiceSettings(), service, None, None)
    now = datetime.now(timezone.utc)
    try:
        monitor._request_position_reconfirmation(PositionState("MNQ", -1, 27784, updated_at=now))
        service.refresh_positions_from_account.assert_not_awaited()
        aging = PositionState("MNQ", -1, 27784, updated_at=now - timedelta(seconds=95))
        monitor._request_position_reconfirmation(aging)
        await asyncio.wait_for(started.wait(), 1)
        monitor._request_position_reconfirmation(aging)
        service.refresh_positions_from_account.assert_awaited_once()
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_fresh_tick_can_trigger_while_a_previous_quote_is_being_recovered():
    recovery_started, release = asyncio.Event(), asyncio.Event()
    now = datetime.now(timezone.utc)
    position = PositionState("MNQ", -1, 27784, updated_at=now)

    async def recover(*args, **kwargs):
        recovery_started.set()
        await release.wait()

    service = SimpleNamespace(is_symbol_disabled=lambda _: False, recover_missing_live_market_price=AsyncMock(side_effect=recover))
    store = SimpleNamespace(get_position=AsyncMock(return_value=position))
    monitor = RiskDataMonitor(RiskServiceSettings(), service, None, store)
    monitor._market_open_for_position = lambda _: (True, None)
    monitor._evaluate_position = AsyncMock()
    try:
        stale = PriceState(symbol="MNQ", latest_price=27794, timestamp=now - timedelta(seconds=60))
        await monitor._evaluate_price(stale)
        await asyncio.wait_for(recovery_started.wait(), 1)
        fresh = PriceState(symbol="MNQ", latest_price=27795.5, timestamp=now)
        await monitor._evaluate_price(fresh)
        monitor._evaluate_position.assert_awaited_once_with(position, fresh)
    finally:
        release.set()
        await monitor.stop()
