from datetime import date, datetime, timezone

from src.common.orders import OrderSide
from src.orders.models import OrderRecord
from src.orders.routes.orders import _build_pnl_calendar_overview, _build_pnl_calendar_trade


def test_build_pnl_calendar_trade_sets_buy_sell_from_order_side() -> None:
    record = OrderRecord(
        id=123,
        symbol="MNQ",
        side=OrderSide.SELL,
        quantity=1,
        filled_quantity=1,
        realized_pnl=10.5,
    )

    trade = _build_pnl_calendar_trade(record)

    assert trade["Buy/Sell"] == "Sell"


def test_build_pnl_calendar_trade_exposes_backend_net_roi() -> None:
    record = OrderRecord(
        id=123,
        symbol="MNQ",
        side=OrderSide.SELL,
        quantity=2,
        filled_quantity=2,
        avg_fill_price=100,
        realized_pnl=-20,
    )

    trade = _build_pnl_calendar_trade(record)

    assert trade["TradeAmount"] == 200
    assert trade["NetRoi"] == -0.1


def test_build_pnl_calendar_overview_populates_group_roi_from_backend() -> None:
    executed_at = datetime(2026, 4, 24, 14, 30, tzinfo=timezone.utc)
    records = [
        OrderRecord(
            id=1,
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1,
            filled_quantity=1,
            avg_fill_price=100,
            realized_pnl=0,
            executed_at=executed_at,
        ),
        OrderRecord(
            id=2,
            symbol="MNQ",
            side=OrderSide.SELL,
            quantity=1,
            filled_quantity=1,
            avg_fill_price=100,
            realized_pnl=-20,
            executed_at=executed_at,
        ),
    ]

    overview = _build_pnl_calendar_overview(
        records,
        start=None,
        end=None,
        symbol_filter=None,
        strategy_filter=None,
        month_anchor=date(2026, 4, 1),
    )

    group = overview["days"][0]["groups"][0]
    assert group["netRoi"] == -0.1
    assert group["roi"] == -0.1
