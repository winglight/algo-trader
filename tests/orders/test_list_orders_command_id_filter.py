from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.orders.routes.orders as orders_routes
from src.orders.models import OrderQuery, OrderRecord


class _CaptureRepository:
    def __init__(self) -> None:
        self.last_query: OrderQuery | None = None

    async def list(self, query: OrderQuery):
        self.last_query = query
        return [OrderRecord(id=11, command_id=query.command_id, symbol="MNQ")]

    async def count(self, query: OrderQuery) -> int:
        self.last_query = query
        return 1


def test_list_orders_accepts_command_id_filter(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    repository = _CaptureRepository()
    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)

    client = TestClient(app)
    response = client.get("/orders", params={"command_id": "req-submit-1"})

    assert response.status_code == 200
    assert repository.last_query is not None
    assert repository.last_query.command_id == "req-submit-1"
    assert response.json()["items"][0]["command_id"] == "req-submit-1"
