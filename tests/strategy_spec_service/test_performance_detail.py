from __future__ import annotations

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.schemas import (
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecDocument,
    StrategySpecMetadata,
    StrategySpecReleaseMetadata,
)
from src.strategy_spec_service.service import StrategySpecService
from tests.orders.performance_fixtures import performance_client
from src.strategy_spec_service.schemas import (
    StrategySpecPositionGroupSummary,
    StrategySpecUpdateCheckRequest,
)


class _PerformanceRepository:
    async def get_deployment(self, deployment_id: int):
        if deployment_id != 7:
            return None
        return {
            "deployment_id": 7,
            "package_id": 3,
            "version_id": 11,
            "package_key": "alpha",
            "package_name": "Alpha Strategy",
            "version_label": "v1",
            "status": "stopped",
        }

    async def get_package(self, package_id: int):
        if package_id != 3:
            return None
        return {
            "id": 3,
            "package_key": "alpha",
            "name": "Alpha Strategy",
        }

    async def list_orders_for_spec(self, **_kwargs):
        return [
            {
                "id": 101,
                "package_version_id": 9,
                "symbol": "MNQ",
                "status": "filled",
                "quantity": 1,
                "filled_quantity": 1,
                "avg_fill_price": 21000,
                "realized_pnl": 125.5,
                "unrealized_pnl": 0.0,
                "commission": 1.25,
                "executed_at": "2026-05-21T10:00:00+00:00",
                "updated_at": "2026-05-21T10:00:00+00:00",
                "created_at": "2026-05-21T10:00:00+00:00",
                "raw_payload": {},
            }
        ]

    async def fetch_all(self, _sql, _params=()):
        from tests.orders.performance_fixtures import execution
        rows=[execution('open',100,'BUY',1,21000,'spec-deployment:7',0),
              execution('close',101,'SELL',1,21125.5,'spec-deployment:7',1.25,
                        entry_order_links=[{'order_id':100,'quantity':1}])]
        for row in rows:
            row.update(package_id=3, package_version_id=9,
                       fill_time='2026-05-20T09:00:00Z' if row['id']==100 else '2026-05-21T10:00:00Z')
        return rows

    async def count_orders_for_spec(self, **_kwargs):
        return 1

    async def list_position_groups(self, **_kwargs):
        return []


class _PaginatedPerformanceRepository(_PerformanceRepository):
    def __init__(self) -> None:
        self._orders = [
            {
                "id": 200 + index,
                "symbol": "MNQ",
                "status": "filled",
                "quantity": 1,
                "filled_quantity": 1,
                "avg_fill_price": 21000,
                "realized_pnl": 1.0,
                "unrealized_pnl": 0.0,
                "commission": 0.0,
                "executed_at": f"2026-05-{(index % 28) + 1:02d}T10:00:00+00:00",
                "updated_at": f"2026-05-{(index % 28) + 1:02d}T10:00:00+00:00",
                "created_at": f"2026-05-{(index % 28) + 1:02d}T10:00:00+00:00",
                "raw_payload": {},
            }
            for index in range(1005)
        ]

    async def list_orders_for_spec(self, **kwargs):
        limit = int(kwargs.get("limit") or len(self._orders))
        offset = int(kwargs.get("offset") or 0)
        return self._orders[offset : offset + limit]

    async def count_orders_for_spec(self, **_kwargs):
        return len(self._orders)


class _PerformanceRepositoryWithPositionGroup(_PerformanceRepository):
    async def list_position_groups(self, **_kwargs):
        return [
            {
                "position_group_id": 41,
                "package_id": 3,
                "version_id": 11,
                "deployment_id": 7,
                "entry_order_id": 101,
                "exit_order_id": None,
                "group_key": "deployment-7:MNQ:long",
                "symbol": "MNQ",
                "status": "open",
                "net_quantity": 1,
                "realized_pnl": 0,
                "unrealized_pnl": 12.5,
                "opened_at": "2026-05-21T10:00:00+00:00",
                "closed_at": None,
                "metadata": {"source": "strategy_spec"},
            }
        ]


class _PerformanceSummaryRepository(_PerformanceRepository):
    async def list_packages(self):
        return [{"id": 3, "package_key": "alpha", "name": "Alpha Strategy"}]

    async def list_deployments(self):
        return [{
            "deployment_id": 7,
            "package_id": 3,
            "version_id": 11,
            "package_key": "alpha",
            "package_name": "Alpha Strategy",
            "version_label": "v1",
            "status": "running",
        }]

    async def list_versions_for_package(self, _package_id: int):
        return [{"id": 11}]

    async def get_package(self, _package_id: int):
        return {"id": 3, "package_key": "alpha", "name": "Alpha Strategy"}

    async def summarize_orders_for_spec(self, **_kwargs):
        return {
            "realized_pnl": 42.5,
            "unrealized_pnl": -2.5,
            "trade_count": 4,
        }

    async def list_position_groups(self, **_kwargs):
        raise AssertionError("summary must not load position-group details")


@pytest.mark.asyncio
async def test_performance_summary_uses_summary_only_queries() -> None:
    repo = _PerformanceSummaryRepository()
    service = StrategySpecService(repository=repo, orders_client=performance_client(repo))  # type: ignore[arg-type]

    async def unexpected_projection(*_args, **_kwargs):
        raise AssertionError("summary GET must not mutate runtime projections")

    service._ensure_runtime_projection = unexpected_projection  # type: ignore[method-assign]
    summary = await service.get_performance_summary()

    assert summary.package_count == 1
    assert summary.version_count == 1
    assert summary.active_deployment_count == 1
    assert summary.total_realized_pnl == 125.5
    assert summary.total_unrealized_pnl is None
    assert summary.total_trade_count == 1


