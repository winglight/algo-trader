from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from src.broker_runner.application import create_app
from src.common.broker.client import BrokerRunnerClient
from src.common.broker.errors import BrokerCapabilityError


def test_broker_runner_sim_capabilities_exclude_dom() -> None:
    with TestClient(create_app()) as client:
        payload = client.get("/broker/capabilities").json()

    assert payload["adapter_name"] == "sim"
    assert "dom" not in payload["market_data_streams"]
    assert "historical_bars" in payload["market_data_streams"]


def test_broker_runner_dom_returns_explicit_capability_error() -> None:
    with TestClient(create_app()) as client:
        response = client.post("/broker/streams/dom", json={"contract": {"symbol": "AAPL"}})

    assert response.status_code == 409
    assert response.json()["code"] == "dom_not_supported"


def test_client_preserves_dom_capability_error_code() -> None:
    response = httpx.Response(
        409,
        json={
            "code": "dom_not_supported",
            "message": "DOM strategies are deprecated and incompatible with broker runner v1",
            "details": {},
        },
    )

    with pytest.raises(BrokerCapabilityError) as exc_info:
        BrokerRunnerClient._handle_response(response)

    assert exc_info.value.code == "dom_not_supported"


def test_sim_historical_bars_are_valid_ohlcv() -> None:
    with TestClient(create_app()) as client:
        bars = client.post(
            "/broker/market/historical-bars",
            json={"contract": {"symbol": "AAPL"}, "duration": "1 D", "bar_size": "1 min"},
        ).json()

    assert len(bars) == 390
    for bar in bars:
        assert bar["low"] <= min(bar["open"], bar["close"])
        assert bar["high"] >= max(bar["open"], bar["close"])
        assert bar["volume"] > 0


def test_sim_market_order_fills_and_creates_position() -> None:
    with TestClient(create_app()) as client:
        order = client.post(
            "/broker/orders/stock",
            json={"symbol": "AAPL", "side": "BUY", "quantity": 2, "order_type": "MKT"},
        ).json()
        positions = client.get("/broker/account/positions").json()

    assert order["status"] == "Filled"
    assert order["filled"] == 2
    assert any(item["symbol"] == "AAPL" and item["position"] == 2 for item in positions)
