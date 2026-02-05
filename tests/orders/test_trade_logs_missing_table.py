from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.orders.routes.trade_logs import router as trade_logs_router


class MissingTableRepository:
    async def list(self, **_kwargs):  # pragma: no cover - exercised through route
        raise RuntimeError("(1146, \"Table 'algo_trader.trade_logs' doesn't exist\")")


def test_list_trade_logs_returns_empty_when_trade_logs_table_missing():
    app = FastAPI()
    app.include_router(trade_logs_router)
    app.state.trade_log_repository = MissingTableRepository()

    client = TestClient(app)
    response = client.get("/trade_logs?start=2026-02-01&end=2026-02-28&user_id=1")

    assert response.status_code == 200
    assert response.json() == []

