from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.backtest_service.metrics import BacktestPerformanceRepository, MetricsEngine
from src.backtest_service.persistence import PersistenceManager
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.strategy.metrics import InMemoryMetricsStore, StrategyPerformanceService


@pytest.fixture
async def metrics_resources(tmp_path):
    database_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(database_settings)
    session_factory = engine.session_factory()

    async with session_factory() as session:
        await session.execute(
            """
            CREATE TABLE fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                price REAL NOT NULL,
                fee REAL NOT NULL,
                slippage REAL NOT NULL,
                timestamp TEXT NOT NULL
            )
            """
        )

    repository = BacktestPerformanceRepository(
        session_factory, retry_policy=database_settings.retry_policy
    )
    store = InMemoryMetricsStore()
    timestamps = iter(
        [
            datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 0, 5, 0, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 0, 10, 0, tzinfo=timezone.utc),
        ]
    )

    def clock() -> datetime:
        try:
            return next(timestamps)
        except StopIteration:
            return datetime.now(timezone.utc)

    service = StrategyPerformanceService(store, repository, clock=clock)
    engine_wrapper = MetricsEngine(service)

    yield {
        "engine": engine_wrapper,
        "service": service,
        "repository": repository,
        "session_factory": session_factory,
        "tmp_path": tmp_path,
        "engine_instance": engine,
    }

    await engine.dispose()


async def _insert_fills(session_factory, run_id: str) -> None:
    async with session_factory() as session:
        await session.execute(
            """
            INSERT INTO fills (
                run_id, order_id, symbol, side, quantity, price, fee, slippage, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                "order-buy",
                "AAPL",
                "BUY",
                10,
                100.0,
                1.0,
                0.0,
                datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc).isoformat(),
            ),
        )
        await session.execute(
            """
            INSERT INTO fills (
                run_id, order_id, symbol, side, quantity, price, fee, slippage, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                "order-sell",
                "AAPL",
                "SELL",
                10,
                110.0,
                1.0,
                0.0,
                datetime(2024, 1, 1, 0, 5, 0, tzinfo=timezone.utc).isoformat(),
            ),
        )


@pytest.mark.anyio
async def test_metrics_engine_compute_and_stream(metrics_resources) -> None:
    engine_wrapper: MetricsEngine = metrics_resources["engine"]
    service: StrategyPerformanceService = metrics_resources["service"]
    session_factory = metrics_resources["session_factory"]
    run_id = "run-metrics"

    await _insert_fills(session_factory, run_id)

    result = await engine_wrapper.compute_periodic(run_id)
    summary = result["all"]
    assert summary["trade_count"] == 2
    assert pytest.approx(summary["total_pnl"], abs=1e-6) == 98.0
    assert summary["win_trades"] == 1

    snapshot = await engine_wrapper.get_snapshot(run_id)
    assert snapshot["type"] == "snapshot"
    metrics = snapshot["data"].get("metrics", {})
    assert pytest.approx(metrics.get("total_pnl", 0.0), abs=1e-6) == 98.0

    stream = engine_wrapper.stream_updates(run_id)
    initial = await anext(stream)
    assert initial["type"] == "snapshot"

    waiter = asyncio.create_task(anext(stream))
    await engine_wrapper.compute_periodic(run_id)
    periodic = await waiter
    assert periodic["type"] == "periodic"

    runtime_waiter = asyncio.create_task(anext(stream))
    await service.publish_runtime_snapshot(run_id, {"equity": 100_500.0})
    runtime_event = await runtime_waiter
    assert runtime_event["type"] == "runtime"
    assert runtime_event["snapshot"]["equity"] == 100_500.0

    await stream.aclose()


@pytest.mark.anyio
async def test_persistence_manager_roundtrip(metrics_resources) -> None:
    tmp_path: Path = metrics_resources["tmp_path"]
    manager = PersistenceManager(tmp_path / "artefacts")
    run_id = "run-storage"

    await manager.create_run_directory(run_id, {"strategy": "mean-reversion"})

    fills = [
        {
            "order_id": "order-buy",
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 10,
            "price": 100.0,
            "fee": 1.0,
            "slippage": 0.0,
            "timestamp": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
            "pnl": -1.0,
        },
        {
            "order_id": "order-sell",
            "symbol": "AAPL",
            "side": "SELL",
            "quantity": 10,
            "price": 110.0,
            "fee": 1.0,
            "slippage": 0.0,
            "timestamp": datetime(2024, 1, 1, 0, 5, tzinfo=timezone.utc).isoformat(),
            "pnl": 99.0,
        },
    ]
    await manager.write_orders_csv(run_id, fills)
    await manager.write_account_curve(
        run_id,
        [
            {
                "timestamp": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
                "equity": 100_000.0,
                "cash": 100_000.0,
                "market_value": 0.0,
                "realized_pnl": 0.0,
                "unrealized_pnl": 0.0,
                "total_pnl": 0.0,
                "fees_paid": 0.0,
            },
            {
                "timestamp": datetime(2024, 1, 1, 0, 5, tzinfo=timezone.utc).isoformat(),
                "equity": 100_098.0,
                "cash": 100_098.0,
                "market_value": 0.0,
                "realized_pnl": 98.0,
                "unrealized_pnl": 0.0,
                "total_pnl": 98.0,
                "fees_paid": 2.0,
            },
        ],
    )
    await manager.write_metrics_json(
        run_id,
        {
            "summary": {"total_pnl": 98.0, "trade_count": 2},
            "generated_at": datetime(2024, 1, 1, 0, 10, tzinfo=timezone.utc).isoformat(),
        },
    )

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "backtest.log"
    log_file.write_text("simulation complete\n", encoding="utf-8")
    await manager.archive_logs(run_id, [log_file])

    class RecordingStorage:
        def __init__(self) -> None:
            self.uploads: dict[str, Path] = {}

        async def upload_file(self, local_path: Path, remote_path: str) -> str:
            self.uploads[remote_path] = local_path
            return f"s3://bucket/{remote_path}"

    storage = RecordingStorage()
    manager_with_storage = PersistenceManager(tmp_path / "artefacts-remote", storage_client=storage)
    await manager_with_storage.create_run_directory(run_id, {"strategy": "mean-reversion"})
    await manager_with_storage.write_orders_csv(run_id, fills)
    await manager_with_storage.write_metrics_json(run_id, {"summary": {"total_pnl": 98.0}})
    await manager_with_storage.sync_to_object_storage(run_id)

    manifest = manager.list_artifacts(run_id)
    paths = {item["path"] for item in manifest}
    assert "config.json" in paths
    assert "orders.csv" in paths
    assert "account_curve.csv" in paths
    assert "metrics.json" in paths
    assert "logs.tar.gz" in paths

    orders_path = manager.run_directory(run_id) / "orders.csv"
    lines = orders_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    header = lines[0].split(",")
    assert header[0] == "run_id"
    assert header[-1] == "pnl"

    remote_manifest = manager_with_storage.list_artifacts(run_id)
    assert any(item.get("download_url") for item in remote_manifest)
