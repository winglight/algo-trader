"""SPEC performance shares the Orders-owned PAPER policy with PnL/reports."""
from unittest.mock import AsyncMock
import pytest
from src.strategy_spec_service.service import StrategySpecService
from tests.orders.performance_fixtures import FactsRepository, execution, performance_client


def repository(environment="PAPER", *, missing_fee=False, orphan_only=False):
    rows = [
        execution("a-open", 1, "BUY", 10, 100, "spec-deployment:1", None if missing_fee else 1),
        execution("b-close", 2, "SELL", 10, 120, "spec-deployment:1", 2,
                  entry_order_links=[{"order_id": 1, "quantity": 10}]),
        execution("c-orphan", 3, "SELL", 3, 120, "spec-deployment:1", 1,
                  entry_order_links=[{"order_id": 999, "quantity": 3}]),
    ]
    repo = FactsRepository(rows[-1:] if orphan_only else rows)
    repo.performance_manifest_provider = AsyncMock(return_value={
        "adapter_id": "ib", "profile_id": "ib", "environment": environment,
    })
    return repo


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["package", "deployment"])
async def test_paper_list_detail_summary_reuse_matched_policy(scope):
    repo = repository()
    client = performance_client(repo)
    service = StrategySpecService(repository=repo, orders_client=client)
    try:
        result = await service.list_deployment_performance(scope_kind=scope)
        item = next(i for i in result.items if i.package_id == 1)
        assert item.net_pnl == 197
        assert item.commission == 3
        assert item.trade_count == 1
        assert item.quality["status"] == "PARTIAL"
        assert item.reporting_scope["excludedExecutionCount"] == 1
        assert result.summary.total_net_pnl == 197
        assert result.summary.reporting_scope["policy"] == "paper_matched_only"
        assert result.summary.quality["status"] == "PARTIAL"
        detail = await service.get_deployment_performance(1)
        package = await service.get_package_performance(1)
        summary = await service.get_performance_summary()
        assert detail.net_pnl == package.net_pnl == 197
        assert detail.reporting_scope == package.reporting_scope == item.reporting_scope
        assert summary.total_realized_pnl == 200
        assert summary.reporting_scope["policy"] == "paper_matched_only"
        strict = await client.get_performance_ledger()
        assert strict.snapshot()["metrics"]["netRealizedPnl"] is None
        assert strict.reporting_policy is None
        assert '"reportingScope"' in result.model_dump_json(by_alias=True)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("options,status", [
    ({"environment": "LIVE"}, "INCOMPLETE"),
    ({"environment": "unknown"}, "INCOMPLETE"),
    ({"missing_fee": True}, "INCOMPLETE"),
    ({"orphan_only": True}, "EMPTY"),
])
async def test_unsafe_or_empty_results_never_become_zero(options, status):
    repo = repository(**options)
    client = performance_client(repo)
    service = StrategySpecService(repository=repo, orders_client=client)
    try:
        result = await service.list_deployment_performance(scope_kind="package")
        item = next(i for i in result.items if i.package_id == 1)
        assert item.net_pnl is None
        assert item.quality["status"] == status
        assert result.summary.total_net_pnl is None
        if options.get("environment"):
            assert item.reporting_scope is None
        else:
            assert item.reporting_scope["policy"] == "paper_matched_only"
    finally:
        await client.aclose()
