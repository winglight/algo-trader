from __future__ import annotations

from fastapi.testclient import TestClient

from src.backtest_service.application import create_app


def test_order_submission_and_sync() -> None:
    app = create_app()

    with TestClient(app) as client:
        submit = client.post(
            "/orders",
            json={
                "symbol": "MNQ",
                "side": "BUY",
                "quantity": 2,
                "order_type": "MKT",
                "sec_type": "FUT",
                "strategy": "pair",
            },
        )
        assert submit.status_code == 201
        payload = submit.json()
        assert payload["order"]["status"] == "Filled"
        assert payload["order"]["filled_quantity"] == 2

        listed = client.get("/orders", params={"page": 1, "page_size": 20})
        assert listed.status_code == 200
        listed_payload = listed.json()
        assert listed_payload["total"] >= 1

        synced = client.post("/orders/sync")
        assert synced.status_code == 200
        assert synced.json()["accepted"] is True
