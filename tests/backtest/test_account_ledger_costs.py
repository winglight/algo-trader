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


@pytest.mark.anyio
async def test_snapshot_includes_net_pnl_fields() -> None:
    publisher = RecordingPublisher()

    timestamps = iter(
        [datetime(2024, 1, 1, 0, 0, i, tzinfo=timezone.utc) for i in range(5)]
    )

    def clock() -> datetime:
        try:
            return next(timestamps)
        except StopIteration:
            return datetime.now(timezone.utc)

    ledger = AccountLedger(publisher, clock=clock)
    await ledger.initialize("run-ledger", initial_cash=10000.0)

    buy_fill = MatchedFill(
        run_id="run-ledger",
        order_id="order-1",
        symbol="AAPL",
        side="BUY",
        quantity=10,
        price=100.0,
        fee=1.0,
        slippage=0.0,
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    await ledger.apply_fill(buy_fill)

    await ledger.mark_to_market({"AAPL": 101.0})
    snapshot = ledger.snapshot()

    assert snapshot["realized_pnl"] == pytest.approx(0.0)
    assert snapshot["unrealized_pnl"] == pytest.approx(10.0)
    assert snapshot["fees_paid"] == pytest.approx(1.0)
    assert snapshot["realized_pnl_net"] == pytest.approx(-1.0)
    assert snapshot["total_pnl"] == pytest.approx(10.0)
    assert snapshot["total_pnl_net"] == pytest.approx(9.0)
