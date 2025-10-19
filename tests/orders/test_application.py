import asyncio
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.ib.exceptions import IBOrderError
from src.ib.orders import OrderResult
from src.orders import (
    OrderSide,
    OrderStatus,
    OrderType,
    OrdersServiceResources,
    OrdersServiceSettings,
    create_app,
)


def test_create_app_configures_logging_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    orders_settings_factory,
) -> None:
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_JSON", "0")

    settings = orders_settings_factory()
    app = create_app(settings=settings)

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config
    assert config.module_name == "orders_service"
    assert Path(config.log_dir) == tmp_path / "orders_service"
    assert config.json_format is False
    assert config.rotation == "midnight"


class DummyPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message: dict[str, object]) -> int:
        self.messages.append((channel, dict(message)))
        return 1


class DummyIBClient:
    def __init__(self) -> None:
        self.order_id = 1000
        self.cancelled: list[int] = []
        self.stock_requests: list[object] = []

    async def place_stock_order(self, request) -> OrderResult:
        self.order_id += 1
        self.stock_requests.append(request)
        return OrderResult(
            order_id=self.order_id,
            status="Submitted",
            filled=0.0,
            remaining=float(request.quantity),
            avg_fill_price=None,
            contract={"symbol": request.symbol, "secType": "STK", "exchange": request.exchange},
        )

    async def place_future_order(self, request) -> OrderResult:  # pragma: no cover - not used in test
        return await self.place_stock_order(request)

    async def cancel_order(self, order_id):
        self.cancelled.append(int(order_id))

    async def disconnect(self) -> None:  # pragma: no cover - not used in test
        return None


ORDERS_SCHEMA_SQL = """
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


class DummyRedisManager:
    def __init__(self, client: object | None = None) -> None:
        self.client = client
        self.closed = False

    async def init_pool(self) -> object | None:
        return self.client

    async def close(self) -> None:
        self.closed = True


def _create_test_application(
    *,
    ib_client: DummyIBClient | None = None,
    redis_manager: DummyRedisManager | None = None,
    settings: OrdersServiceSettings,
) -> tuple[TestClient, DummyIBClient, DummyPublisher, object]:
    database_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(database_settings)

    async def setup_schema() -> None:
        async with engine.begin() as session:
            await session.execute(ORDERS_SCHEMA_SQL)

    asyncio.run(setup_schema())

    ib_client = ib_client or DummyIBClient()
    publisher = DummyPublisher()

    resources = OrdersServiceResources(
        database_factory=lambda: engine,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )

    app = create_app(settings=settings, resources=resources)
    client = TestClient(app)
    return client, ib_client, publisher, engine


def test_orders_application_endpoints(orders_settings_factory) -> None:
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "app."})
    client, ib_client, publisher, engine = _create_test_application(settings=settings)

    payload = {
        "symbol": "AAPL",
        "side": OrderSide.BUY.value,
        "quantity": 1,
        "order_type": OrderType.MARKET.value,
    }

    with client:
        response = client.post("/orders", json=payload)
        assert response.status_code == 201
        order = response.json()["order"]
        first_id = order["id"]
        assert order["symbol"] == "AAPL"

        second = client.post(
            "/orders",
            json={
                "symbol": "MSFT",
                "side": OrderSide.SELL.value,
                "quantity": 2,
                "order_type": OrderType.MARKET.value,
            },
        )
        assert second.status_code == 201

        listing = client.get("/orders")
        assert listing.status_code == 200
        payload_list = listing.json()
        assert payload_list["total"] == 2
        assert len(payload_list["items"]) == 2

        cancel = client.delete(f"/orders/{first_id}", params={"reason": "test"})
        assert cancel.status_code == 200
        cancelled_order = cancel.json()["order"]
        assert cancelled_order["status"] == OrderStatus.CANCELLED.value

        bulk = client.post("/orders/cancel_all", json={"reason": "bulk"})
        assert bulk.status_code == 200
        result = bulk.json()
        assert result["cancelled"] == 1
        assert result["failed"] == []

        third = client.post(
            "/orders",
            json={
                "symbol": "TSLA",
                "side": OrderSide.BUY.value,
                "quantity": 1,
                "order_type": OrderType.LIMIT.value,
                "client_order_id": "7001",
            },
        )
        assert third.status_code == 201

        alias_cancel = client.post(
            "/orders/cancel",
            json={
                "client_order_id": "7001",
                "reason": "alias",
            },
        )
        assert alias_cancel.status_code == 200
        alias_payload = alias_cancel.json()["order"]
        assert alias_payload["status"] == OrderStatus.CANCELLED.value

    assert len(ib_client.cancelled) == 3
    asyncio.run(engine.dispose())


def test_submit_order_with_unsupported_type_returns_400(orders_settings_factory) -> None:
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "app."})
    client, ib_client, _, engine = _create_test_application(settings=settings)

    with client:
        response = client.post(
            "/orders",
            json={
                "symbol": "AAPL",
                "side": OrderSide.BUY.value,
                "quantity": 1,
                "order_type": OrderType.STOP.value,
            },
        )
        assert response.status_code == 400
        assert response.json()["detail"].startswith("unsupported order type")

    assert ib_client.stock_requests == []
    asyncio.run(engine.dispose())


def test_submit_order_returns_400_when_ib_rejects(orders_settings_factory) -> None:
    class RejectingIBClient(DummyIBClient):
        async def place_stock_order(self, request):  # type: ignore[override]
            raise IBOrderError("insufficient margin")

    rejecting_client = RejectingIBClient()
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "app."})
    client, _, _, engine = _create_test_application(
        ib_client=rejecting_client, settings=settings
    )

    with client:
        response = client.post(
            "/orders",
            json={
                "symbol": "AAPL",
                "side": OrderSide.BUY.value,
                "quantity": 1,
                "order_type": OrderType.MARKET.value,
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "insufficient margin"
    asyncio.run(engine.dispose())


def test_list_orders_rejects_unknown_status_filter(orders_settings_factory) -> None:
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "app."})
    client, _, _, engine = _create_test_application(settings=settings)

    with client:
        response = client.get("/orders", params={"statuses": "INVALID"})
        assert response.status_code == 400
        assert "Unknown order status" in response.json()["detail"]

    asyncio.run(engine.dispose())


def test_cancel_missing_order_returns_404(orders_settings_factory) -> None:
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "app."})
    client, _, _, engine = _create_test_application(settings=settings)

    with client:
        response = client.delete("/orders/999")
        assert response.status_code == 404
        assert response.json()["detail"] == "order not found for identifiers: id=999"

    asyncio.run(engine.dispose())


def test_readiness_reports_degraded_when_redis_missing(orders_settings_factory) -> None:
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "app."})
    client, _, _, engine = _create_test_application(
        redis_manager=DummyRedisManager(), settings=settings
    )

    with client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["dependencies"]["redis"] is False

    asyncio.run(engine.dispose())
