from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Mapping

import httpx
import pytest
from fastapi import FastAPI

from src.backtest_service.application import create_app
from src.backtest_service.models import BacktestCreateRequest
from src.backtest_service.metrics import BacktestPerformanceRepository, MetricsEngine
from src.backtest_service.persistence import PersistenceManager
from src.backtest_service.repository import RunRepository
from src.backtest_service.service import BacktestService
from src.backtest_service.settings import BacktestAppSettings
from src.backtest_service.state import RunStateMachine, RunStatus
from src.backtest_service.tasks import BacktestTaskRegistry
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.redis_client.settings import RedisSettings
from src.strategy.metrics import InMemoryMetricsStore, StrategyPerformanceService


class InMemoryStatePublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def publish(self, run_id: str, payload: dict[str, object]) -> None:
        self.events.append((run_id, payload))


class RecordingPubSubChannel:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message: Mapping[str, object]) -> int:
        self.messages.append((channel, dict(message)))
        return 1


class DummyDataLoader:
    def __init__(self, bars: Mapping[str, list[dict[str, object]]]) -> None:
        self._bars = {symbol: [dict(item) for item in records] for symbol, records in bars.items()}
        self.calls: list[tuple[str, str | None]] = []

    async def load_klines(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
        timeframe: str | None = None,
    ) -> list[dict[str, object]]:
        self.calls.append((symbol, timeframe))
        return [dict(item) for item in self._bars.get(symbol, [])]


class RecordingTaskRegistry(BacktestTaskRegistry):
    def __init__(self) -> None:  # pragma: no cover - trivial init
        super().__init__()
        self.cancelled: list[str] = []

    async def cancel(self, run_id: str) -> bool:
        self.cancelled.append(run_id)
        return await super().cancel(run_id)


@pytest.fixture
async def app(tmp_path) -> "FastAPI":
    database_settings = DatabaseSettings(dsn="sqlite+memory://")
    redis_settings = RedisSettings()
    settings = BacktestAppSettings(
        database=database_settings,
        redis=redis_settings,
        jwt_secret="test-secret",
        request_id_header="X-Test-Request-ID",
        redis_channel_prefix="backtest:test",
        docs_url=None,
        openapi_url="/openapi.json",
        artifacts_root=tmp_path / "artifacts",
    )

    engine = create_async_engine(database_settings)
    session_factory = engine.session_factory()
    repository = RunRepository(session_factory, retry_policy=database_settings.retry_policy)
    publisher = InMemoryStatePublisher()
    task_registry = RecordingTaskRegistry()
    state_machine = RunStateMachine()
    metrics_store = InMemoryMetricsStore()
    performance_repository = BacktestPerformanceRepository(
        session_factory, retry_policy=database_settings.retry_policy
    )
    performance_service = StrategyPerformanceService(
        metrics_store, performance_repository
    )
    metrics_engine = MetricsEngine(performance_service)
    persistence_manager = PersistenceManager(settings.artifacts_root)
    service = BacktestService(
        repository,
        state_machine,
        task_registry,
        publisher,
        metrics_engine=metrics_engine,
        persistence_manager=persistence_manager,
    )

    bar_timestamp = datetime(2024, 1, 1, tzinfo=timezone.utc)
    data_loader = DummyDataLoader(
        {
            "AAPL": [
                {
                    "timestamp": bar_timestamp,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.5,
                    "close": 100.5,
                    "volume": 10.0,
                },
                {
                    "timestamp": bar_timestamp + timedelta(milliseconds=10),
                    "open": 100.5,
                    "high": 101.5,
                    "low": 100.0,
                    "close": 101.0,
                    "volume": 12.0,
                },
            ]
        }
    )
    pubsub = RecordingPubSubChannel()

    app = create_app(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        repository=repository,
        state_machine=state_machine,
        task_registry=task_registry,
        state_publisher=publisher,
        service=service,
        redis_manager=None,
        performance_service=performance_service,
        metrics_engine=metrics_engine,
        persistence_manager=persistence_manager,
        pubsub_channel=pubsub,
        data_loader=data_loader,
    )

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

    yield app

    await engine.dispose()


def _example_payload() -> dict[str, object]:
    now = datetime.now(timezone.utc)
    return {
        "strategy_id": "mean-reversion",
        "strategy_version": "1.0.0",
        "symbols": ["AAPL"],
        "start_at": (now - timedelta(days=2)).isoformat(),
        "end_at": (now - timedelta(days=1)).isoformat(),
        "initial_cash": 100000.0,
        "data_mode": "historical",
        "parameters": {"window": 20},
    }


