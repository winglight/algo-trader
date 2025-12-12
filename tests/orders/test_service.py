import asyncio
import types
from datetime import datetime, timedelta, timezone

import pytest

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.ib.exceptions import IBOrderError
from src.ib.orders import OrderResult
from src.orders import (
    OrderExecutionError,
    OrderExecutionService,
    OrderQuery,
    OrderRecord,
    OrderSide,
    OrderSource,
    OrderStatus,
    OrderSubmission,
    OrderType,
    TradeUpdate,
)
from src.orders.repository import OrderRepository

from tests.orders.schema import order_fills_schema_sql, orders_schema_sql

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class DummyPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message: dict[str, object]) -> int:
        self.messages.append((channel, dict(message)))
        return 1


class DummyIBClient:
    def __init__(self, stock_result: OrderResult | None = None, future_result: OrderResult | None = None) -> None:
        self.stock_result = stock_result or OrderResult(
            order_id=101,
            status="Submitted",
            filled=0.0,
            remaining=0.0,
            avg_fill_price=None,
            contract={"symbol": "AAPL", "secType": "STK", "exchange": "SMART"},
        )
        self.future_result = future_result or OrderResult(
            order_id=202,
            status="Submitted",
            filled=0.0,
            remaining=0.0,
            avg_fill_price=None,
            contract={"symbol": "ES", "secType": "FUT", "exchange": "CME"},
        )
        self.stock_requests = []
        self.future_requests = []
        self.disconnected = False
        self.cancelled: list[int] = []
        self.fail_next_cancel = False
        self.trade_update_handler = None
        self.execution_since_args: list = []

    async def place_stock_order(self, request):
        self.stock_requests.append(request)
        return self.stock_result

    async def place_future_order(self, request):
        self.future_requests.append(request)
        return self.future_result

    async def cancel_order(self, order_id):
        if self.fail_next_cancel:
            self.fail_next_cancel = False
            raise IBOrderError("Failed to cancel order")
        self.cancelled.append(int(order_id))

    async def disconnect(self) -> None:  # pragma: no cover - invoked during shutdown
        self.disconnected = True

    def set_trade_update_handler(self, handler):
        self.trade_update_handler = handler

    async def request_open_orders(self):
        return []

    async def request_executions(self, since=None):
        self.execution_since_args.append(since)
        return []


class PollingIBClient(DummyIBClient):
    def __init__(self) -> None:
        super().__init__()
        self.poll_update: TradeUpdate | None = None
        self.polled = False

    async def request_open_orders(self):
        if self.poll_update is None or self.polled:
            return []
        self.polled = True
        return [self.poll_update]

    async def request_executions(self, since=None):
        self.execution_since_args.append(since)
        return []


class AggregatingPollingIBClient(DummyIBClient):
    def __init__(self) -> None:
        super().__init__()
        self.open_updates: list[TradeUpdate] = []
        self.execution_updates: list[TradeUpdate] = []
        self.open_polled = False
        self.executions_polled = False

    async def request_open_orders(self):
        if self.open_polled:
            return []
        self.open_polled = True
        return list(self.open_updates)

    async def request_executions(self, since=None):
        if self.executions_polled:
            return []
        self.executions_polled = True
        self.execution_since_args.append(since)
        return list(self.execution_updates)


async def _create_repository() -> tuple[object, OrderRepository]:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with engine.begin() as session:
        await session.execute(orders_schema_sql())
        await session.execute(order_fills_schema_sql())

    repository = OrderRepository(session_factory)
    return engine, repository


async def test_submit_order_rejects_non_positive_quantity(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=0,
        order_type=OrderType.MARKET,
    )

    with pytest.raises(OrderExecutionError) as excinfo:
        await service.submit_order(submission)

    assert "quantity" in str(excinfo.value)
    records = await repository.list(OrderQuery(symbol="AAPL"))
    assert records == []
    assert ib_client.stock_requests == []

    await service.shutdown()
    await engine.dispose()


