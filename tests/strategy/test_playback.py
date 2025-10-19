import asyncio

from src.strategy.playback import StrategyPlaybackEngine
from src.strategy.registry import StrategyConfigModel, StrategyRegistry
from src.strategy.resources import StrategyServiceResources
from src.strategy.metrics import (
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)

class _StubPubSub:
    async def listen(self, channel: str):
        async def _generator():
            try:
                while True:
                    await asyncio.sleep(3600)
                    if False:  # pragma: no cover - generator placeholder
                        yield {}
            except asyncio.CancelledError:
                raise
        return _generator()


def test_strategy_playback_generates_orders_and_metrics():
    resources = StrategyServiceResources()
    resources.performance_service = StrategyPerformanceService(InMemoryMetricsStore())
    resources.metrics_scheduler = StrategyMetricsScheduler(
        resources.performance_service, interval_seconds=0.05
    )
    resources.initialise()
    resources.set_market_data_dependencies(pubsub=_StubPubSub())

    manager = resources.manager
    registry: StrategyRegistry = resources.registry
    runner = resources.create_runner()
    performance = resources.performance_service
    scheduler = resources.metrics_scheduler

    config = StrategyConfigModel(
        strategy_id="mean",
        strategy_type="mean_reversion",
        title="Mean Reversion",
        enabled=True,
        parameters={
            "lookback": 3,
            "entry_zscore": 1.0,
            "exit_zscore": 0.1,
            "order_quantity": 1.0,
        },
    )
    strategy_pk = 404
    strategy = registry.create_instance(config)
    strategy.identifier = strategy_pk
    manager.register(strategy)
    runtime_name = strategy.name
    runner.register_config(runtime_name, config.model_dump())

    playback = StrategyPlaybackEngine(
        manager,
        runner,
        performance_service=performance,
        dispatch_interval=0.01,
        drain_timeout=0.05,
    )

    events = [
        {"price": 100.0},
        {"price": 100.0},
        {"price": 100.0},
        {"price": 110.0},
        {"price": 100.0},
    ]

    async def scenario():
        await scheduler.start_realtime_metrics(strategy_pk)
        report = await playback.run(runtime_name, events)
        summary = await performance.summarize(strategy_pk, "all")
        await asyncio.sleep(0.2)
        realtime = await performance.get_realtime_metrics(strategy_pk)
        await runner.shutdown()
        await scheduler.shutdown()
        return report, summary, realtime

    report, summary, realtime = asyncio.run(scenario())

    assert report.processed_events == len(events)
    assert len(report.orders) >= 2
    assert summary["trade_count"] >= 2
    assert realtime is not None
    assert realtime["trade_count"] >= 2