@pytest.mark.anyio
async def test_create_and_fetch_run(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/backtests", json=_example_payload())
        assert response.status_code == 202
        data = response.json()
        run_id = data["run_id"]

        detail = await client.get(f"/api/backtests/{run_id}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["status"] == "pending"
        assert body["run_id"] == run_id

        listing = await client.get("/api/backtests")
        assert listing.status_code == 200
        items = listing.json()
        assert any(item["run_id"] == run_id for item in items)

    publisher = app.state.state_publisher
    assert isinstance(publisher, InMemoryStatePublisher)
    assert any(event[0] == run_id for event in publisher.events)


@pytest.mark.anyio
async def test_get_missing_run_returns_404(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/backtests/unknown")

    assert response.status_code == 404


@pytest.mark.anyio
async def test_invalid_transition_returns_conflict(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        create = await client.post("/api/backtests", json=_example_payload())
        run_id = create.json()["run_id"]

        running = await client.patch(
            f"/api/backtests/{run_id}", json={"status": "running"}
        )
        assert running.status_code == 200

        completed = await client.patch(
            f"/api/backtests/{run_id}", json={"status": "completed"}
        )
        assert completed.status_code == 200

        conflict = await client.patch(
            f"/api/backtests/{run_id}", json={"status": "running"}
        )

    assert conflict.status_code == 409


@pytest.mark.anyio
async def test_cancel_run_transitions_to_cancelled(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        create = await client.post("/api/backtests", json=_example_payload())
        run_id = create.json()["run_id"]

        await client.patch(f"/api/backtests/{run_id}", json={"status": "running"})
        cancelled = await client.patch(
            f"/api/backtests/{run_id}", json={"status": "cancelled"}
        )

    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    registry = app.state.task_registry
    assert isinstance(registry, RecordingTaskRegistry)
    assert run_id in registry.cancelled


@pytest.mark.anyio
async def test_list_artifacts_returns_empty_payload(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        create = await client.post("/api/backtests", json=_example_payload())
        run_id = create.json()["run_id"]

        response = await client.get(f"/api/backtests/{run_id}/artifacts")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_id"] == run_id
    assert payload["artifacts"] == []


@pytest.mark.anyio
async def test_iter_run_events_streams_updates(app) -> None:
    service: BacktestService = app.state.backtest_service
    payload = BacktestCreateRequest(**_example_payload())
    run = await service.create_run(payload)

    collected: list[dict[str, object]] = []

    async def consume_events() -> None:
        async for event in service.iter_run_events(run.run_id):
            collected.append(event)
            if len(collected) >= 2:
                break

    consumer = asyncio.create_task(consume_events())
    await service.update_run_status(run.run_id, RunStatus.RUNNING)
    await consumer

    assert collected[0]["status"] == "pending"
    assert collected[1]["status"] == "running"


@pytest.mark.anyio
async def test_market_klines_endpoint_returns_data(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/backtests", json=_example_payload())
        run_id = response.json()["run_id"]

        bars = await client.get(
            f"/api/backtests/{run_id}/market/klines",
            params={"symbol": "AAPL"},
        )

    assert bars.status_code == 200
    payload = bars.json()
    assert payload["symbol"] == "AAPL"
    assert payload["count"] == 2
    assert payload["items"][0]["open"] == pytest.approx(100.0)
    assert payload["items"][1]["close"] == pytest.approx(101.0)


@pytest.mark.anyio
async def test_market_subscription_endpoint_schedules_events(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/backtests", json=_example_payload())
        run_id = response.json()["run_id"]

        subscription = await client.post(
            f"/api/backtests/{run_id}/market/subscriptions",
            json={"symbols": ["AAPL"], "reset": True},
        )

    assert subscription.status_code == 200
    body = subscription.json()
    assert body["scheduled"] == 2
    assert body["symbols"] == ["AAPL"]

    manager = app.state.market_manager
    assert manager is not None
    assert "AAPL" in manager.get_symbols(run_id)


@pytest.mark.anyio
async def test_start_run_replays_market_data_and_publishes(app) -> None:
    transport = httpx.ASGITransport(app=app)
    channel = app.state.redis_channel
    assert isinstance(channel, RecordingPubSubChannel)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/backtests", json=_example_payload())
        run_id = response.json()["run_id"]

        start_response = await client.post(f"/api/backtests/{run_id}/start")
        assert start_response.status_code == 200

        for _ in range(20):
            detail = await client.get(f"/api/backtests/{run_id}")
            if detail.json()["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("Backtest run did not complete")

    assert channel.messages, "Expected market data to be published"
    market_messages = [
        (published_channel, payload)
        for published_channel, payload in channel.messages
        if published_channel.startswith(f"backtest.{run_id}.market.bar")
    ]
    assert market_messages, "Expected market bar events to be published"
    published_channel, payload = market_messages[0]
    assert payload["symbol"] == "AAPL"
    assert payload["data"]["close"] == pytest.approx(100.5)
