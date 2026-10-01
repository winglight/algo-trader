from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from src.orders.performance_attribution import allocate_order, load_entries
from src.orders.repository import OrderRepository
from src.strategy_spec_service.service import StrategySpecService


def _orders():
    entries = [
        {"id": 240, "deployment_id": 1, "metrics_owner_id": "spec-deployment:1", "side": "BUY", "avg_fill_price": 20000, "filled_quantity": 2, "commission": 0.8},
        {"id": 241, "deployment_id": 2, "metrics_owner_id": "spec-deployment:2", "side": "BUY", "avg_fill_price": 20010, "filled_quantity": 2, "commission": 0.8},
    ]
    links = [{"order_id": str(entry["id"]), "strategy_id": entry["metrics_owner_id"], "quantity": 1, "side": "BUY"} for entry in entries]
    closes = [
        {"id": 245, "deployment_id": 1, "side": "SELL", "avg_fill_price": 20150, "filled_quantity": 2, "realized_pnl": 580, "commission": 1.2, "entry_order_links": json.dumps(links)},
        {"id": 248, "deployment_id": 1, "side": "SELL", "avg_fill_price": 20151.25, "filled_quantity": 2, "realized_pnl": 585, "commission": 1.2, "entry_order_links": json.dumps(links)},
    ]
    for row in entries + closes:
        row.update(symbol="MNQ", status="filled", executed_at="2026-10-01T12:00:00Z", quantity=row["filled_quantity"])
    return entries, closes


@pytest.mark.parametrize("side,close_price,expected", [("BUY", 20150, (300, 280)), ("BUY", 19900, (-200, -220)), ("SELL", 19900, (200, 220)), ("SELL", 20150, (-300, -280))])
def test_lot_price_not_profit_ratio_determines_each_owner(side, close_price, expected):
    entries, closes = _orders()
    for entry in entries:
        entry["side"] = side
    close = {**closes[0], "avg_fill_price": close_price}
    by_id = {str(entry["id"]): entry for entry in entries}
    results = [allocate_order(close, {f"spec-deployment:{owner}"}, by_id) for owner in (1, 2)]
    assert [row["realized_pnl"] for row in results] == pytest.approx(expected)
    assert [row["commission"] for row in results] == pytest.approx([0.6, 0.6])
    assert [row["filled_quantity"] for row in results] == [1, 1]
    assert allocate_order(close, {"spec-deployment:99"}, by_id) is None


@pytest.mark.asyncio
async def test_cards_and_modal_use_same_lot_pnl_and_charge_fees_once():
    entries, closes = _orders()
    rows = entries + closes
    repo = object.__new__(OrderRepository)

    async def columns():
        return set().union(*(row.keys() for row in rows)) | {"created_at"}

    async def fetch_all(sql, params):
        if "WHERE id IN" in sql:
            return [row for row in entries if row["id"] in params]
        return rows

    repo._get_available_columns = columns
    repo.fetch_all = fetch_all
    metrics = await repo.list_spec_deployment_daily_metrics(
        [1, 2], start_at=datetime(2026, 10, 1, tzinfo=timezone.utc), end_at=datetime(2026, 10, 2, tzinfo=timezone.utc)
    )
    assert [item["daily_pnl"] for item in metrics] == pytest.approx([600.5, 560.5])
    assert [item["daily_trades"] for item in metrics] == [3, 3]

    class PerformanceRepository:
        async def list_packages(self):
            return [{"id": identifier} for identifier in (1, 2)]

        async def list_deployments(self):
            return [{"deployment_id": identifier, "package_id": identifier, "version_id": identifier, "package_key": str(identifier), "status": "running"} for identifier in (1, 2)]

        async def list_versions_for_package(self, package_id):
            return [{"id": package_id}]

        async def summarize_orders_for_spec(self, **kwargs):
            raise AssertionError("shared close performance must not use raw SQL SUM")

        async def get_package(self, package_id):
            return {"id": package_id, "package_key": str(package_id), "name": str(package_id)}

        async def list_orders_for_spec(self, **kwargs):
            return [row for row in rows if row["deployment_id"] == kwargs["deployment_id"] or row in closes]

        async def fetch_all(self, sql, params):
            return await fetch_all(sql, params)

    service = StrategySpecService(repository=PerformanceRepository())
    details = []
    for identifier in (1, 2):
        details.append(await service._build_performance_detail(
            scope="deployment", deployment={"deployment_id": identifier, "package_id": identifier, "version_id": identifier, "package_key": str(identifier), "status": "running"}, package=None,
            include_position_groups=False, include_recent_orders=False,
        ))
    assert [detail.realized_pnl for detail in details] == pytest.approx([602.5, 562.5])
    assert sum(detail.realized_pnl for detail in details) == pytest.approx(1165)
    summary = await service.get_performance_summary()
    assert summary.total_realized_pnl == pytest.approx(1165)
    assert sum(detail.commission for detail in details) == pytest.approx(4)
    assert [detail.net_pnl for detail in details] == pytest.approx([item["daily_pnl"] for item in metrics])


