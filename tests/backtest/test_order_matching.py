from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.backtest_service.matching import BacktestOrder, OrderMatcher
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, payload: dict[str, object]) -> None:
        self.events.append((channel, payload))


@pytest.fixture
async def session_factory():
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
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

    yield session_factory

    await engine.dispose()


@pytest.mark.anyio
async def test_market_order_partial_fill(session_factory) -> None:
    publisher = RecordingPublisher()
    timestamps = iter(
        [
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
        ]
    )

    def clock() -> datetime:
        try:
            return next(timestamps)
        except StopIteration:  # pragma: no cover - defensive fallback
            return datetime.now(timezone.utc)

    matcher = OrderMatcher(
        session_factory,
        publisher,
        slippage_bps=5.0,
        fee_rate=0.001,
        clock=clock,
    )
    order = BacktestOrder(
        run_id="run-1",
        order_id="ord-1",
        symbol="AAPL",
        side="BUY",
        quantity=100,
        order_type="MARKET",
    )

    fills = await matcher.match_order(order, price=10.0, liquidity=40)
    assert len(fills) == 1
    fill = fills[0]
    assert order.status == "PARTIALLY_FILLED"
    assert pytest.approx(order.remaining_quantity, rel=1e-6) == 60
    assert pytest.approx(fill.price, rel=1e-6) == 10.0 * 1.0005
    assert pytest.approx(fill.fee, rel=1e-6) == fill.price * fill.quantity * 0.001
    assert fill.timestamp == datetime(2024, 1, 1, tzinfo=timezone.utc)

    async with session_factory() as session:
        result = await session.execute(
            "SELECT run_id, order_id, quantity, price, fee, slippage FROM fills"
        )
        rows = [tuple(row) for row in result.fetchall()]
    assert rows == [
        (
            "run-1",
            "ord-1",
            pytest.approx(40.0),
            pytest.approx(fill.price),
            pytest.approx(fill.fee),
            pytest.approx(fill.slippage),
        )
    ]

    assert publisher.events
    channel, payload = publisher.events[0]
    assert channel == "backtest.run-1.orders"
    assert payload["type"] == "fill"
    assert payload["order"]["status"] == "PARTIALLY_FILLED"


@pytest.mark.anyio
async def test_limit_order_rejects_when_price_not_reached(session_factory) -> None:
    publisher = RecordingPublisher()
    matcher = OrderMatcher(session_factory, publisher)
    order = BacktestOrder(
        run_id="run-2",
        order_id="ord-2",
        symbol="MSFT",
        side="SELL",
        quantity=10,
        order_type="LIMIT",
        limit_price=120.0,
    )

    fills = await matcher.match_order(order, price=119.5)
    assert fills == []
    assert order.status == "OPEN"

    async with session_factory() as session:
        result = await session.execute("SELECT COUNT(1) FROM fills")
        count = result.fetchone()[0]
    assert count == 0


@pytest.mark.anyio
async def test_cancel_order_pushes_event(session_factory) -> None:
    publisher = RecordingPublisher()
    matcher = OrderMatcher(session_factory, publisher)
    order = BacktestOrder(
        run_id="run-3",
        order_id="ord-3",
        symbol="TSLA",
        side="BUY",
        quantity=5,
        order_type="MARKET",
    )

    await matcher.cancel_order(order, reason="timeout")
    assert order.status == "CANCELLED"
    assert publisher.events
    channel, payload = publisher.events[-1]
    assert channel == "backtest.run-3.orders"
    assert payload["type"] == "cancel"
    assert payload["reason"] == "timeout"