async def test_market_order_auto_cancel_triggers_when_unfilled(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
        market_auto_cancel_delay=0.05,
    )

    order = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1.0,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="88100",
        )
    )

    service._maybe_schedule_market_timeout(order)
    await asyncio.sleep(0.2)

    assert ib_client.cancelled == [88100]
    refreshed = await repository.get_by_id(order.id)
    assert refreshed is not None
    assert refreshed.status is OrderStatus.CANCELLED

    await service.shutdown()
    await engine.dispose()


async def test_market_order_auto_cancel_skips_when_fill_arrives(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
        market_auto_cancel_delay=0.2,
    )

    order = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1.0,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="88200",
        )
    )

    service._maybe_schedule_market_timeout(order)

    fill_time = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id="88200",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_quantity=1.0,
        last_fill_price=4300.0,
        avg_fill_price=4300.0,
        event_time=fill_time,
        message={
            "fill": {
                "execution": {
                    "execId": "AUTO-COMPLETE",
                    "permId": "AUTO-COMPLETE",
                    "time": fill_time.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4300.0,
                    "symbol": "MES",
                },
                "commissionReport": {
                    "execId": "AUTO-COMPLETE",
                    "commission": 0.3,
                    "realizedPNL": 1.0,
                    "currency": "USD",
                },
            }
        },
    )

    await service.handle_trade_update(update)
    await service._flush_order_updates()
    await asyncio.sleep(0.25)

    assert ib_client.cancelled == []
    refreshed = await repository.get_by_id(order.id)
    assert refreshed is not None
    assert refreshed.status is OrderStatus.FILLED

    await service.shutdown()
    await engine.dispose()


async def test_submit_order_rejects_unsupported_type_without_calling_ib(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.STOP,
    )

    with pytest.raises(OrderExecutionError) as excinfo:
        await service.submit_order(submission)

    assert "unsupported order type" in str(excinfo.value)
    assert ib_client.stock_requests == []
    total = await repository.count(OrderQuery(symbol="AAPL"))
    assert total == 0

    await service.shutdown()
    await engine.dispose()


async def test_reassignment_does_not_transfer_trade_metrics(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    existing_executed_at = (
        datetime.now(timezone.utc) - timedelta(minutes=5)
    ).replace(microsecond=0)
    existing_order = OrderRecord(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
        ib_order_id=str(ib_client.stock_result.order_id),
        filled_quantity=5.0,
        remaining_quantity=5.0,
        avg_fill_price=123.45,
        fill_price=123.45,
        executed_at=existing_executed_at,
        commission=1.23,
        pnl=9.87,
        realized_pnl=4.32,
        unrealized_pnl=5.55,
    )
    seeded = await repository.create(existing_order)

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10,
        order_type=OrderType.MARKET,
    )

    updated = await service.submit_order(submission)
    assert updated.id is not None
    assert updated.ib_order_id == str(ib_client.stock_result.order_id)
    assert updated.filled_quantity == pytest.approx(existing_order.filled_quantity or 0.0)
    assert updated.remaining_quantity == pytest.approx(
        existing_order.remaining_quantity or 0.0
    )
    assert updated.avg_fill_price == pytest.approx(existing_order.avg_fill_price or 0.0)
    assert updated.fill_price == pytest.approx(existing_order.fill_price or 0.0)
    assert updated.executed_at == existing_executed_at.replace(tzinfo=None)

    assert updated.commission in (None, 0.0)
    assert updated.pnl in (None, 0.0)
    assert updated.realized_pnl in (None, 0.0)
    assert updated.unrealized_pnl in (None, 0.0)

    reassigned_source = await repository.get_by_id(seeded.id)
    assert reassigned_source is not None
    assert reassigned_source.ib_order_id is None

    await service.shutdown()
    await engine.dispose()


