import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.metrics import (
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)
from src.strategy.metrics_store.redis import RedisMetricsStore
from src.strategy.performance_repository import StrategyPerformanceRepository
from src.strategy.scanner.models import ScannerSelection, ScannerSubscriptionSpec
from src.strategy.scanner.strategy import ScannerStrategy

from tests.orders.schema import orders_schema_sql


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
        await session.execute(orders_schema_sql())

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
    metrics_owner_id: str | None = None,
) -> None:
    created_at = executed_at - timedelta(minutes=1)
    order_timestamp = created_at - timedelta(seconds=30)
    command_id = f"cmd-{strategy_id}-{int(executed_at.timestamp())}"
    values = {
        "command_id": command_id,
        "symbol": "ESM4",
        "action": "BUY" if quantity > 0 else "SELL",
        "side": "BUY" if quantity > 0 else "SELL",
        "quantity": abs(quantity),
        "status": "Filled",
        "created_at": created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "order_timestamp": order_timestamp.strftime("%Y-%m-%d %H:%M:%S"),
        "executed_at": executed_at.strftime("%Y-%m-%d %H:%M:%S"),
        "fill_price": price,
        "filled_quantity": abs(quantity),
        "remaining_quantity": 0.0,
        "order_source": order_source,
        "strategy": str(strategy_id),
        "strategy_name": strategy_name,
        "metrics_owner_id": metrics_owner_id,
        "commission": commission,
        "pnl": pnl,
        "realized_pnl": pnl,
        "unrealized_pnl": 0.0,
        "raw_payload": json.dumps(
            {
                "command_id": command_id,
                "strategy": strategy_name,
                "invoker": "strategy_engine",
            }
        ),
        "invoker": "strategy_engine",
        "invoker_type": "strategy",
        "invoker_status": "filled",
        "invoker_price": price,
        "source": "strategy_service",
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


def test_parent_and_child_metrics_use_metrics_owner_identifier():
    base_time = datetime(2024, 5, 3, 9, 0, 0, tzinfo=timezone.utc)

    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=15),
                quantity=1,
                price=100.0,
                pnl=5.0,
                strategy_id=200,
                strategy_name="parent",
                metrics_owner_id="200",
            )
            await _insert_order(
                session_factory,
                executed_at=base_time - timedelta(minutes=5),
                quantity=1,
                price=101.0,
                pnl=2.0,
                strategy_id=201,
                strategy_name="child",
                metrics_owner_id="200",
            )
            store = InMemoryMetricsStore()
            service = StrategyPerformanceService(store, repository, clock=lambda: base_time)
            parent_summary = await service.summarize(200, "day")
            child_summary = await service.summarize(201, "day")
            return parent_summary, child_summary
        finally:
            await engine.dispose()

    parent_summary, child_summary = asyncio.run(scenario())

    assert parent_summary["trade_count"] == 2
    assert child_summary["trade_count"] == 1


def test_market_timezone_boundaries_filter_fills():
    market_tz = ZoneInfo("America/New_York")
    base_time = datetime(2024, 5, 6, 20, 0, 0, tzinfo=timezone.utc)

    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            strategy_id = 505
            market_now = base_time.astimezone(market_tz)
            day_start_market = market_now.replace(hour=0, minute=0, second=0, microsecond=0)
            within_day_market = market_now - timedelta(hours=2)
            previous_day_market = day_start_market - timedelta(minutes=30)
            older_market = day_start_market - timedelta(days=8) + timedelta(hours=12)

            await _insert_order(
                session_factory,
                executed_at=within_day_market.astimezone(timezone.utc),
                quantity=1,
                price=101.0,
                pnl=5.0,
                strategy_id=strategy_id,
                strategy_name="theta",
            )
            await _insert_order(
                session_factory,
                executed_at=previous_day_market.astimezone(timezone.utc),
                quantity=1,
                price=102.0,
                pnl=7.0,
                strategy_id=strategy_id,
                strategy_name="theta",
            )
            await _insert_order(
                session_factory,
                executed_at=older_market.astimezone(timezone.utc),
                quantity=1,
                price=99.0,
                pnl=9.0,
                strategy_id=strategy_id,
                strategy_name="theta",
            )

            store = InMemoryMetricsStore()
            service = StrategyPerformanceService(
                store,
                repository,
                clock=lambda: base_time,
                market_timezone=market_tz,
            )
            start_day = service._period_start("day")
            start_seven = service._period_start("7d")
            day_fills = await repository.fetch_fills(strategy_id, start=start_day)
            seven_fills = await repository.fetch_fills(strategy_id, start=start_seven)
            day_summary = await service.summarize(strategy_id, "day")
            seven_summary = await service.summarize(strategy_id, "7d")
            day_orders = await service.list_orders(strategy_id, "day", page=1, page_size=10)
            return (
                day_summary,
                seven_summary,
                day_fills,
                seven_fills,
                day_orders,
                start_day,
                start_seven,
            )
        finally:
            await engine.dispose()

    (
        day_summary,
        seven_summary,
        day_fills,
        seven_fills,
        day_orders,
        start_day,
        start_seven,
    ) = asyncio.run(scenario())

    assert start_day.tzinfo is not None
    assert start_seven.tzinfo is not None
    assert day_summary["trade_count"] == 1
    assert day_summary["total_pnl"] == 5.0
    assert len(day_fills.fills) == 1
    assert day_orders["total"] == 1
    assert len(day_orders["items"]) == 1
    assert seven_summary["trade_count"] == 2
    assert seven_summary["total_pnl"] == 12.0
    assert len(seven_fills.fills) == 2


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


def test_scanner_snapshot_survives_runtime_refresh():
    class _ScannerClient:
        def __init__(self) -> None:
            self._payload = [
                ScannerSelection(symbol="AAPL", rank=1, score=1.0),
                ScannerSelection(symbol="MSFT", rank=2, score=0.9),
            ]

        async def fetch_once(self, spec: ScannerSubscriptionSpec) -> list[ScannerSelection]:
            return list(self._payload)

    class _ChildController:
        async def sync_children(
            self,
            parent: ScannerStrategy,
            selections: list[ScannerSelection],
            *,
            metadata: dict[str, Any] | None = None,
        ) -> None:
            return None

    async def scenario():
        engine, session_factory, repository = await _create_repository()
        try:
            store = InMemoryMetricsStore()
            service = StrategyPerformanceService(store, repository)
            strategy = ScannerStrategy(name="scanner-parent")
            strategy.identifier = "scanner-parent"
            strategy.active = True
            strategy.selection_limit = 2
            strategy.max_children = 5
            strategy.child_strategy_type = "scanner-child"
            strategy.scanner_spec = ScannerSubscriptionSpec(
                instrument="STK",
                location_code="STK.US.MAJOR",
                scan_code="TOP_PERC_GAIN",
                number_of_rows=5,
            )
            strategy.ib_scanner_client = _ScannerClient()
            strategy.child_controller = _ChildController()
            strategy.performance_service = service

            await strategy.run_scan(reason="unit-test", metadata={"source": "test"})
            initial_snapshot = await service.get_runtime_snapshot("scanner-parent")
            refreshed_snapshot = await service.refresh_runtime_snapshot("scanner-parent")
            stored_snapshot = await service.get_runtime_snapshot("scanner-parent")
            return initial_snapshot, refreshed_snapshot, stored_snapshot
        finally:
            await engine.dispose()

    initial, refreshed, stored = asyncio.run(scenario())
    assert initial is not None
    assert refreshed is not None and "scanner" in refreshed
    assert stored is not None and "scanner" in stored
    assert stored["scanner"] == initial["scanner"]
