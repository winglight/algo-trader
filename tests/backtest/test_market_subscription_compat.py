from __future__ import annotations

from fastapi.testclient import TestClient

from src.backtest_service.application import create_app


def test_market_subscription_compat_endpoints() -> None:
    app = create_app()

    with TestClient(app) as client:
        start = client.post(
            "/market/subscription/start",
            json={
                "source": "strategy",
                "owner_id": "pair-mnq-nvda",
                "symbol": "MNQ",
                "sec_type": "FUT",
                "enable_dom": True,
                "enable_ticker": True,
                "enable_bars": True,
            },
        )
        assert start.status_code == 200
        payload = start.json()
        assert payload["subscription_id"]
        subscription_id = payload["subscription_id"]

        listed = client.get("/market/subscription")
        assert listed.status_code == 200
        assert any(item["subscription_id"] == subscription_id for item in listed.json())

        latest_bar = client.get("/market/bar/latest", params={"subscription_id": subscription_id})
        assert latest_bar.status_code == 200
        bar_payload = latest_bar.json()
        assert bar_payload["subscription_id"] == subscription_id
        assert bar_payload["symbol"] == "MNQ"

        latest_dom = client.get("/market/dom/latest", params={"subscription_id": subscription_id})
        assert latest_dom.status_code == 200
        assert latest_dom.json()["depth"] >= 1

        latest_ticker = client.get("/market/ticker/latest", params={"subscription_id": subscription_id})
        assert latest_ticker.status_code == 200
        assert latest_ticker.json()["last"] is not None

        stopped = client.post(
            "/market/subscription/stop",
            json={
                "subscription_id": subscription_id,
                "symbol": "MNQ",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_bars": False,
            },
        )
        assert stopped.status_code == 200
        stop_payload = stopped.json()
        assert stop_payload["subscription_id"] == subscription_id
        assert stop_payload["enable_dom"] is False
        assert stop_payload["enable_ticker"] is False
        assert stop_payload["enable_bars"] is False
