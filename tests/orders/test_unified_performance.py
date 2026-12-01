from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.orders.repository import OrderRepository
from src.orders.performance_service import PerformanceService, PerformanceScopeError
from src.orders.performance_calendar import calendar_snapshot
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_spec_service.reports_api import account_report
from tests.orders.performance_fixtures import FactsRepository, execution, shared_close, performance_client
from src.orders.daily_metrics_cache import BindingVersion, DailyMetricsCache, day_bounds
from src.orders.performance_service import CurrentPerformanceAccountScope


@pytest.mark.asyncio
async def test_four_surfaces_use_same_realized_pnl_ownership_and_revision():
    facts = FactsRepository()
    cards = object.__new__(OrderRepository)
    cards.fetch_all = facts.fetch_all
    async def scope():
        return CurrentPerformanceAccountScope("ib", "paper", "logical", "DU1", 1)
    async def binding():
        return BindingVersion.from_scope(await scope())
    cards.performance_account_scope_provider = scope
    now = datetime(2026, 10, 1, 16, tzinfo=timezone.utc)
    cards.daily_metrics_cache = DailyMetricsCache(cards, binding, clock=lambda: now)
    await cards.daily_metrics_cache.refresh()
    start, end = day_bounds(now)
    daily = await cards.list_spec_deployment_daily_metrics(
        [1, 2],
        start_at=start,
        end_at=end,
    )
    client = performance_client(facts)
    service = StrategySpecService(repository=facts, orders_client=client)
    modal = await service.list_deployment_performance(
        start_time="2026-10-01T04:00:00Z", end_time="2026-10-02T04:00:00Z", scope_kind="package"
    )
    pnl = await calendar_snapshot(
        facts,
        start=date(2026, 10, 1),
        end=date(2026, 10, 1),
        month_anchor=date(2026, 10, 1),
        strategy_filter="spec-deployment:1",
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(strategy_spec_repository=facts, orders_client=client))
    )
    report = await account_report(request, grain="day", anchor_date=date(2026, 10, 1))
    assert [m["daily_pnl"] for m in daily] == [197.5, 96.5]
    assert [m["daily_trades"] for m in daily] == [1, 0]
    assert [m.net_pnl for m in modal.items] == [197.5, 96.5]
    assert pnl["stats"]["netPnl"] == 197.5
    assert pnl["stats"]["totalTrades"] == 1
    assert float(report["metrics"]["netRealizedPnl"]) == 294
    assert [float(m["netRealizedPnl"]) for m in report["strategies"]] == [197.5, 96.5]
    assert (
        daily[0]["ledger_revision"]
        == modal.items[0].ledger_revision
        == pnl["ledgerRevision"]
        == report["ledgerRevision"]
    )
    # All deployment summaries in one response use one fill snapshot.
    assert all(m.ledger_revision == modal.items[0].ledger_revision for m in modal.items)


@pytest.mark.asyncio
async def test_account_report_combines_copilot_plans_with_accounting_scope():
    first, second = "copilot-plan:first", "copilot-plan:second"
    rows = [
        *shared_close(),
        execution("plan1-open", 10, "BUY", 1, 100, first, 1),
        dict(
            execution("plan1-close", 11, "SELL", 1, 110, "MANUAL", 1,
                      entry_order_links=[{"order_id": 10, "quantity": 1}]),
            fill_time="2026-10-01T15:00:00Z",
        ),
        execution("plan2-open", 12, "BUY", 1, 100, second, 1),
        dict(
            execution("plan2-close", 13, "SELL", 1, 95, second, 1,
                      entry_order_links=[{"order_id": 12, "quantity": 1}]),
            fill_time="2026-10-01T15:00:00Z",
        ),
    ]
    facts = FactsRepository(rows)
    client = performance_client(facts)
    try:
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(strategy_spec_repository=facts, orders_client=client))
        )
        report = await account_report(request, grain="day", anchor_date=date(2026, 10, 1))
        empty_period = await account_report(request, grain="day", anchor_date=date(2026, 10, 2))
    finally:
        await client.aclose()

    assert [s["strategyId"] for s in report["strategies"]] == ["package:1", "package:2", "owner:copilot"]
    copilot = report["strategies"][-1]
    assert copilot["name"] == "Copilot"
    assert copilot["packageId"] is None
    assert copilot["versions"] == []
    assert copilot["tradeCount"] == 2
    assert copilot["winRate"] == 0.5
    assert float(copilot["netRealizedPnl"]) == 1
    assert float(report["metrics"]["netRealizedPnl"]) == 295
    assert float(report["reconciliation"]["manualAndUnattributed"]) == 0
    assert empty_period["strategies"] == []


@pytest.mark.asyncio
async def test_missing_fills_and_fees_are_errors_not_zero_totals():
    rows = shared_close()
    rows[0]["execution_commission"] = None
    result = await PerformanceService(FactsRepository(rows)).query()
    assert result["quality"]["status"] == "INCOMPLETE"
    assert result["metrics"]["netRealizedPnl"] is None
    calendar = await calendar_snapshot(
        FactsRepository(rows),
        start=date(2026, 10, 1),
        end=date(2026, 10, 1),
        month_anchor=date(2026, 10, 1),
    )
    assert calendar["quality"]["status"] == "INCOMPLETE"
    assert calendar["quality"]["metricStatus"] == "UNAVAILABLE"
    assert calendar["stats"]["netPnl"] is None
    assert calendar["month_summary"]["netPnl"] is None
    assert calendar["days"] == []
    assert {i["code"] for i in calendar["quality"]["issues"]} == {"PENDING_FEES"}