async def test_submit_stock_order_persists_record_and_publishes_event(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "test."})
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=5,
        order_type=OrderType.LIMIT,
        limit_price=175.25,
        order_source=OrderSource.MANUAL,
        raw_payload={"requested_by": "tester"},
    )

    record = await service.submit_order(submission)
    assert record.id is not None
    assert record.symbol == "AAPL"
    assert record.sec_type == "STK"
    assert record.exchange == settings.default_stock_exchange
    assert record.order_source is OrderSource.MANUAL
    assert record.command_id is not None
    assert record.order_timestamp is not None

    stored = await repository.get_by_id(record.id)
    assert stored is not None
    assert stored.status is OrderStatus.SUBMITTED
    assert stored.command_id == record.command_id
    assert stored.order_timestamp == record.order_timestamp

    expected_status_channel = (
        f"{settings.redis_channel_prefix}{settings.redis_status_channel}"
    )
    status_events = [
        msg
        for channel, msg in publisher.messages
        if channel == expected_status_channel
    ]
    assert status_events, "status event should be published"
    assert status_events[0]["status"] == OrderStatus.SUBMITTED.value

    await service.shutdown()
    await engine.dispose()


async def test_submission_uses_metrics_owner_from_raw_payload(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    ib_client = DummyIBClient()
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "test."})
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
    )

    submission = OrderSubmission(
        symbol="MES",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=5000.5,
        raw_payload={"metrics_owner_id": "parent-001"},
    )

    record = await service.submit_order(submission)
    assert record.metrics_owner_id == "parent-001"

    stored = await repository.get_by_id(record.id)
    assert stored is not None
    assert stored.metrics_owner_id == "parent-001"

    await service.shutdown()
    await engine.dispose()


async def test_submit_future_order_uses_future_defaults(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    future_result = OrderResult(
        order_id=303,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"symbol": "ES", "secType": "FUT", "exchange": "CME"},
    )
    ib_client = DummyIBClient(future_result=future_result)
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="ES",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.MARKET,
        sec_type="FUT",
        last_trade_date="202406",
        multiplier="50",
        order_source=OrderSource.STRATEGY,
        strategy="alpha",
        strategy_name="Alpha",
    )

    record = await service.submit_order(submission)
    assert record.sec_type == "FUT"
    assert record.exchange == settings.default_future_exchange
    assert record.order_source is OrderSource.STRATEGY
    assert record.strategy == "alpha"
    assert ib_client.future_requests, "future order should be dispatched"

    await service.shutdown()
    await engine.dispose()


async def test_submit_future_order_normalises_exchange(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    future_result = OrderResult(
        order_id=404,
        status="Submitted",
        filled=0.0,
        remaining=0.0,
        avg_fill_price=None,
        contract={"symbol": "MNQ", "secType": "FUT", "exchange": "CME"},
    )
    ib_client = DummyIBClient(future_result=future_result)
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="MNQ",
        side="SELL",
        quantity=2,
        order_type="MKT",
        sec_type="FUT",
        exchange="CME",
    )

    record = await service.submit_order(submission)
    assert record.exchange == "CME"
    assert ib_client.future_requests
    assert ib_client.future_requests[-1].exchange == "CME"

    await service.shutdown()
    await engine.dispose()


@pytest.mark.anyio
async def test_submit_met_without_sec_type_infers_future_and_sets_cme(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="MET",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        sec_type="STK",
        exchange="SMART",
    )

    record = await service.submit_order(submission)
    assert record.sec_type == "FUT"
    assert record.exchange == "CME"
    assert ib_client.future_requests
    assert not ib_client.stock_requests

    await service.shutdown()
    await engine.dispose()


@pytest.mark.parametrize(
    "symbol,exchange",
    [
        ("MESZ4", "SMART"),
        ("ESM4", "GLOBEX"),
    ],
)
async def test_submit_index_future_with_expiry_forces_cme(
    symbol: str,
    exchange: str,
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol=symbol,
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        sec_type="FUT",
        exchange=exchange,
    )

    record = await service.submit_order(submission)
    assert record.exchange == "CME"
    assert ib_client.future_requests
    assert ib_client.future_requests[-1].exchange == "CME"

    await service.shutdown()
    await engine.dispose()


async def test_submit_index_future_without_sec_type_infers_future(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="M2K",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        sec_type="STK",
        exchange="SMART",
    )

    record = await service.submit_order(submission)
    assert record.sec_type == "FUT"
    assert record.exchange == "CME"
    assert ib_client.future_requests
    assert not ib_client.stock_requests

    await service.shutdown()
    await engine.dispose()


