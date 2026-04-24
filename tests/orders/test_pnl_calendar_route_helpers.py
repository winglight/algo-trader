from src.common.orders import OrderSide
from src.orders.models import OrderRecord
from src.orders.routes.orders import _build_pnl_calendar_trade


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
