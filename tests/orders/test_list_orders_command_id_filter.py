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
    assert "command_id" not in response.json()["items"][0]


def test_list_orders_accepts_order_runner_tracking_filters(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    repository = _CaptureRepository()
    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)

    client = TestClient(app)
    response = client.get(
        "/orders",
        params={
            "exec_plan_id": "exec-plan-1",
            "position_group_id": 23,
            "order_spec_id": "order.mnq.exit.v1",
        },
    )

    assert response.status_code == 200
    assert repository.last_query is not None
    assert repository.last_query.exec_plan_id == "exec-plan-1"
    assert repository.last_query.position_group_id == 23
    assert repository.last_query.order_spec_id == "order.mnq.exit.v1"


def test_list_orders_omits_raw_payload(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    class _RepositoryWithRawPayload(_CaptureRepository):
        async def list(self, query: OrderQuery):
            self.last_query = query
            return [
                OrderRecord(
                    adapter_id="ibkr_paper",
                    id=12,
                    command_id=query.command_id,
                    symbol="MNQ",
                    raw_payload={
                        "metadata": {
                            "large_blob": "x" * 10_000,
                            "execution_kind": "exit",
                        },
                        "intent_id": "intent-1",
                    },
                )
            ]

    repository = _RepositoryWithRawPayload()
    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)

    client = TestClient(app)
    response = client.get("/orders", params={"command_id": "req-submit-2"})

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert "raw_payload" not in item
    assert item["execution_kind"] == "exit"
    assert "intent_id" not in item


def test_list_orders_omits_large_notes(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    class _RepositoryWithLargeNotes(_CaptureRepository):
        async def list(self, query: OrderQuery):
            self.last_query = query
            return [
                OrderRecord(
                    adapter_id="ibkr_paper",
                    id=13,
                    symbol="MNQ",
                    notes="strategy_entry | " + ("x" * 1000),
                )
            ]

    repository = _RepositoryWithLargeNotes()
    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)

    client = TestClient(app)
    response = client.get("/orders")

    assert response.status_code == 200
    assert "notes" not in response.json()["items"][0]


def test_list_orders_removes_embedded_exit_config_from_notes(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    class _RepositoryWithExitConfigNotes(_CaptureRepository):
        async def list(self, query: OrderQuery):
            self.last_query = query
            return [
                OrderRecord(
                    adapter_id="ibkr_paper",
                    id=14,
                    symbol="MNQ",
                    notes='Exit Rule: Trail Atr | exit_config: {"template_id": "1388"} | strategy_exit_take_profit',
                )
            ]

    repository = _RepositoryWithExitConfigNotes()
    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)

    client = TestClient(app)
    response = client.get("/orders")

    assert response.status_code == 200
    assert "notes" not in response.json()["items"][0]


def test_get_order_returns_detail_payload(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    class _RepositoryWithDetail(_CaptureRepository):
        async def get_by_id(self, order_id: int):
            return OrderRecord(
                adapter_id="ibkr_paper",
                id=order_id,
                symbol="MNQ",
                notes="detail notes",
                raw_payload={"metadata": {"large_blob": "x" * 10_000}},
                decision_trace_id="trace-1",
            )

    repository = _RepositoryWithDetail()
    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)

    client = TestClient(app)
    response = client.get("/orders/15")

    assert response.status_code == 200
    item = response.json()["order"]
    assert item["notes"] == "detail notes"
    assert item["raw_payload"]["metadata"]["large_blob"].startswith("xxx")
    assert item["decision_trace_id"] == "trace-1"
