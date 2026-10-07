from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.orders.models import OrderRecord
from src.orders.routes.orders import (
    _build_pnl_calendar_overview,
    _build_pnl_calendar_trade,
    _build_pnl_calendar_trade_details,
    _fetch_pnl_calendar_trades,
    get_pnl_calendar_overview,
)


@pytest.mark.parametrize("side,expected", [(OrderSide.BUY, [4, -12]), (OrderSide.SELL, [-6, 4])])
def test_trade_details_allocate_each_opening_price_and_preserve_total(side, expected) -> None:
    opened = datetime(2026, 4, 23, 14, 30, tzinfo=timezone.utc)
    closed = datetime(2026, 4, 24, 15, 30, tzinfo=timezone.utc)
    quantities = [1, 2] if side == OrderSide.BUY else [1, 1]
    entries = {
        str(index + 1): OrderRecord(
            adapter_id="ibkr_paper", id=index + 1, symbol="AAPL", sec_type="STK",
            side=side, avg_fill_price=price, filled_quantity=5,
            executed_at=opened.replace(minute=30 + index), strategy=f"s{index + 1}",
            strategy_name=f"Strategy {index + 1}",
        ).as_dict()
        for index, price in enumerate([100, 110])
    }
    record = OrderRecord(
        adapter_id="ibkr_paper", id=3, symbol="AAPL", sec_type="STK",
        side=OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY,
        avg_fill_price=105, filled_quantity=sum(quantities), realized_pnl=sum(expected),
        executed_at=closed, entry_strategy_names=["Strategy 1", "Strategy 2"],
        entry_order_links=[{"order_id": str(index + 1), "quantity": quantity}
                           for index, quantity in enumerate(quantities)],
    )
    trades = _build_pnl_calendar_trade_details(record, entries)
    assert [trade["TransactionID"] for trade in trades] == ["3", "3"]
    assert [trade["EntryTransactionID"] for trade in trades] == ["1", "2"]
    assert [trade["StrategyName"] for trade in trades] == ["Strategy 1", "Strategy 2"]
    assert [trade["Quantity"] for trade in trades] == quantities
    assert [trade["FifoPnlRealized"] for trade in trades] == expected
    assert sum(trade["FifoPnlRealized"] for trade in trades) == record.realized_pnl
    assert sum(trade["TradeAmount"] for trade in trades) == _build_pnl_calendar_trade(record)["TradeAmount"]
    assert trades[0]["OpenDateTime"] != trades[1]["OpenDateTime"]
    assert all(trade["PnlAllocation"] == "entry_price" for trade in trades)
    assert all(trade["NetRoi"] == trade["FifoPnlRealized"] / trade["TradeAmount"] for trade in trades)


def test_trade_details_keep_separate_openings_of_same_strategy_and_mark_missing_prices() -> None:
    record = OrderRecord(
        adapter_id="ibkr_paper", id=3, symbol="MNQ", side=OrderSide.SELL,
        filled_quantity=3, realized_pnl=90,
        entry_order_links=[
            {"order_id": "1", "quantity": 1, "strategy_name": "Same", "opened_at": "2026-04-23T14:30:00Z"},
            {"order_id": "2", "quantity": 2, "strategy_name": "Same", "opened_at": "2026-04-23T14:31:00Z"},
        ],
    )
    trades = _build_pnl_calendar_trade_details(record, {})
    assert len(trades) == 2
    assert [trade["FifoPnlRealized"] for trade in trades] == [30, 60]
    assert all(trade["PnlAllocation"] == "quantity" for trade in trades)


@pytest.mark.parametrize("symbol,payload,multiplier", [("MNQ", {}, 2), ("CUSTOM", {"multiplier": "50"}, 50)])
def test_trade_details_use_futures_contract_multiplier(symbol, payload, multiplier) -> None:
    record = OrderRecord(
        adapter_id="ibkr_paper", id=3, symbol=symbol, sec_type="FUT", side=OrderSide.SELL,
        filled_quantity=2, avg_fill_price=105, realized_pnl=-2, raw_payload=payload,
        entry_order_links=[{"order_id": "1", "quantity": 1}, {"order_id": "2", "quantity": 1}],
    )
    entries = {"1": {"avg_fill_price": 100, "side": "BUY"}, "2": {"avg_fill_price": 110, "side": "BUY"}}
    trades = _build_pnl_calendar_trade_details(record, entries)
    assert [trade["FifoPnlRealized"] for trade in trades] == [5 * multiplier - 1, -5 * multiplier - 1]
    assert all(trade["PnlAllocation"] == "entry_price" for trade in trades)


@pytest.mark.asyncio
async def test_trade_details_load_earlier_entries_and_filter_after_splitting() -> None:
    entries = [{"id": 1, "avg_fill_price": 100, "side": "BUY", "strategy_name": "First"},
               {"id": 2, "avg_fill_price": 110, "side": "BUY", "strategy_name": "Second"}]
    close = OrderRecord(
        adapter_id="ibkr_paper", id=3, symbol="AAPL", sec_type="STK", side=OrderSide.SELL,
        filled_quantity=2, avg_fill_price=105, realized_pnl=0,
        entry_order_links=[{"order_id": "1", "quantity": 1}, {"order_id": "2", "quantity": 1}],
    )

    class Repository:
        async def fetch_all(self, sql, params):
            if "SELECT * FROM orders WHERE id IN" in sql:
                assert list(params) == [1, 2]
                return entries
            assert "Second" not in params
            return [{"id": 3}]

        async def get_by_id(self, order_id):
            return close

    result = await _fetch_pnl_calendar_trades(
        Repository(), trade_date=date(2026, 4, 24), symbol="AAPL", strategy_filter="Second",
    )
    assert len(result["trades"]) == 1
    assert result["trades"][0]["StrategyName"] == "Second"
    assert result["trades"][0]["FifoPnlRealized"] == -5


def test_build_pnl_calendar_trade_sets_buy_sell_from_order_side() -> None:
    record = OrderRecord(
        adapter_id="ibkr_paper",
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
        adapter_id="ibkr_paper",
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
            adapter_id="ibkr_paper",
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
            adapter_id="ibkr_paper",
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


@pytest.mark.asyncio
async def test_pnl_calendar_overview_defaults_to_anchor_month_window() -> None:
    class Repository:
        def __init__(self) -> None:
            self.calls = []

        async def list_for_pnl_calendar(self, query):
            self.calls.append(query)
            return []

    repository = Repository()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(order_repository=repository)))

    overview = await get_pnl_calendar_overview(
        request,
        start=None,
        end=None,
        symbol=None,
        strategy=None,
        month_anchor=date(2026, 6, 1),
    )

    assert overview["month_anchor"] == "2026-06-01"
    assert overview["trades"] == []
    assert overview["days"] == []
    assert repository.calls
    query = repository.calls[0]
    assert query.created_from == datetime(2026, 5, 30, 4, 0, tzinfo=timezone.utc)
    assert query.created_to == datetime(2026, 7, 3, 4, 0, tzinfo=timezone.utc)
