"""Slow UI projections must not delay source prices or erase a TP crossing."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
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
    store = SimpleNamespace(update_price=AsyncMock(side_effect=lambda payload: payload))
    pubsub = SimpleNamespace(listen=AsyncMock(return_value=listener()))
    monitor = RiskDataMonitor(RiskServiceSettings(), service, pubsub, store)

    async def evaluate(price):
        evaluated.append(price["price"])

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