async def test_submit_order_surfaces_ib_errors(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()

    class FailingIBClient(DummyIBClient):
        async def place_future_order(self, request):  # type: ignore[override]
            raise IBOrderError("contract is not tradable")

    ib_client = FailingIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        sec_type="FUT",
        notes="Strategy: MNQ scalp",
    )

    with pytest.raises(OrderExecutionError, match="contract is not tradable"):
        await service.submit_order(submission)

    records = await repository.list(OrderQuery(symbol="MNQ"))
    assert len(records) == 1
    assert records[0].status is OrderStatus.REJECTED
    assert records[0].rejection_reason == "contract is not tradable"
    assert records[0].notes is not None
    assert "Strategy: MNQ scalp" in records[0].notes
    assert "contract is not tradable" in records[0].notes

    await service.shutdown()
    await engine.dispose()


async def test_submit_market_order_returns_filled_record(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    stock_result = OrderResult(
        order_id=505,
        status="PendingSubmit",
        filled=0.0,
        remaining=0.0,
        avg_fill_price=None,
        contract={"symbol": "AAPL", "secType": "STK", "exchange": "SMART"},
    )
    ib_client = DummyIBClient(stock_result=stock_result)
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side="BUY",
        quantity=3,
        order_type="MKT",
    )

    record = await service.submit_order(submission)
    assert record.status is OrderStatus.SUBMITTED
    assert record.filled_quantity == pytest.approx(0.0)
    assert record.remaining_quantity == pytest.approx(0.0)

    await service.shutdown()
    await engine.dispose()


async def test_submit_order_fails_before_ib_when_persistence_errors(
    monkeypatch, orders_settings_factory
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    async def failing_create(self, order):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        repository,
        "create",
        types.MethodType(failing_create, repository),
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
    )

    with pytest.raises(OrderExecutionError, match="failed to persist order"):
        await service.submit_order(submission)

    assert ib_client.stock_requests == []
    total = await repository.count(OrderQuery(symbol="AAPL"))
    assert total == 0

    await service.shutdown()
    await engine.dispose()


async def test_sync_with_broker_preserves_execution_updates(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = AggregatingPollingIBClient()
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "test."})
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="NFLX",
        side=OrderSide.SELL,
        quantity=2,
        order_type=OrderType.LIMIT,
        limit_price=380.0,
    )

    record = await service.submit_order(submission)
    assert record.id is not None
    identifier = record.ib_order_id or record.client_order_id
    assert identifier is not None

    ib_client.open_updates = [
        TradeUpdate(
            ib_order_id=identifier,
            status="Submitted",
            filled=0.0,
            remaining=2.0,
            avg_fill_price=None,
            commission=None,
            realized_pnl=None,
            unrealized_pnl=None,
            event_time=datetime.now(timezone.utc),
        )
    ]

    ib_client.execution_updates = [
        TradeUpdate(
            ib_order_id=identifier,
            status="Filled",
            filled=2.0,
            remaining=0.0,
            avg_fill_price=381.25,
            commission=3.75,
            realized_pnl=24.5,
            unrealized_pnl=0.0,
            event_time=datetime.now(timezone.utc),
        )
    ]

    updates = await service.sync_with_broker()
    assert ib_client.open_polled is True
    assert ib_client.executions_polled is True
    assert updates
    assert len(updates) == 1

    final_update = updates[0]
    assert final_update.status is OrderStatus.FILLED
    assert final_update.commission == pytest.approx(3.75)
    assert final_update.realized_pnl == pytest.approx(24.5)

    refreshed = await repository.get_by_id(record.id)
    assert refreshed is not None
    assert refreshed.commission == pytest.approx(3.75)
    assert refreshed.realized_pnl == pytest.approx(24.5)

    await service.shutdown()
    await engine.dispose()


