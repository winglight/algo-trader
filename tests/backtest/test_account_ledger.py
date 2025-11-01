from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.backtest_service.accounts import AccountLedger
from src.backtest_service.matching import MatchedFill


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, payload: dict[str, object]) -> None:
        self.events.append((channel, payload))


@pytest.fixture
async def ledger() -> tuple[AccountLedger, RecordingPublisher]:
    publisher = RecordingPublisher()
    timestamps = iter(
        [
            datetime(2024, 1, 1, 0, 0, i, tzinfo=timezone.utc)
            for i in range(10)
        ]
    )

    def clock() -> datetime:
        try:
            return next(timestamps)
        except StopIteration:  # pragma: no cover - defensive fallback
            return datetime.now(timezone.utc)

    ledger = AccountLedger(publisher, clock=clock)
    await ledger.initialize("run-ledger", initial_cash=10000.0)
    return ledger, publisher


@pytest.mark.anyio
async def test_mark_to_market_and_realized_pnl_reset(
    ledger: tuple[AccountLedger, RecordingPublisher]
) -> None:
    account_ledger, publisher = ledger
    buy_fill = MatchedFill(
        run_id="run-ledger",
        order_id="order-1",
        symbol="AAPL",
        side="BUY",
        quantity=10,
        price=100.0,
        fee=0.0,
        slippage=0.0,
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    await account_ledger.apply_fill(buy_fill)

    await account_ledger.mark_to_market({"AAPL": 105.0})
    snapshot = account_ledger.snapshot()
    assert pytest.approx(snapshot["unrealized_pnl"], rel=1e-6) == 50.0
    assert pytest.approx(snapshot["total_pnl"], rel=1e-6) == 50.0
    assert snapshot["positions"]["AAPL"]["quantity"] == 10

    sell_fill = MatchedFill(
        run_id="run-ledger",
        order_id="order-2",
        symbol="AAPL",
        side="SELL",
        quantity=10,
        price=100.0,
        fee=0.0,
        slippage=0.0,
        timestamp=datetime(2024, 1, 1, 0, 0, 5, tzinfo=timezone.utc),
    )
    await account_ledger.apply_fill(sell_fill)
    await account_ledger.mark_to_market({"AAPL": 100.0})
    final_snapshot = account_ledger.snapshot()
    assert final_snapshot["positions"] == {}
    assert pytest.approx(final_snapshot["total_pnl"], abs=1e-9) == 0.0
    assert pytest.approx(final_snapshot["cash"], rel=1e-6) == 10000.0

    account_events = [event for event in publisher.events if event[0].endswith(".account")]
    assert account_events, "expected account broadcast events"


@pytest.mark.anyio
async def test_handle_order_reject_publishes_event(
    ledger: tuple[AccountLedger, RecordingPublisher]
) -> None:
    account_ledger, publisher = ledger
    await account_ledger.handle_order_reject({"order_id": "ord-9"}, "insufficient margin")
    assert publisher.events
    channel, payload = publisher.events[-1]
    assert channel == "backtest.run-ledger.orders"
    assert payload["type"] == "reject"
    assert payload["reason"] == "insufficient margin"