@pytest.mark.asyncio
async def test_no_implicit_multi_account_aggregate():
    rows = shared_close()
    rows[0]["account"] = "OTHER"
    with pytest.raises(PerformanceScopeError, match="AMBIGUOUS"):
        await PerformanceService(FactsRepository(rows)).query()


@pytest.mark.asyncio
async def test_scope_filters_follow_full_replay_and_do_not_trim_entry_cost():
    rows = shared_close()
    rows[0]["fill_time"] = rows[1]["fill_time"] = "2026-09-30T14:00:00Z"
    result = await PerformanceService(FactsRepository(rows)).query(
        start="2026-10-01T04:00:00Z", owners={"spec-deployment:1"}
    )
    assert float(result["metrics"]["netRealizedPnl"]) == 198.5
    assert result["rounds"][0]["net"] == pytest.approx(197.5)
    assert result["metrics"]["tradeCount"] == 1


@pytest.mark.asyncio
async def test_new_accounting_does_not_read_or_repair_untagged_facts():
    old = dict(shared_close()[0], fill_metadata={}, account=None, execution_price=None)
    repo = FactsRepository([old, *shared_close()])
    result = await PerformanceService(repo).query()
    assert result["metrics"]["netRealizedPnl"] == "294.0"
    assert result["quality"]["status"] == "COMPLETE"
    assert repo.rows[0] == old
    assert all(
        "performanceVersion" in sql and "order_fills f LEFT JOIN orders" in sql
        for sql, _ in repo.calls
    )


def test_new_execution_captures_proven_account_and_contract_without_current_account():
    from algo_trader_broker_sdk.dto import TradeUpdate
    from src.orders.config import OrdersServiceSettings
    from src.orders.service import OrderExecutionService

    service = OrderExecutionService(repository=None, settings=OrdersServiceSettings())
    update = TradeUpdate(
        adapter_id="ib",
        adapter_order_id="1",
        message={
            "execution": {"execId": "new-1", "acctNumber": "DU_NEW", "shares": 2, "price": 100},
            "contract": {"conId": 42, "localSymbol": "AAPL", "currency": "USD"},
        },
    )
    fill = service._extract_execution_fill(update)
    accounting = fill.adapter_metadata["extensions"]["accounting"]
    assert accounting["performanceVersion"] == "fill-lot-performance.v2"
    assert accounting["executionEvidence"] == {
        "sourceExecutionId": "new-1",
        "account": "DU_NEW",
        "contractId": 42,
        "localSymbol": "AAPL",
        "currency": "USD",
    }
    assert service._normalise_commission_value(-0.25, preserve_sign=True) == -0.25


@pytest.mark.asyncio
async def test_new_partial_fill_child_keeps_economic_ownership_and_contract():
    from src.orders.config import OrdersServiceSettings
    from src.orders.models import OrderRecord, OrderFillRecord, PositionEffect
    from src.orders.service import OrderExecutionService

    class Repo:
        async def create(self, child):
            self.child = child
            child.id = 31
            return child

        async def move_fill_to_order(self, *args):
            self.moved = args

    repo = Repo()
    service = OrderExecutionService(repository=repo, settings=OrdersServiceSettings())

    async def refresh(*args, **kwargs):
        pass

    service._refresh_order_metrics = refresh
    parent = OrderRecord(
        id=3,
        quantity=20,
        symbol="AAPL",
        instrument_id="stk:AAPL",
        account="DU1",
        package_id=5,
        package_version_id=9,
        deployment_id=7,
        position_group_id=8,
        position_effect=PositionEffect.CLOSE,
        reduce_only=True,
        metrics_owner_id="spec-deployment:7",
        entry_order_links=[{"order_id": 1, "quantity": 10}],
        contract_fingerprint="conid:42",
    )
    fill = OrderFillRecord(adapter_id="ib", adapter_execution_id="c2", quantity=10, price=120)
    await service._spawn_child_order_from_fill(parent, fill, had_prior_fill=True)
    child = repo.child
    assert (
        child.package_id,
        child.package_version_id,
        child.deployment_id,
        child.position_group_id,
    ) == (5, 9, 7, 8)
    assert child.instrument_id == "stk:AAPL" and child.contract_fingerprint == "conid:42"
    assert (
        child.metrics_owner_id == "spec-deployment:7"
        and child.entry_order_links == parent.entry_order_links
    )
    assert child.position_effect == PositionEffect.CLOSE and child.reduce_only
    parent.raw_payload = {"metadata": {"performanceEntryLinks": [{"order_id": 1, "quantity": 20}]}}
    captured = service._freeze_fill_ownership({}, parent)["extensions"]["accounting"]["ownership"]
    assert captured["entryLinks"] == [{"order_id": 1, "quantity": 20}]
    assert (captured["ownerId"], captured["packageId"], captured["versionId"]) == (
        "spec-deployment:7",
        5,
        9,
    )
