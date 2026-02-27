from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from src.audit_service import api as audit_api
from src.audit_service.application import create_app


def _event(event_id: str, *, stage: str, service: str, route: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "http.request.completed",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": service,
        "stage": stage,
        "level": "info",
        "params": {
            "method": "GET",
            "route": route,
            "status_code": 200,
        },
    }


def test_funnel_explain_includes_route_and_fanout(monkeypatch) -> None:
    monkeypatch.setenv("API_SERVICE_URL", "http://backend:8000")
    app = create_app()

    def _fake_fetch(url: str, timeout_seconds: float) -> dict[str, object]:
        assert timeout_seconds > 0
        if url.endswith("/strategies"):
            return {
                "strategies": [
                    {"id": 1, "name": "s1", "primary_symbol": "MNQ", "secondary_symbol": "NVDA"},
                    {"id": 2, "name": "s2", "primary_symbol": "MNQ", "secondary_symbol": "AAPL"},
                ]
            }
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(audit_api, "_fetch_json", _fake_fetch)

    payload = {
        "events": [
            _event("e1", stage="market_data", service="market_data", route="/market/subscription"),
            _event("e2", stage="market_data", service="market_data", route="/market/subscription"),
            _event("e3", stage="strategy", service="api", route="/strategies"),
            _event("e4", stage="strategy", service="api", route="/strategies/1/runtime"),
            _event("e5", stage="strategy", service="api", route="/strategies/1/runtime"),
            _event("e6", stage="strategy", service="api", route="/strategies/2/runtime"),
        ]
    }

    with TestClient(app) as client:
        ingest_response = client.post("/audit/events/ingest", json=payload)
        assert ingest_response.status_code == 200

        response = client.get("/audit/funnel/explain")
        assert response.status_code == 200
        body = response.json()

        assert body["strategy_total"] == 4
        assert body["market_data_total"] == 2
        assert body["strategy_vs_market_ratio"] == 2.0
        assert body["strategy_unique_routes"] == 3
        assert body["market_data_unique_routes"] == 1

        strategy_top = body["strategy_top_routes"]
        assert strategy_top[0]["route"] == "/strategies/1/runtime"
        assert strategy_top[0]["total"] == 2

        fanout = body["subscription_fanout"]
        assert fanout["available"] is True
        assert fanout["strategy_count"] == 2
        assert fanout["unique_symbol_count"] == 3
        assert fanout["subscription_links"] == 4
        assert fanout["avg_strategies_per_symbol"] > 1.0
        assert fanout["max_symbol"] == "MNQ"
        assert fanout["max_symbol_strategies"] == 2
