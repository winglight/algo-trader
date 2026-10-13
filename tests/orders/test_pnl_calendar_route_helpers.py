from datetime import date
from types import SimpleNamespace

import pytest

from src.orders.routes.orders import get_pnl_calendar_overview, _fetch_pnl_calendar_trades
from tests.orders.performance_fixtures import FactsRepository, shared_close


@pytest.mark.asyncio
async def test_calendar_detail_uses_exact_lots_and_actual_fees_not_reported_total():
    rows = shared_close()
    rows[-1]["execution_reported_pnl"] = 99999
    result = await _fetch_pnl_calendar_trades(
        FactsRepository(rows),
        trade_date=date(2026, 10, 1),
        symbol="AAPL",
        strategy_filter="spec-deployment:2",
    )
    assert [t["FifoPnlRealized"] for t in result["trades"]] == [-2, 98.5]
    assert sum(t["FifoPnlRealized"] for t in result["trades"]) == 96.5
    assert result["trades"][1]["EntryTransactionID"] == "b"
    assert result["trades"][1]["Strategy"] == "spec-deployment:2"
    assert result["trades"][1]["Buy/Sell"] == "Sell"
    assert result["trades"][1]["PositionSide"] == "Long"


@pytest.mark.asyncio
async def test_overview_is_lightweight_and_reconciles_complete_rounds():
    repo = FactsRepository()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(order_repository=repo)))
    result = await get_pnl_calendar_overview(
        request,
        start=date(2026, 10, 1),
        end=date(2026, 10, 1),
        symbol=None,
        strategy=None,
        month_anchor=date(2026, 10, 1),
    )
    assert result["stats"]["netPnl"] == 294
    assert result["stats"]["totalTrades"] == 1
    assert result["days"][0]["tradeCount"] == 1
    assert result["days"][0]["netPnl"] == 294
    assert not result["trades"] and not result["days"][0]["trades"]
    assert not result["days"][0]["groups"][0]["trades"]
    assert result["strategy_options"] == ["spec-deployment:1", "spec-deployment:2"]
    assert result["weeklyMetrics"] == [
        {
            "weekStart": "2026-09-28",
            "tradeCount": 1,
            "netPnl": 294,
            "winRate": 1,
            "maxWin": 197.5,
            "maxLoss": 0,
            "followsDailyLimit": True,
        }
    ]


@pytest.mark.asyncio
async def test_weekend_execution_is_not_moved_to_monday_or_friday():
    rows = shared_close()
    for row in rows:
        row["fill_time"] = "2026-10-04T01:00:00Z"
    result = await _fetch_pnl_calendar_trades(
        FactsRepository(rows), trade_date=date(2026, 10, 3), symbol="AAPL"
    )
    assert result["trades"] and all(t["TradeDate"] == "2026-10-03" for t in result["trades"])
