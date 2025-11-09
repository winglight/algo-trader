import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.backtest_service.integration import (
    OrdersClientResolver,
    StrategyControlClient,
    StrategyRunRepository,
    StrategySessionManager,
)
from src.backtest_service.models import BacktestCreateRequest
from src.backtest_service.repository import RunRepository
from src.backtest_service.service import BacktestService
from src.backtest_service.state import RunStateMachine, RunStatus
from src.backtest_service.tasks import BacktestTaskRegistry
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.strategy.base import BaseStrategy, StrategyManager


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def publish(self, run_id: str, payload: dict[str, object]) -> None:
        self.events.append((run_id, payload))


class DummyOrdersClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._base_url_resolver = None

    def set_base_url_resolver(self, resolver) -> None:  # pragma: no cover - trivial setter
        self._base_url_resolver = resolver


class ExampleStrategy(BaseStrategy):
    def __post_init__(self) -> None:  # pragma: no cover - simple initialiser
        super().__post_init__()
        self.cooldown_seconds = 5.0
        self.signal_frequency_seconds = 15.0
        self.set_parameter_definitions(
            {
                "cooldown_seconds": {"type": "float", "default": 5.0},
                "signal_frequency_seconds": {"type": "float", "default": 15.0},
            }
        )


@pytest.fixture
async def backtest_environment():
    database_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(database_settings)
    session_factory = engine.session_factory()

    async with session_factory() as session:
        await session.execute(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                strategy_version TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await session.execute(
            """
            CREATE TABLE run_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT UNIQUE NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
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
        await session.execute(
            """
            CREATE TABLE strategy_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT UNIQUE NOT NULL,
                strategy_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                parameters TEXT NOT NULL,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            )
            """
        )

    repository = RunRepository(
        session_factory, retry_policy=database_settings.retry_policy
    )
    strategy_run_repository = StrategyRunRepository(
        session_factory, retry_policy=database_settings.retry_policy
    )
    manager = StrategyManager()
    strategy = ExampleStrategy(name="demo")
    manager.register(strategy)
    orders_client = DummyOrdersClient("http://live/orders")
    resolver = OrdersClientResolver(orders_client, live_endpoint="http://live/orders")
    session_manager = StrategySessionManager(
        manager, strategy_run_repository, runner=None
    )
    strategy_control = StrategyControlClient(
        manager,
        session_manager,
        resolver,
        backtest_orders_url="http://backtest/orders/{run_id}",
    )
    publisher = RecordingPublisher()
    task_registry = BacktestTaskRegistry()
    service = BacktestService(
        repository,
        RunStateMachine(),
        task_registry,
        publisher,
        metrics_engine=None,
        persistence_manager=None,
        strategy_control=strategy_control,
    )

    environment = {
        "engine": engine,
        "service": service,
        "manager": manager,
        "strategy": strategy,
        "orders_client": orders_client,
        "session_factory": session_factory,
        "strategy_runs": strategy_run_repository,
        "task_registry": task_registry,
    }

    try:
        yield environment
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_start_run_switches_orders_and_restores(backtest_environment) -> None:
    env = backtest_environment
    service: BacktestService = env["service"]
    manager: StrategyManager = env["manager"]
    orders_client: DummyOrdersClient = env["orders_client"]
    session_factory = env["session_factory"]

    completion = asyncio.Event()

    async def run_executor(record):
        try:
            strategy = manager.get(record.strategy_id)
            assert strategy.cooldown_seconds == 1.0
            assert strategy.signal_frequency_seconds == 0.0
            assert orders_client.base_url.startswith("http://backtest/orders/")
            assert record.run_id in orders_client.base_url
        finally:
            completion.set()

    service._run_executor = run_executor  # type: ignore[attr-defined]

    now = datetime.now(timezone.utc)
    payload = BacktestCreateRequest(
        strategy_id="demo",
        strategy_version="1.0",
        symbols=["AAPL"],
        start_at=now - timedelta(days=2),
        end_at=now - timedelta(days=1),
        initial_cash=100000.0,
        data_mode="historical",
        parameters={"cooldown_seconds": 1.0},
    )
    run = await service.create_run(payload)
    started = await service.start_run(run.run_id)
    assert started.status is RunStatus.RUNNING

    await completion.wait()
    for _ in range(5):
        current = await service.get_run(run.run_id)
        if current.status is RunStatus.COMPLETED:
            break
        await asyncio.sleep(0)
    final = await service.get_run(run.run_id)
    assert final.status is RunStatus.COMPLETED

    assert orders_client.base_url == "http://live/orders"
    strategy = manager.get("demo")
    assert strategy.cooldown_seconds == 5.0
    assert strategy.signal_frequency_seconds == 15.0

    async with session_factory() as session:
        result = await session.execute(
            "SELECT status, parameters, error FROM strategy_runs WHERE run_id = ?",
            (run.run_id,),
        )
        row = result.fetchone()
    assert row is not None
    assert row["status"] == "completed"
    stored_parameters = json.loads(row["parameters"])
    assert stored_parameters["cooldown_seconds"] == 1.0
    assert row["error"] is None


@pytest.mark.anyio
async def test_start_run_failure_records_failure(backtest_environment) -> None:
    env = backtest_environment
    service: BacktestService = env["service"]
    manager: StrategyManager = env["manager"]
    orders_client: DummyOrdersClient = env["orders_client"]
    session_factory = env["session_factory"]

    completion = asyncio.Event()

    async def failing_executor(record):
        try:
            raise RuntimeError("boom")
        finally:
            completion.set()

    service._run_executor = failing_executor  # type: ignore[attr-defined]

    now = datetime.now(timezone.utc)
    payload = BacktestCreateRequest(
        strategy_id="demo",
        strategy_version="1.0",
        symbols=["AAPL"],
        start_at=now - timedelta(days=2),
        end_at=now - timedelta(days=1),
        initial_cash=100000.0,
        data_mode="historical",
        parameters={},
    )
    run = await service.create_run(payload)
    await service.start_run(run.run_id)

    await completion.wait()
    for _ in range(5):
        current = await service.get_run(run.run_id)
        if current.status is RunStatus.FAILED:
            break
        await asyncio.sleep(0)
    final = await service.get_run(run.run_id)
    assert final.status is RunStatus.FAILED

    assert orders_client.base_url == "http://live/orders"
    strategy = manager.get("demo")
    assert strategy.cooldown_seconds == 5.0
    assert strategy.signal_frequency_seconds == 15.0

    async with session_factory() as session:
        result = await session.execute(
            "SELECT status, error FROM strategy_runs WHERE run_id = ?",
            (run.run_id,),
        )
        row = result.fetchone()
    assert row is not None
    assert row["status"] == "failed"
    assert "boom" in (row["error"] or "")