@pytest.mark.asyncio
async def test_entries_outside_date_scope_are_loaded_by_id():
    entries, closes = _orders()
    calls = []

    async def fetch_all(sql, params):
        calls.append((sql, params))
        return entries

    loaded = await load_entries(fetch_all, closes)
    assert calls[0][1] == (240, 241)
    assert "executed_at" not in calls[0][0]
    assert allocate_order(closes[0], {"spec-deployment:2"}, loaded)["realized_pnl"] == 280


def test_unequal_closed_quantities_split_exit_commission_and_partial_lots():
    entries, closes = _orders()
    links = json.loads(closes[0]["entry_order_links"])
    links[1]["quantity"] = 0.5
    close = {**closes[0], "entry_order_links": links, "filled_quantity": 1.5, "commission": 0.9}
    by_id = {str(entry["id"]): entry for entry in entries}
    first = allocate_order(close, {"spec-deployment:1"}, by_id)
    second = allocate_order(close, {"spec-deployment:2"}, by_id)
    assert first["realized_pnl"] == 300
    assert second["realized_pnl"] == 140
    assert first["commission"] == pytest.approx(0.6)
    assert second["commission"] == pytest.approx(0.3)


def test_missing_execution_price_never_fabricates_proportional_profit():
    _, closes = _orders()
    assert allocate_order(closes[0], {"spec-deployment:1"}, {}) is None


@pytest.mark.asyncio
async def test_shared_close_pushes_daily_metrics_to_every_entry_strategy():
    from src.orders.config import OrdersServiceSettings
    from src.orders.models import OrderRecord
    from src.orders.service import OrderExecutionService

    events = []
    calls = []

    class Repository:
        async def get_spec_deployment_daily_metrics(self, deployment_id, **kwargs):
            calls.append(deployment_id)
            return {"daily_pnl": deployment_id * 100, "daily_trades": 3}

    class Publisher:
        async def publish(self, channel, payload):
            events.append(payload)

    service = OrderExecutionService(repository=Repository(), settings=OrdersServiceSettings())
    service._publisher = Publisher()
    record = OrderRecord(id=245, deployment_id=1, symbol="MNQ", entry_order_links=[
        {"strategy_id": "spec-deployment:1", "quantity": 1},
        {"strategy_id": "spec-deployment:2", "quantity": 1},
        {"strategy_id": "spec-deployment:2", "quantity": 1},
    ])
    await service._publish_spec_daily_metrics(record, datetime(2026, 10, 1, 13, tzinfo=timezone.utc))
    assert calls == [1, 2]
    assert [event["deploymentId"] for event in events] == [1, 2]
    assert [event["dailyPnl"] for event in events] == [100, 200]
