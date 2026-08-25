from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.orders.routes.orders as orders_routes
from src.orders.models import OrderRecord, PositionEffect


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


def test_submit_order_unexpected_failure_does_not_persist_fallback_record(monkeypatch) -> None:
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

    assert response.status_code == 500
    assert repository.created is None


def test_record_payload_disables_pnl_estimated_flag() -> None:
    record = OrderRecord(
        adapter_id="ibkr_paper",
        symbol="MNQ",
        raw_payload={"metadata": {"pnl_estimated": True, "pnl_source": "local_estimate"}},
    )
    payload = orders_routes._record_payload(record)
    assert payload["pnl_estimated"] is False


def test_record_payload_prefers_declared_open_over_stale_close_attribution() -> None:
    record = OrderRecord(
        adapter_id="ibkr_paper",
        symbol="MNQ",
        position_effect=PositionEffect.CLOSE,
        position_side="Short",
        raw_payload={
            "position_effect": "OPEN",
            "intent_type": "ENTRY",
            "metadata": {"positionEffect": "OPEN", "intentType": "ENTRY"},
        },
    )

    payload = orders_routes._record_payload(record)

    assert payload["position_effect"] == "OPEN"
    assert "exit_reason_semantic" not in payload
