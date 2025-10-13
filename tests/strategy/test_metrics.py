import asyncio
from datetime import datetime, timedelta

import asyncio
from datetime import datetime, timedelta

from src.strategy.metrics import (
    FillEvent,
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)


def test_performance_service_summary_and_listing():
    store = InMemoryMetricsStore()
    base_time = datetime(2024, 5, 1, 10, 0, 0)

    def clock():
        return base_time

    service = StrategyPerformanceService(store, clock=clock)

    async def scenario():
        await service.update_on_fill(
            "strat",
            FillEvent(
                strategy_id="strat",
                timestamp=base_time - timedelta(minutes=10),
                quantity=1,
                price=100,
                side="BUY",
                pnl=25.0,
                order_id="1",
            ),
        )
        await service.update_on_fill(
            "strat",
            FillEvent(
                strategy_id="strat",
                timestamp=base_time - timedelta(minutes=5),
                quantity=1,
                price=95,
                side="SELL",
                pnl=-10.0,
                order_id="2",
            ),
        )
        summary = await service.summarize("strat", "day")
        snapshot = await service.refresh_runtime_snapshot("strat")
        orders = await service.list_orders("strat", "day", page=1, page_size=10)
        charts = await service.get_visual_metrics("strat", "day")
        calendar = await service.get_pnl_calendar("strat", "day")
        candles = await service.get_candles("strat", interval="5m")
        return summary, snapshot, orders, charts, calendar, candles

    summary, snapshot, orders, charts, calendar, candles = asyncio.run(scenario())
    assert summary["trade_count"] == 2
    assert summary["win_trades"] == 1
    assert summary["loss_trades"] == 1
    assert abs(summary["total_pnl"] - 15.0) < 1e-6
    assert "max_drawdown" in summary
    assert "sharpe_ratio" in summary
    assert "avg_trade_duration_seconds" in summary
    assert snapshot["summary"]["trade_count"] == 2
    assert orders["total"] == 2
    assert len(orders["items"]) == 2
    assert charts["cumulative_pnl"], "cumulative pnl series should populate"
    assert charts["drawdown"], "drawdown series should populate"
    assert len(calendar["months"]) >= 1
    assert candles["candles"], "candles should be generated from fills"


def test_metrics_scheduler_refreshes_realtime_metrics():
    store = InMemoryMetricsStore()
    base_time = datetime(2024, 5, 1, 9, 0, 0)

    current_time = {"value": base_time}

    def clock():
        return current_time["value"]

    service = StrategyPerformanceService(store, clock=clock)
    scheduler = StrategyMetricsScheduler(service, interval_seconds=0.05)

    async def scenario():
        await service.update_on_fill(
            "strat",
            FillEvent(
                strategy_id="strat",
                timestamp=base_time,
                quantity=1,
                price=101,
                side="BUY",
                pnl=5.0,
            ),
        )
        await scheduler.start_realtime_metrics("strat")
        await asyncio.sleep(0.2)
        await scheduler.shutdown()
        return (
            await service.get_realtime_metrics("strat"),
            await service.get_runtime_snapshot("strat"),
        )

    metrics, runtime = asyncio.run(scenario())
    assert metrics is not None
    assert metrics["trade_count"] == 1
    assert abs(metrics["total_pnl"] - 5.0) < 1e-6
    assert runtime is not None
    assert runtime["summary"]["trade_count"] == 1
    assert "refreshed_at" in runtime


def test_refresh_runtime_snapshot_without_trades():
    store = InMemoryMetricsStore()
    service = StrategyPerformanceService(store)

    async def scenario():
        snapshot = await service.refresh_runtime_snapshot("empty")
        stored = await service.get_runtime_snapshot("empty")
        return snapshot, stored

    snapshot, stored = asyncio.run(scenario())
    assert snapshot["summary"]["trade_count"] == 0
    assert stored is not None
    assert stored["refreshed_at"] == snapshot["refreshed_at"]
