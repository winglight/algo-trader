import asyncio
from datetime import datetime, timedelta, timezone

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.playback import StrategyPlaybackEngine
from src.strategy.registry import StrategyConfigModel, StrategyRegistry
from src.strategy.resources import StrategyServiceResources
from src.strategy.metrics import (
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)
from src.strategy.performance_repository import StrategyPerformanceRepository

from tests.strategy.test_metrics import _insert_order  # reuse helper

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
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async def setup_database():
        async with engine.begin() as session:
            await session.execute(
                """
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    action TEXT,
                    side TEXT,
                    quantity REAL,
                    status TEXT NOT NULL,
                    created_at TEXT,
                    updated_at TEXT,
                    executed_at TEXT,
                    fill_price REAL,
                    filled_quantity REAL,
                    remaining_quantity REAL,
                    order_source TEXT,
                    strategy TEXT,
                    strategy_name TEXT,
                    commission REAL,
                    pnl REAL,
                    realized_pnl REAL,
                    unrealized_pnl REAL,
                    is_deleted INTEGER DEFAULT 0
                )
                """
            )

    asyncio.run(setup_database())

    repository = StrategyPerformanceRepository(session_factory)
    store = InMemoryMetricsStore()
    performance_service = StrategyPerformanceService(store, repository)
    scheduler = StrategyMetricsScheduler(performance_service, interval_seconds=0.05)

    resources = StrategyServiceResources(
        performance_service=performance_service,
        metrics_scheduler=scheduler,
        performance_repository=repository,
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

    async def persist_orders(orders):
        now = datetime.now(timezone.utc)
        for index, order in enumerate(orders):
            quantity = float(order.get("filled_quantity") or order.get("quantity") or 0.0)
            if quantity == 0:
                continue
            side = str(order.get("side") or ("BUY" if quantity > 0 else "SELL")).upper()
            signed_quantity = quantity if side == "BUY" else -abs(quantity)
            price = float(order.get("fill_price") or order.get("price") or 0.0)
            pnl = float(order.get("pnl") or order.get("realized_pnl") or 0.0)
            timestamp = order.get("timestamp")
            executed_at = now + timedelta(seconds=index)
            if isinstance(timestamp, str) and timestamp:
                try:
                    executed_at = datetime.fromisoformat(
                        timestamp.replace("Z", "+00:00")
                    )
                except ValueError:
                    executed_at = executed_at
            await _insert_order(
                session_factory,
                executed_at=executed_at,
                quantity=signed_quantity,
                price=price,
                pnl=pnl,
                strategy_id=strategy_pk,
                strategy_name=strategy.name,
            )

    async def scenario():
        await scheduler.start_realtime_metrics(strategy_pk)
        report = await playback.run(runtime_name, events)
        await persist_orders(report.orders)
        await performance.refresh_from_database(strategy_pk, periods=["all"])
        summary = await performance.summarize(strategy_pk, "all")
        await asyncio.sleep(0.2)
        realtime = await performance.get_realtime_metrics(strategy_pk)
        await runner.shutdown()
        await scheduler.shutdown()
        return report, summary, realtime

    try:
        report, summary, realtime = asyncio.run(scenario())

        assert report.processed_events == len(events)
        assert len(report.orders) >= 2
        assert summary["trade_count"] >= 1
        assert realtime is not None
        assert realtime["trade_count"] >= 1
    finally:
        asyncio.run(engine.dispose())