@pytest.mark.asyncio
async def test_get_deployment_performance_omits_infinite_profit_factor() -> None:
    repo = _PerformanceRepository()
    service = StrategySpecService(repository=repo, orders_client=performance_client(repo))

    detail = await service.get_deployment_performance(
        7,
        start_time="2026-05-20T16:00:00.000Z",
        end_time="2026-05-21T12:03:01.810Z",
        orders_page=1,
        orders_page_size=10,
    )

    assert detail.profit_factor is None
    assert detail.realized_pnl == 125.5
    assert detail.recent_orders[0].package_version_id == 9
    assert '"profitFactor":null' in detail.model_dump_json(by_alias=True)


@pytest.mark.asyncio
async def test_get_deployment_performance_keeps_fill_totals_independent_of_display_page():
    repo = _PerformanceRepository()
    service = StrategySpecService(repository=repo, orders_client=performance_client(repo))
    first = await service.get_deployment_performance(7,orders_page=1,orders_page_size=1)
    second = await service.get_deployment_performance(7,orders_page=2,orders_page_size=1)
    assert first.net_pnl == second.net_pnl == 124.25
    assert first.trade_count == second.trade_count == 1
    assert first.orders_total == second.orders_total == 2
    assert first.recent_orders[0].order_id != second.recent_orders[0].order_id


@pytest.mark.asyncio
async def test_get_deployment_performance_ignores_internal_position_group_columns() -> None:
    repo = _PerformanceRepositoryWithPositionGroup()
    service = StrategySpecService(repository=repo, orders_client=performance_client(repo))

    detail = await service.get_deployment_performance(7)

    assert detail.open_position_group_count == 1
    assert detail.closed_position_group_count == 0
    assert detail.position_groups[0].position_group_id == 41
    assert detail.position_groups[0].unrealized_pnl == 12.5
    assert "package_id" not in detail.position_groups[0].model_dump()


def test_position_group_summary_still_rejects_missing_required_fields() -> None:
    with pytest.raises(ValidationError):
        StrategySpecPositionGroupSummary.model_validate(
            {
                "position_group_id": 41,
                "symbol": "MNQ",
                # status is required even though unknown fields are ignored.
                "package_id": 3,
            }
        )


def test_mutation_request_still_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        StrategySpecUpdateCheckRequest.model_validate(
            {"packageIds": [3], "unknownMutationField": True}
        )


@pytest.mark.asyncio
async def test_get_deployment_performance_fills_requested_calendar_days() -> None:
    repo = _PerformanceRepository()
    service = StrategySpecService(repository=repo, orders_client=performance_client(repo))

    detail = await service.get_deployment_performance(
        7,
        start_time="2026-05-20T00:00:00+00:00",
        end_time="2026-05-26T23:59:59+00:00",
        orders_page=1,
        orders_page_size=10,
    )

    assert [item.date for item in detail.by_day] == ['2026-05-20','2026-05-21']
    assert detail.by_day[0].trade_count == 0
    assert detail.by_day[0].net_pnl == 0
    assert detail.by_day[1].trade_count == 1
    assert detail.by_day[1].net_pnl == 124.25


def test_deployment_detail_bundle_omits_internal_package_payload() -> None:
    repo = _PerformanceRepository()
    service = StrategySpecService(repository=repo, orders_client=performance_client(repo))
    bundle = StrategyPackageBundle(
        manifest=StrategyPackageManifest(
            deploymentDefaults={"runtimeProfileKey": "paper"},
            workflowConfig={"large": "x" * 1000},
        ),
        normalizedSpec=StrategySpecDocument(
            metadata=StrategySpecMetadata(
                workflowId="wf-1",
                name="Alpha",
            ),
            stageGraphSpec={
                "nodes": [
                    {
                        "nodeId": f"node-{index}",
                        "type": "signal",
                        "title": f"Node {index}",
                        "config": {"payload": "x" * 1000},
                    }
                    for index in range(20)
                ]
            },
        ),
        compiledSpec={
            "runtimeOverrideDefaults": {"cooldownSeconds": 30},
            "executionPlan": {"large": "x" * 1000},
        },
        uiLayout={
            "deploymentDefaults": {"symbolOverride": "MNQ"},
            "canvas": {"large": "x" * 1000},
        },
        compileDiagnostics={"large": "x" * 1000},
        simulationSummary={"large": "x" * 1000},
        releaseMetadata=StrategySpecReleaseMetadata(
            packageKey="alpha",
            versionLabel="v1",
            specHash="hash-1",
            compilerVersion="test",
            exportedAt="2026-06-08T00:00:00+00:00",
            exportedBy="test",
        ),
        compatibilityReports=[],
    )

    compact = service._build_deployment_detail_bundle(bundle).model_dump(by_alias=True)

    assert compact["manifest"]["deploymentDefaults"] == {"runtimeProfileKey": "paper"}
    assert compact["normalizedSpec"]["metadata"]["workflowId"] == "wf-1"
    assert compact["compiledSpec"] == {"runtimeOverrideDefaults": {"cooldownSeconds": 30}}
    assert compact["uiLayout"] == {"deploymentDefaults": {"symbolOverride": "MNQ"}}
    assert compact["compileDiagnostics"] == {}
    assert compact["simulationSummary"] == {}
    assert compact["compatibilityReports"] == []
    assert "stageGraphSpec" not in compact["normalizedSpec"]
    assert "workflowConfig" not in compact["manifest"]
    assert "executionPlan" not in compact["compiledSpec"]
