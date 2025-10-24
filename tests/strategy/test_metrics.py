import asyncio
import json
from datetime import datetime, timedelta, timezone

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.metrics import (
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)
from src.strategy.metrics_store.redis import RedisMetricsStore
from src.strategy.performance_repository import StrategyPerformanceRepository


class _StubRedisClient:
    def __init__(self) -> None:
        self.storage: dict[str, dict[str, str]] = {}
        self.hset_calls: list[tuple[str, dict[str, str]]] = []

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        bucket = self.storage.setdefault(key, {})
        bucket.update(mapping)
        self.hset_calls.append((key, dict(mapping)))
        return len(mapping)

    async def hget(self, key: str, field: str) -> str | None:
        bucket = self.storage.get(key)
        if bucket is None:
            return None
        return bucket.get(field)

    async def hdel(self, key: str, field: str) -> int:
        bucket = self.storage.get(key)
        if not bucket or field not in bucket:
            return 0
        bucket.pop(field, None)
        return 1


class _StubRedisManager:
    def __init__(self) -> None:
        self.client = _StubRedisClient()

    async def get_client(self) -> _StubRedisClient:
        return self.client


async def _create_repository():
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with engine.begin() as session:
        await session.execute(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ib_order_id TEXT,
                client_order_id TEXT,
                symbol TEXT NOT NULL,
                action TEXT,
                side TEXT,
                quantity REAL,
                order_type TEXT,
                price REAL,
                limit_price REAL,
                stop_price REAL,
                status TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                executed_at TEXT,
                fill_price REAL,
                filled_quantity REAL,
                remaining_quantity REAL,
                order_source TEXT,
                strategy TEXT,
                strategy_name TEXT,
                rule_id TEXT,
                parent_order_id TEXT,
                exchange TEXT,
                sec_type TEXT,
                notes TEXT,
                commission REAL,
                pnl REAL,
                realized_pnl REAL,
                unrealized_pnl REAL,
                rejection_reason TEXT,
                is_deleted INTEGER DEFAULT 0
            )
            """
        )

    repository = StrategyPerformanceRepository(session_factory)
    return engine, session_factory, repository


async def _insert_order(
    session_factory,
    *,
    executed_at: datetime,
    quantity: float,
    price: float,
    pnl: float,
    strategy_id: int,
    strategy_name: str,
    commission: float = 0.0,
    order_source: str = "strategy",
) -> None:
    created_at = executed_at - timedelta(minutes=1)
    values = {
        "symbol": "ESM4",
        "action": "BUY" if quantity > 0 else "SELL",
        "side": "BUY" if quantity > 0 else "SELL",
        "quantity": abs(quantity),
        "status": "Filled",
        "created_at": created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "executed_at": executed_at.strftime("%Y-%m-%d %H:%M:%S"),
        "fill_price": price,
        "filled_quantity": abs(quantity),
        "remaining_quantity": 0.0,
        "order_source": order_source,
        "strategy": str(strategy_id),
        "strategy_name": strategy_name,
        "commission": commission,
        "pnl": pnl,
        "realized_pnl": pnl,
        "unrealized_pnl": 0.0,
    }
    columns = ", ".join(values.keys())
    placeholders = ", ".join([f":{key}" for key in values])
    async with session_factory() as session:
        await session.execute(
            f"INSERT INTO orders ({columns}) VALUES ({placeholders})",
            values,
        )
        await session.commit()


def test_performance_service_cold_cache_recomputes_and_caches():
    base_time = datetime(2024, 5, 1, 12, 0, 0, tzinfo=timezone.utc)

    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=10),
                quantity=1,
                price=100.0,
                pnl=25.0,
                strategy_id=101,
                strategy_name="alpha",
                commission=1.25,
            )
            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=5),
                quantity=-1,
                price=95.0,
                pnl=-10.0,
                strategy_id=101,
                strategy_name="alpha",
                commission=0.75,
            )

            redis_manager = _StubRedisManager()
            store = RedisMetricsStore(redis_manager)

            def clock():
                return base_time

            service = StrategyPerformanceService(store, repository, clock=clock)
            strategy_id = 101

            summary = await service.summarize(strategy_id, "day")
            charts = await service.get_visual_metrics(strategy_id, "day")
            calendar = await service.get_pnl_calendar(strategy_id, "day")
            orders = await service.list_orders(strategy_id, "day", page=1, page_size=10)

            redis_key = "strategy:performance:id:101"
            stored_snapshot_raw = redis_manager.client.storage[redis_key]["period::day"]
            stored_snapshot = json.loads(stored_snapshot_raw)
            return summary, charts, calendar, orders, stored_snapshot, redis_manager.client.hset_calls
        finally:
            await engine.dispose()

    summary, charts, calendar, orders, snapshot, hset_calls = asyncio.run(scenario())

    assert summary["trade_count"] == 2
    assert summary["total_pnl"] == 15.0
    assert summary["commission_total"] == 2.0
    assert summary["total_commission"] == 2.0
    assert "cumulative_pnl" in charts and charts["cumulative_pnl"]
    assert calendar["months"], "calendar should contain entries"
    assert orders["total"] == 2
    assert len(orders["items"]) == 2
    assert snapshot["summary"]["trade_count"] == 2
    assert snapshot["summary"]["commission_total"] == 2.0
    assert snapshot["summary"]["total_commission"] == 2.0
    assert snapshot["order_pages"], "order pages should be cached"
    assert hset_calls, "redis cache should be updated at least once"


def test_refresh_from_database_updates_cached_summary():
    base_time = datetime(2024, 5, 2, 15, 0, 0, tzinfo=timezone.utc)

    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=30),
                quantity=1,
                price=120.0,
                pnl=12.5,
                strategy_id=202,
                strategy_name="beta",
            )

            redis_manager = _StubRedisManager()
            store = RedisMetricsStore(redis_manager)

            def clock():
                return base_time

            service = StrategyPerformanceService(store, repository, clock=clock)
            strategy_id = 202

            await service.summarize(strategy_id, "day")

            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=5),
                quantity=-1,
                price=118.0,
                pnl=-5.0,
                strategy_id=strategy_id,
                strategy_name="beta",
            )

            await service.refresh_from_database(strategy_id, periods=["day"])
            summary = await service.summarize(strategy_id, "day")
            orders = await service.list_orders(strategy_id, "day", page=1, page_size=10)
            redis_key = "strategy:performance:id:202"
            stored_snapshot = json.loads(
                redis_manager.client.storage[redis_key]["period::day"]
            )
            return summary, orders, stored_snapshot
        finally:
            await engine.dispose()

    summary, orders, snapshot = asyncio.run(scenario())
    assert summary["trade_count"] == 2
    assert abs(summary["total_pnl"] - 7.5) < 1e-9
    assert orders["total"] == 2
    assert snapshot["summary"]["trade_count"] == 2


def test_metrics_snapshot_returns_summary_and_metadata():
    base_time = datetime(2024, 5, 2, 18, 0, 0, tzinfo=timezone.utc)

    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=15),
                quantity=2,
                price=112.5,
                pnl=18.0,
                strategy_id=204,
                strategy_name="delta",
            )

            redis_manager = _StubRedisManager()
            store = RedisMetricsStore(redis_manager)

            def clock():
                return base_time

            service = StrategyPerformanceService(store, repository, clock=clock)
            snapshot = await service.metrics_snapshot(204, "day")
            return snapshot
        finally:
            await engine.dispose()

    snapshot = asyncio.run(scenario())
    assert snapshot["metrics"]["trade_count"] == 1
    assert snapshot["metrics"]["total_pnl"] == 18.0
    assert snapshot["generated_at"] == "2024-05-02T18:00:00+00:00"
    assert snapshot["last_updated_at"] is not None


def test_metrics_scheduler_refreshes_realtime_metrics():
    base_time = datetime(2024, 6, 1, 9, 0, 0, tzinfo=timezone.utc)

    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=1),
                quantity=1,
                price=210.0,
                pnl=3.0,
                strategy_id=303,
                strategy_name="gamma",
            )

            store = InMemoryMetricsStore()

            def clock():
                return base_time

            service = StrategyPerformanceService(store, repository, clock=clock)
            scheduler = StrategyMetricsScheduler(service, interval_seconds=0.05)
            strategy_id = 303
            await scheduler.start_realtime_metrics(strategy_id)
            await asyncio.sleep(0.2)
            await scheduler.shutdown()
            metrics = await service.get_realtime_metrics(strategy_id)
            runtime = await service.get_runtime_snapshot(strategy_id)
            return metrics, runtime
        finally:
            await engine.dispose()

    metrics, runtime = asyncio.run(scenario())
    assert metrics is not None
    assert metrics["trade_count"] == 1
    assert abs(metrics["total_pnl"] - 3.0) < 1e-9
    assert runtime is not None
    assert runtime["summary"]["trade_count"] == 1


def test_refresh_runtime_snapshot_without_trades():
    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            store = InMemoryMetricsStore()
            service = StrategyPerformanceService(store, repository)
            strategy_id = 404
            snapshot = await service.refresh_runtime_snapshot(strategy_id)
            stored = await service.get_runtime_snapshot(strategy_id)
            return snapshot, stored
        finally:
            await engine.dispose()

    snapshot, stored = asyncio.run(scenario())
    assert snapshot["summary"]["trade_count"] == 0
    assert stored is not None
    assert stored["refreshed_at"] == snapshot["refreshed_at"]