async def test_handle_trade_update_updates_status_and_costs_only(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "test."})
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=2,
        order_type=OrderType.LIMIT,
        limit_price=170.0,
        order_source=OrderSource.MANUAL,
    )

    record = await service.submit_order(submission)
    assert await repository.count(OrderQuery(symbol="AAPL")) == 1

    original_limit = record.limit_price
    original_quantity = record.quantity
    original_remaining = record.remaining_quantity
    original_notes = record.notes
    external_identifier = record.ib_order_id or record.client_order_id
    assert external_identifier is not None
    assert ib_client.trade_update_handler is not None

    update = TradeUpdate(
        ib_order_id=external_identifier,
        status="Filled",
        filled=2.0,
        remaining=0.0,
        avg_fill_price=171.5,
        last_fill_price=171.5,
        commission=1.25,
        realized_pnl=10.0,
        event_time=datetime.now(timezone.utc),
    )

    updated = await service.handle_trade_update(update)
    assert updated is not None
    assert updated.status is OrderStatus.FILLED
    assert updated.filled_quantity == pytest.approx(2.0)
    assert updated.commission == pytest.approx(1.25)
    assert updated.pnl == pytest.approx(10.0)
    assert updated.realized_pnl == pytest.approx(10.0)
    assert updated.unrealized_pnl is None
    assert updated.fill_price == pytest.approx(171.5)
    assert updated.avg_fill_price == pytest.approx(171.5)
    assert updated.limit_price == original_limit
    assert updated.quantity == original_quantity
    assert updated.remaining_quantity == original_remaining
    assert updated.notes == original_notes

    # ensure trade updates never create duplicate orders
    assert await repository.count(OrderQuery(symbol="AAPL")) == 1

    await asyncio.sleep(getattr(service, "_flush_interval", 0.0) + 0.1)

    expected_status_channel = (
        f"{settings.redis_channel_prefix}{settings.redis_status_channel}"
    )
    status_events = [
        msg
        for channel, msg in publisher.messages
        if channel == expected_status_channel
    ]
    expected_fill_channel = (
        f"{settings.redis_channel_prefix}{settings.redis_fill_channel}"
    )
    fill_events = [
        msg for channel, msg in publisher.messages if channel == expected_fill_channel
    ]

    assert len(status_events) >= 2
    assert any(event.get("status") == OrderStatus.FILLED.value for event in status_events)
    assert fill_events, "fill events should capture executed quantities"
    assert fill_events[-1]["fill_delta"] == pytest.approx(2.0)

    await service.shutdown()
    await engine.dispose()


async def test_cancel_order_updates_status_and_notifies_publisher(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "orders."})
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=150.0,
        order_source=OrderSource.MANUAL,
        notes="Initial manual order",
    )
    record = await service.submit_order(submission)
    assert record.id is not None
    external_identifier = record.ib_order_id or record.client_order_id
    assert external_identifier is not None

    cancelled = await service.cancel_order(record.id, reason="user")
    assert cancelled.status is OrderStatus.CANCELLED
    assert int(str(external_identifier)) in ib_client.cancelled
    assert cancelled.notes is not None
    assert "Initial manual order" in cancelled.notes
    assert "user" in cancelled.notes

    expected_status_channel = (
        f"{settings.redis_channel_prefix}{settings.redis_status_channel}"
    )
    status_events = [
        msg
        for channel, msg in publisher.messages
        if channel == expected_status_channel
    ]
    assert any(event.get("status") == OrderStatus.CANCELLED.value for event in status_events)

    stored = await repository.get_by_id(record.id)
    assert stored is not None
    assert stored.status is OrderStatus.CANCELLED
    assert stored.notes is not None
    assert "Initial manual order" in stored.notes
    assert "user" in stored.notes

    await service.shutdown()
    await engine.dispose()


async def test_handle_trade_update_appends_rejection_reason_to_notes(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=170.0,
        order_source=OrderSource.MANUAL,
        notes="Strategy note",
    )

    record = await service.submit_order(submission)
    assert record.id is not None
    identifier = record.ib_order_id or record.client_order_id
    assert identifier is not None

    update = TradeUpdate(
        ib_order_id=identifier,
        status="Rejected",
        rejection_reason="Insufficient margin",
        event_time=datetime.now(timezone.utc),
    )

    updated = await service.handle_trade_update(update)
    assert updated is not None
    assert updated.status is OrderStatus.REJECTED
    assert updated.rejection_reason == "Insufficient margin"
    assert updated.notes is not None
    assert "Strategy note" in updated.notes
    assert "Insufficient margin" in updated.notes

    await service.shutdown()

    stored = await repository.get_by_id(record.id)
    assert stored is not None
    assert stored.notes is not None
    assert "Strategy note" in stored.notes
    assert "Insufficient margin" in stored.notes

    await engine.dispose()


