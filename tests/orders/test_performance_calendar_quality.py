"""Calendar quality outcomes must not manufacture complete accounting."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.orders.performance_calendar import calendar_snapshot
from src.orders.routes.orders import get_pnl_calendar_overview
from tests.orders.performance_fixtures import FactsRepository, execution, shared_close


async def calendar(rows, **kwargs):
    return await calendar_snapshot(
        FactsRepository(rows), start=None, end=None,
        month_anchor=date(2026, 10, 1), **kwargs,
    )


@pytest.mark.asyncio
async def test_missing_opening_link_is_an_explicit_result_with_diagnostics():
    rows = [shared_close()[-1]]
    before = deepcopy(rows)
    result = await calendar(rows)
    assert rows == before
    assert result["quality"]["status"] == "INCOMPLETE"
    assert result["quality"]["metricStatus"] == "UNAVAILABLE"
    issues = result["quality"]["issues"]
    assert {i["code"] for i in issues} == {
        "MISSING_OPENING_LOT", "UNRESOLVED_ENTRY_LINK",
    }
    assert all(i["orderId"] == "3" and i["fillId"] == "c" for i in issues)
    assert all(i["entryOrderIds"] == ["1", "2"] for i in issues)
    assert all("account" not in i and "adapter_metadata" not in i for i in issues)
    assert all(value is None for value in result["stats"].values())
    assert all(value is None for value in result["month_summary"].values())
    assert result["days"] == result["trades"] == result["weeklyMetrics"] == []
    assert result["charts"]["dailyNet"] == {"labels": [], "data": []}
    assert result["strategy_options"] == ["RISK"]
    assert result["base_symbol_options"] == ["AAPL"]
    assert result["ledgerRevision"] and result["calculationVersion"]


@pytest.mark.asyncio
async def test_partly_matched_close_does_not_publish_partial_net_as_complete():
    rows = shared_close()
    result = await calendar([rows[0], rows[2]])
    assert result["quality"]["status"] == "INCOMPLETE"
    assert result["stats"]["netPnl"] is None
    assert result["charts"]["dailyCumulative"]["data"] == []


@pytest.mark.asyncio
async def test_previous_month_entries_replay_before_calendar_filter():
    rows = shared_close()
    rows[0]["fill_time"] = rows[1]["fill_time"] = "2026-09-30T14:00:00Z"
    result = await calendar(rows)
    assert result["quality"]["status"] == "COMPLETE"
    # October cash realization includes close fees only; round metrics retain
    # opening fees. Do not subtract those fees twice or trim the opening lots.
    assert result["stats"]["netPnl"] == 297
    assert result["stats"]["totalTrades"] == 1
    assert result["stats"]["avgTradePnl"] == 197.5


@pytest.mark.asyncio
async def test_partial_close_fills_consume_order_links_once():
    rows = [
        execution("a", 1, "BUY", 10, 100, "spec-deployment:1", 1),
        execution("b", 2, "SELL", 4, 110, "RISK", 0.4,
                  parent_order_id="2", entry_order_links=[{"order_id": 1, "quantity": 10}]),
        execution("c", 3, "SELL", 6, 110, "RISK", 0.6,
                  parent_order_id="2", entry_order_links=[{"order_id": 1, "quantity": 10}]),
    ]
    result = await calendar(rows)
    assert result["quality"]["status"] == "COMPLETE"
    assert result["stats"]["netPnl"] == 98
    assert result["stats"]["totalTrades"] == 1


@pytest.mark.asyncio
async def test_unrelated_strategy_issue_does_not_poison_selected_strategy():
    rows = shared_close()
    rows.append(execution("d", 4, "SELL", 1, 120, "spec-deployment:9", 1,
                          position_effect="close",
                          entry_order_links=[{"order_id": 999, "quantity": 1}]))
    result = await calendar(rows, strategy_filter="spec-deployment:1")
    assert result["quality"]["status"] == "COMPLETE"
    assert result["stats"]["netPnl"] == 197.5
    all_owners = await calendar(rows)
    assert all_owners["quality"]["status"] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_ambiguous_accounts_still_fail_closed_without_blending():
    rows = shared_close()
    rows[0]["account"] = "OTHER"
    with pytest.raises(HTTPException) as raised:
        await calendar(rows)
    assert raised.value.status_code == 409
    assert raised.value.detail == "AMBIGUOUS_ACCOUNT_SCOPE"


@pytest.mark.asyncio
async def test_duplicate_execution_delivery_and_ordering_do_not_change_totals():
    rows = shared_close()
    ordinary = await calendar(rows)
    duplicated = await calendar([rows[2], rows[0], rows[1], *deepcopy(rows)])
    assert duplicated["quality"]["status"] == "COMPLETE"
    assert duplicated["ledgerRevision"] == ordinary["ledgerRevision"]
    assert duplicated["stats"] == ordinary["stats"]


@pytest.mark.asyncio
async def test_new_york_month_boundary_retains_prior_entry():
    rows = [
        execution("a", 1, "BUY", 1, 100, "MANUAL", 1,
                  order_source="manual"),
        execution("b", 2, "SELL", 1, 110, "MANUAL", 1,
                  order_source="manual", position_effect="close",
                  entry_order_links=[{"order_id": 1, "quantity": 1}]),
    ]
    rows[0]["fill_time"] = "2026-10-01T03:59:59Z"
    rows[1]["fill_time"] = "2026-10-01T04:00:00Z"
    result = await calendar(rows)
    assert result["quality"]["status"] == "COMPLETE"
    assert result["trade_dates"] == ["2026-10-01"]
    assert result["stats"]["netPnl"] == 9
    assert result["stats"]["avgTradePnl"] == 8


@pytest.mark.asyncio
async def test_overview_preserves_quality_while_stripping_trade_payloads():
    repository = FactsRepository([shared_close()[-1]])
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(order_repository=repository)))
    result = await get_pnl_calendar_overview(
        request, start=None, end=None, symbol=None, strategy=None,
        month_anchor=date(2026, 10, 1),
    )
    assert result["quality"]["status"] == "INCOMPLETE"
    assert result["quality"]["issues"]
    assert result["trades"] == []
    assert result["stats"]["netPnl"] is None


@pytest.mark.asyncio
async def test_known_empty_complete_month_remains_a_real_zero():
    result = await calendar([])
    assert result["quality"]["status"] == "COMPLETE"
    assert result["stats"]["netPnl"] == 0
    assert result["month_summary"]["netPnl"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("helper_name", [
    "_fetch_pnl_calendar_calendar",
    "_fetch_pnl_calendar_performance",
    "_fetch_pnl_calendar_daily_chart",
    "_fetch_pnl_calendar_duration_chart",
    "_fetch_pnl_calendar_time_chart",
    "_fetch_pnl_calendar_symbols_chart",
    "_fetch_pnl_calendar_weekly_chart",
])
async def test_narrow_calendar_consumers_do_not_strip_incomplete_outcome(helper_name):
    from src.orders.routes import orders
    with pytest.raises(HTTPException) as raised:
        await getattr(orders, helper_name)(
            FactsRepository([shared_close()[-1]]), start=None, end=None,
            month_anchor=date(2026, 10, 1),
        )
    assert raised.value.status_code == 409
    assert raised.value.detail["code"] == "PERFORMANCE_INCOMPLETE"
    assert raised.value.detail["quality"]["status"] == "INCOMPLETE"
    assert raised.value.detail["quality"]["issues"]


@pytest.mark.asyncio
async def test_trade_detail_never_turns_missing_lots_into_no_trades():
    from src.orders.routes.orders import _fetch_pnl_calendar_trades
    with pytest.raises(HTTPException) as raised:
        await _fetch_pnl_calendar_trades(
            FactsRepository([shared_close()[-1]]),
            trade_date=date(2026, 10, 1), symbol="AAPL",
        )
    assert raised.value.status_code == 409
    assert raised.value.detail["quality"]["status"] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_share_source_preserves_quality_instead_of_reporting_empty_month(monkeypatch):
    from src.server.routes import pnl_shares
    incomplete = await calendar([shared_close()[-1]])

    async def overview(params):
        return incomplete

    async def cloud(*args, **kwargs):
        return SimpleNamespace(json=lambda: {})

    async def equity(*args, **kwargs):
        return {}

    monkeypatch.setattr(pnl_shares, "require_runtime_entitlement", lambda *args, **kwargs: None)
    monkeypatch.setattr(pnl_shares, "_cloud", cloud)
    monkeypatch.setattr(pnl_shares, "_account_equity", equity)
    monkeypatch.setattr(pnl_shares, "_get_orders_client",
                        lambda request: SimpleNamespace(get_pnl_calendar_overview=overview))
    with pytest.raises(HTTPException) as raised:
        await pnl_shares.share_source(SimpleNamespace(), "test-account", user=None)
    assert raised.value.status_code == 409
    assert raised.value.detail["code"] == "PERFORMANCE_INCOMPLETE"
    assert raised.value.detail["quality"] == incomplete["quality"]
