from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.orders.routes.orders as orders_routes
from src.orders.models import OrderRecord


class _FailingService:
    async def submit_order(self, _submission):  # pragma: no cover - exercised via route
        raise RuntimeError("unexpected submit failure")


class _CaptureRepository:
    def __init__(self) -> None:
        self.created: OrderRecord | None = None

    async def create(self, record: OrderRecord) -> OrderRecord:
        self.created = record
        record.id = 9001
        return record


def test_submit_order_fallback_keeps_source_and_simulation_metadata(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    service = _FailingService()
    repository = _CaptureRepository()

    monkeypatch.setattr(orders_routes, "_get_service", lambda _request: service)
    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)

    client = TestClient(app)
    response = client.post(
        "/orders",
        json={
            "symbol": "MNQ",
            "side": "SELL",
            "quantity": 1,
            "order_type": "MKT",
            "order_source": "risk",
            "strategy": "sim-runner",
            "strategy_name": "Simulation Runner",
            "rule_id": "sim-signal",
            "parent_order_id": "p-1",
            "workflowId": "wf_1",
            "specHash": "hash_1",
            "decision_trace_id": "dt_1",
            "sim_run_id": "sr_1",
            "exec_plan_id": "ep_1",
            "raw_payload": {"sim_run_id": "sr_1", "source": "simulation"},
        },
    )

    assert response.status_code == 201
    payload = response.json()["order"]
    assert payload["id"] == 9001
    assert payload["status"] == "Rejected"
    assert payload["order_source"] == "risk"
    assert payload["strategy"] == "sim-runner"
    assert payload["strategy_name"] == "Simulation Runner"
    assert payload["rule_id"] == "sim-signal"
    assert payload["parent_order_id"] == "p-1"
    assert payload["workflow_id"] == "wf_1"
    assert payload["spec_hash"] == "hash_1"
    assert payload["sim_run_id"] == "sr_1"
    assert payload["decision_trace_id"] == "dt_1"
    assert payload["raw_payload"] == {"sim_run_id": "sr_1", "source": "simulation"}


def test_record_payload_disables_pnl_estimated_flag() -> None:
    record = OrderRecord(
        symbol="MNQ",
        raw_payload={"metadata": {"pnl_estimated": True, "pnl_source": "local_estimate"}},
    )
    payload = orders_routes._record_payload(record)
    assert payload["pnl_estimated"] is False