async def test_cancel_order_without_external_identifier_updates_locally(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    record = await repository.create(
        OrderRecord(
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=1.0,
            order_type=OrderType.LIMIT,
            limit_price=150.0,
            status=OrderStatus.SUBMITTED,
        )
    )
    assert record.id is not None

    cancelled = await service.cancel_order(record.id, reason="user")
    assert cancelled.status is OrderStatus.CANCELLED
    assert not ib_client.cancelled

    stored = await repository.get_by_id(record.id)
    assert stored is not None
    assert stored.status is OrderStatus.CANCELLED

    await service.shutdown()
    await engine.dispose()


async def test_cancel_order_by_identifier_uses_ib_order_id(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    _ = await repository.create(
        OrderRecord(
            symbol="AAPL",
            side=OrderSide.SELL,
            quantity=1.0,
            order_type=OrderType.LIMIT,
            limit_price=150.0,
            status=OrderStatus.SUBMITTED,
            ib_order_id="5001",
        )
    )

    cancelled = await service.cancel_order_by_identifier(ib_order_id="5001", reason="manual")
    assert cancelled.status is OrderStatus.CANCELLED
    assert 5001 in ib_client.cancelled

    await service.shutdown()
    await engine.dispose()


async def test_cancel_order_by_identifier_uses_client_order_id(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    _ = await repository.create(
        OrderRecord(
            symbol="MSFT",
            side=OrderSide.BUY,
            quantity=2.0,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            client_order_id="6001",
        )
    )

    cancelled = await service.cancel_order_by_identifier(client_order_id="6001", reason="manual")
    assert cancelled.status is OrderStatus.CANCELLED
    assert 6001 in ib_client.cancelled

    await service.shutdown()
    await engine.dispose()


async def test_cancel_all_orders_collects_failures(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = DummyIBClient()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission1 = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=175.0,
    )
    submission2 = OrderSubmission(
        symbol="MSFT",
        side=OrderSide.SELL,
        quantity=2,
        order_type=OrderType.LIMIT,
        limit_price=320.0,
    )

    order1 = await service.submit_order(submission1)
    order2 = await service.submit_order(submission2)
    assert order1.id is not None and order2.id is not None

    ib_client.fail_next_cancel = True
    result = await service.cancel_all_orders(reason="bulk")

    assert result.cancelled == 1
    assert len(result.failed) == 1
    failed_id, message = result.failed[0]
    assert failed_id in {order1.id, order2.id}
    assert "Failed" in message

    remaining = await repository.get_by_id(failed_id)
    assert remaining is not None
    assert remaining.status is OrderStatus.SUBMITTED

    await service.shutdown()
    await engine.dispose()


async def test_sync_with_broker_polls_and_updates(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    ib_client = PollingIBClient()
    settings = orders_settings_factory({"ORDERS_REDIS_CHANNEL_PREFIX": "test."})
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="TSLA",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
    )

    record = await service.submit_order(submission)
    assert record.id is not None
    identifier = record.ib_order_id or record.client_order_id
    assert identifier is not None

    ib_client.poll_update = TradeUpdate(
        ib_order_id=identifier,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        avg_fill_price=175.25,
        commission=4.5,
        realized_pnl=12.25,
        unrealized_pnl=-1.5,
        event_time=datetime.now(timezone.utc),
    )

    updates = await service.sync_with_broker()
    assert ib_client.polled is True
    assert updates
    assert updates[0].status is OrderStatus.FILLED

    refreshed = await repository.get_by_id(record.id)
    assert refreshed is not None
    assert refreshed.status is OrderStatus.FILLED
    assert refreshed.avg_fill_price == 175.25
    assert refreshed.commission == 4.5
    assert refreshed.realized_pnl == 12.25
    assert refreshed.unrealized_pnl == -1.5
    assert refreshed.pnl == pytest.approx(10.75)

    await service.shutdown()
    await engine.dispose()
