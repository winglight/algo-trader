from __future__ import annotations

import pytest

from src.strategy_spec_service.service import StrategySpecService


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


@pytest.mark.asyncio
async def test_get_deployment_performance_omits_infinite_profit_factor() -> None:
    service = StrategySpecService(repository=_PerformanceRepository())

    detail = await service.get_deployment_performance(
        7,
        start_time="2026-05-20T16:00:00.000Z",
        end_time="2026-05-21T12:03:01.810Z",
        orders_page=1,
        orders_page_size=10,
    )

    assert detail.profit_factor is None
    assert detail.realized_pnl == 125.5
    assert '"profitFactor":null' in detail.model_dump_json(by_alias=True)


@pytest.mark.asyncio
async def test_get_deployment_performance_aggregates_all_order_pages() -> None:
    service = StrategySpecService(repository=_PaginatedPerformanceRepository())

    detail = await service.get_deployment_performance(7, orders_page=1, orders_page_size=20)

    assert detail.realized_pnl == 1005.0
    assert detail.trade_count == 1005
    assert detail.orders_total == 1005


@pytest.mark.asyncio
async def test_get_deployment_performance_fills_requested_calendar_days() -> None:
    service = StrategySpecService(repository=_PerformanceRepository())

    detail = await service.get_deployment_performance(
        7,
        start_time="2026-05-20T00:00:00+00:00",
        end_time="2026-05-26T23:59:59+00:00",
        orders_page=1,
        orders_page_size=10,
    )

    assert [item.date for item in detail.by_day] == [
        "2026-05-20",
        "2026-05-21",
        "2026-05-22",
        "2026-05-23",
        "2026-05-24",
        "2026-05-25",
        "2026-05-26",
    ]
    assert detail.by_day[0].trade_count == 0
    assert detail.by_day[0].net_pnl == 0.0
    assert detail.by_day[1].trade_count == 1
    assert detail.by_day[1].net_pnl == 124.25
