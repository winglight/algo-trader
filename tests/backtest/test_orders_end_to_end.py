from datetime import datetime, timedelta, timezone

import asyncio
import httpx
import pytest

from src.backtest_service.application import create_app
from src.backtest_service.repository import RunRepository
from src.backtest_service.service import BacktestService
from src.backtest_service.settings import BacktestAppSettings
from src.backtest_service.state import RunStateMachine, RunStatus
from src.backtest_service.tasks import BacktestTaskRegistry
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.redis_client.settings import RedisSettings


class RecordingStatePublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def publish(self, run_id: str, payload: dict[str, object]) -> None:
        self.events.append((run_id, dict(payload)))


class RecordingPubSubChannel:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message):
        self.messages.append((channel, dict(message)))
        return 1


@pytest.fixture
async def orders_app(tmp_path):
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
    publisher = RecordingStatePublisher()
    task_registry = BacktestTaskRegistry()
    state_machine = RunStateMachine()
    service = BacktestService(
        repository,
        state_machine,
        task_registry,
        publisher,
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
        pubsub_channel=pubsub,
        data_loader=None,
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

    yield app, session_factory, pubsub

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
async def test_order_submission_updates_account_and_redis(orders_app) -> None:
    app, session_factory, pubsub = orders_app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        payload = _example_payload()
        response = await client.post("/api/backtests", json=payload)
        assert response.status_code == 202
        run_id = response.json()["run_id"]

        start_response = await client.post(f"/api/backtests/{run_id}/start")
        assert start_response.status_code == 200
        assert RunStatus(start_response.json()["status"]) is RunStatus.RUNNING

        # Allow the executor to initialise ledgers and complete.
        for _ in range(10):
            await asyncio.sleep(0)
            current = await client.get(f"/api/backtests/{run_id}")
            if RunStatus(current.json()["status"]) is RunStatus.COMPLETED:
                break

        await app.state.orders_registry.update_price(run_id, "AAPL", 101.0)

        order_payload = {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 5,
            "type": "MARKET",
            "clientOrderId": "client-123",
        }
        submit_response = await client.post(
            f"/api/backtests/{run_id}/orders",
            json=order_payload,
        )
        assert submit_response.status_code == 201
        data = submit_response.json()
        assert data["order"]["status"] in {"FILLED", "PARTIALLY_FILLED"}
        assert data["fills"], "Expected a fill to be recorded"

        events = await app.state.account_registry.get_events(run_id)
        assert events, "account events were not recorded"
        last_event = events[-1]
        assert last_event.get("last_fill") is not None

        order_messages = [
            message for message in pubsub.messages if message[0] == f"backtest.{run_id}.orders"
        ]
        assert order_messages, "no order events were published to Redis"
        assert any(msg[1].get("type") == "fill" for msg in order_messages)

        async with session_factory() as session:
            result = await session.execute(
                "SELECT COUNT(1) FROM fills WHERE run_id = ?", (run_id,)
            )
            count = result.fetchone()[0]
        assert count == 1

        list_response = await client.get(f"/api/backtests/{run_id}/orders")
        assert list_response.status_code == 200
        assert list_response.json()["total"] == 1

        fills_response = await client.get(f"/api/backtests/{run_id}/fills")
        assert fills_response.status_code == 200
        assert fills_response.json()["total"] == 1
