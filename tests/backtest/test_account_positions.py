from __future__ import annotations

from fastapi.testclient import TestClient

from src.backtest_service.application import create_app


def test_account_positions_and_summary() -> None:
    app = create_app()

    with TestClient(app) as client:
        for side in ("BUY", "SELL"):
            response = client.post(
                "/orders",
                json={
                    "symbol": "MES",
                    "side": side,
                    "quantity": 1,
                    "order_type": "MKT",
                    "sec_type": "FUT",
                },
            )
            assert response.status_code == 201

        positions = client.get("/positions")
        assert positions.status_code == 200
        positions_payload = positions.json()
        assert "positions" in positions_payload

        account_positions = client.get("/account/positions")
        assert account_positions.status_code == 200
        assert account_positions.json()["count"] == positions_payload["count"]

        summary = client.get("/account/summary")
        assert summary.status_code == 200
        summary_payload = summary.json()
        assert "metrics" in summary_payload
        assert "net_liquidation" in summary_payload["metrics"]

        subscribe = client.post("/account/subscribe")
        assert subscribe.status_code == 200
        assert subscribe.json()["status"] == "subscribed"

        unsubscribe = client.post("/account/unsubscribe")
        assert unsubscribe.status_code == 200
        assert unsubscribe.json()["status"] == "unsubscribed"
