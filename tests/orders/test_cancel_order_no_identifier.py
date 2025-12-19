from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.orders.routes.orders as orders_routes


class DummyRecord:
    def __init__(self, order_id: int, status: str) -> None:
        self.id = order_id
        self.status = status

    def as_dict(self) -> dict[str, object]:
        return {"id": self.id, "status": self.status}


class DummyService:
    def __init__(self) -> None:
        self.last_wait_for_identifier: bool | None = None

    async def cancel_order(
        self,
        order_id: int,
        *,
        reason: str | None = None,
        wait_for_identifier: bool = True,
    ) -> DummyRecord:
        self.last_wait_for_identifier = wait_for_identifier
        return DummyRecord(order_id, "API_CANCELLED")


def test_cancel_order_default_does_not_wait_identifier(monkeypatch):
    app = FastAPI()
    app.include_router(orders_routes.router)

    dummy_service = DummyService()

    def get_service(_request):
        return dummy_service

    monkeypatch.setattr(orders_routes, "_get_service", get_service)

    client = TestClient(app)
    resp = client.delete("/orders/5337")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload.get("order", {}).get("id") == 5337
    assert payload.get("order", {}).get("status") == "API_CANCELLED"
    assert dummy_service.last_wait_for_identifier is False

