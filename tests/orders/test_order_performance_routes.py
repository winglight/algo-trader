from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import src.orders.routes.orders as routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.orders.models import OrderRecord
from tests.orders.test_order_performance import fill, snapshot


@pytest.mark.parametrize("path,key", [("/orders", "items"), ("/orders/2", "order")])
def test_actual_order_routes_use_matched_fill_events(path, key, monkeypatch):
    s = snapshot(
        [
            fill(1, "BUY", "OPEN", 100, 100),
            fill(2, "SELL", "CLOSE", 100, 104, minute=1, links=[(1, 100)]),
        ]
    )
    calls = []

    class Service:
        def __init__(self, repo):
            pass

        async def execution_snapshot(self, **kwargs):
            return SimpleNamespace(rows=[])

        async def order_account_scopes(self, **kwargs):
            return {"2": {"TEST"}}

        async def ledger(self, **kwargs):
            calls.append({k: v for k, v in kwargs.items() if k != "_source"})
            return SimpleNamespace(
                account_scope={"accountId": "TEST"}, snapshot=lambda: s
            )

    monkeypatch.setattr("src.orders.order_performance.PerformanceService", Service)
    order = OrderRecord(
        id=2,
        symbol="QQQ",
        adapter_id="test",
        account="TEST",
        pnl=813,
        realized_pnl=813,
        commission=2,
        notes="detail",
    )
    repo = SimpleNamespace(
        list=AsyncMock(return_value=[order]),
        count=AsyncMock(return_value=1),
        get_by_id=AsyncMock(return_value=order),
        fetch_all=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(routes, "_get_repository", lambda request: repo)
    app = FastAPI()
    app.include_router(routes.router)
    response = TestClient(app).get(path)
    assert response.status_code == 200
    data = response.json()[key]
    data = data[0] if key == "items" else data
    assert data["pnl"] == 398 and data["broker_reported_pnl"] == 813
    assert data["broker_reported_realized_pnl"] == 813
    assert data["commission"] == 2 and data["commission_source"] == "broker_reported"
    assert len(calls) == 1 and calls[0]["account"] == "TEST"
