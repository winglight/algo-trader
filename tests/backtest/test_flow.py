from __future__ import annotations

from datetime import datetime, timezone

import pytest

from pathlib import Path

from src.backtest_service.accounts import AccountLedger
from src.backtest_service.matching import BacktestOrder, MatchedFill, OrderMatcher
from src.backtest_service.persistence.manager import PersistenceManager
from src.backtest_service.validation import compare_orders_csv_to_db
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, payload: dict[str, object]) -> None:
        self.events.append((channel, payload))


@pytest.fixture
async def resources():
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

    publisher = RecordingPublisher()
    timestamps = iter(
        [
            datetime(2024, 1, 1, 0, 0, i, tzinfo=timezone.utc)
            for i in range(20)
        ]
    )

    def clock() -> datetime:
        try:
            return next(timestamps)
        except StopIteration:  # pragma: no cover - defensive fallback
            return datetime.now(timezone.utc)

    matcher = OrderMatcher(session_factory, publisher, fee_rate=0.0, clock=clock)
    ledger = AccountLedger(publisher, clock=clock)
    await ledger.initialize("run-flow", initial_cash=5000.0)

    yield session_factory, matcher, ledger, publisher

    await engine.dispose()


@pytest.mark.anyio
async def test_end_to_end_order_flow(resources, tmp_path: Path) -> None:
    session_factory, matcher, ledger, publisher = resources

    recorded_fills: list[MatchedFill] = []

    buy_order = BacktestOrder(
        run_id="run-flow",
        order_id="order-buy",
        symbol="AAPL",
        side="BUY",
        quantity=10,
        order_type="LIMIT",
        limit_price=101.0,
    )

    fills = await matcher.match_order(buy_order, price=100.0, liquidity=6)
    for fill in fills:
        recorded_fills.append(fill)
        await ledger.apply_fill(fill)
    assert buy_order.status == "PARTIALLY_FILLED"

    fills = await matcher.match_order(buy_order, price=100.0, liquidity=10)
    for fill in fills:
        recorded_fills.append(fill)
        await ledger.apply_fill(fill)
    assert buy_order.status == "FILLED"

    await ledger.mark_to_market({"AAPL": 100.0})

    sell_order = BacktestOrder(
        run_id="run-flow",
        order_id="order-sell",
        symbol="AAPL",
        side="SELL",
        quantity=10,
        order_type="LIMIT",
        limit_price=99.0,
    )
    fills = await matcher.match_order(sell_order, price=100.0, liquidity=20)
    for fill in fills:
        recorded_fills.append(fill)
        await ledger.apply_fill(fill)

    await ledger.mark_to_market({"AAPL": 100.0})
    final_snapshot = ledger.snapshot()
    assert final_snapshot["positions"] == {}
    assert pytest.approx(final_snapshot["total_pnl"], abs=1e-9) == 0.0

    async with session_factory() as session:
        result = await session.execute("SELECT COUNT(1) FROM fills")
        count = result.fetchone()[0]
    assert count == 3  # two buy fills (partial + completion) and one sell fill

    persistence = PersistenceManager(tmp_path)
    orders_payload = [
        {
            "order_id": fill.order_id,
            "symbol": fill.symbol,
            "side": fill.side,
            "quantity": fill.quantity,
            "price": fill.price,
            "fee": fill.fee,
            "slippage": fill.slippage,
            "timestamp": fill.timestamp.isoformat(),
            "pnl": 0.0,
        }
        for fill in recorded_fills
    ]
    orders_path = await persistence.write_orders_csv("run-flow", orders_payload)

    # ensure the exported orders CSV matches the canonical database contents
    mismatches = await compare_orders_csv_to_db(session_factory, "run-flow", orders_path)
    assert not mismatches


    order_events = [event for event in publisher.events if event[0].endswith(".orders")]
    account_events = [event for event in publisher.events if event[0].endswith(".account")]
    assert len(order_events) >= 3
    assert len(account_events) >= 3
