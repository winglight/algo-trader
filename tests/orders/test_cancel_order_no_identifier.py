from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.orders.routes.orders as orders_routes
from src.orders.service import OrderExecutionError


class DummyService:
    def __init__(self) -> None:
        self.last_wait_for_identifier: bool | None = None

    async def cancel_order(
        self,
        order_id: int,
        *,
        reason: str | None = None,
        wait_for_identifier: bool = True,
    ) -> None:
        self.last_wait_for_identifier = wait_for_identifier
        raise OrderExecutionError("order_outcome_unconfirmed_without_broker_identifier")


def test_cancel_order_default_does_not_wait_identifier(monkeypatch):
    app = FastAPI()
    app.include_router(orders_routes.router)

    dummy_service = DummyService()

    def get_service(_request):
        return dummy_service

    monkeypatch.setattr(orders_routes, "_get_service", get_service)

    client = TestClient(app)
    resp = client.delete("/orders/5337")
    assert resp.status_code == 400
    assert resp.json()["detail"] == "order_outcome_unconfirmed_without_broker_identifier"
    assert dummy_service.last_wait_for_identifier is False

