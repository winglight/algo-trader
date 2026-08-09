from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient

from algo_trader_broker_sdk import (
    BrokerAdapterManifest,
    BrokerCapabilities,
    BrokerConnectionState,
)
from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings


NOW = "2026-08-09T10:00:00Z"


class FakeV2Adapter:
    adapter_id = "ccxt_crypto"

    def __init__(self) -> None:
        self.order_payload = None
        self.cancel_payload = None

    def manifest(self):
        return BrokerAdapterManifest(
            adapter_id=self.adapter_id,
            display_name="OKX Demo Spot (CCXT)",
            adapter_version="0.1.0",
            protocol_version="1.0",
            environment="PAPER",
            entrypoint="test:create",
            capabilities=self.capabilities(),
        )

    def capabilities(self):
        return BrokerCapabilities(
            adapter_name=self.adapter_id,
            environment="PAPER",
            asset_classes={"CRYPTO_SPOT"},
            order_types={"MKT", "LMT"},
            time_in_force={"GTC"},
        )

    async def start(self):
        return None

    async def close(self):
        return None

    async def connect(self):
        return None

    async def disconnect(self, reason=None):
        return None

    async def reconnect(self, reason=None):
        return None

    def connection_state_snapshot(self):
        return BrokerConnectionState(
            connected=True,
            adapter=self.adapter_id,
            state="trading_ready",
            connected_since=datetime.now(UTC),
        )

    def connection_diagnostics(self):
        return {
            "sandbox": True,
            "live": False,
            "credentials_configured": True,
            "simulatedTradingHeader": True,
        }

    def set_trade_update_handler(self, handler):
        self.trade_handler = handler

    def set_position_update_handler(self, handler):
        self.position_handler = handler

    def set_account_update_handler(self, handler):
        self.account_handler = handler

    def add_connection_listener(self, listener):
        self.listener = listener

    def remove_connection_listener(self, listener):
        return None

    async def place_order_v2(self, payload):
        self.order_payload = payload
        return self._order_update("SUBMITTED")

    async def cancel_order_v2(self, payload):
        self.cancel_payload = payload
        return self._order_update("CANCELLED")

    async def reconcile_v2(self):
        return {
            "schemaVersion": "broker-reconciliation.v1",
            "executionTargetId": "okx-spot-demo-paper-1",
            "orderUpdates": [],
            "fills": [],
            "positions": [],
            "balances": [],
        }

    async def market_metadata_v2(self):
        return [{"instrumentId": "crypto-spot:BTC-USDT:OKX", "metadataHash": "abc"}]

    @staticmethod
    def _order_update(status):
        return {
            "schemaVersion": "broker-order-update.v2",
            "identity": {
                "schemaVersion": "broker-order-identity.v2",
                "executionTargetId": "okx-spot-demo-paper-1",
                "brokerOrderId": "10001",
            },
            "commandId": "command-1",
            "clientOrderId": "client-1",
            "instrumentId": "crypto-spot:BTC-USDT:OKX",
            "status": status,
            "cumulativeFilledDecimal": "0",
            "remainingDecimal": "0.001",
            "averageFillPriceDecimal": None,
            "eventTime": NOW,
            "availableAt": NOW,
        }


def app_client(monkeypatch):
    adapter = FakeV2Adapter()
    monkeypatch.setattr("src.broker_runner.application.load_adapter", lambda *_args: adapter)
    settings = BrokerRunnerSettings(
        profile_registry_enabled=False,
        adapter_entrypoint="test:create",
        service_registry_enabled=False,
    )
    return adapter, TestClient(create_app(settings))


def order_request():
    return {
        "schemaVersion": "broker-order-request.v2",
        "commandId": "command-1",
        "clientOrderId": "client-1",
        "executionTargetId": "okx-spot-demo-paper-1",
        "instrumentId": "crypto-spot:BTC-USDT:OKX",
        "side": "BUY",
        "orderType": "MARKET",
        "quantityDecimal": "0.001",
        "timeInForce": "GTC",
        "reduceOnly": False,
        "positionEffect": "AUTO",
        "positionGroupId": "crypto-canary",
    }


def test_v2_order_cancel_reconciliation_and_diagnostics(monkeypatch) -> None:
    adapter, client = app_client(monkeypatch)
    with client:
        submitted = client.post("/broker/v2/orders", json=order_request())
        cancelled = client.post(
            "/broker/v2/orders/cancel",
            json={
                "commandId": "cancel-command-1",
                "executionTargetId": "okx-spot-demo-paper-1",
                "brokerOrderId": "10001",
                "instrumentId": "crypto-spot:BTC-USDT:OKX",
            },
        )
        reconciled = client.get("/broker/v2/reconciliation")
        metadata = client.get("/broker/v2/market-metadata")
        connection = client.get("/broker/connection")

    assert submitted.status_code == 200
    assert submitted.json()["status"] == "SUBMITTED"
    assert adapter.order_payload["quantityDecimal"] == "0.001"
    assert cancelled.json()["status"] == "CANCELLED"
    assert adapter.cancel_payload["brokerOrderId"] == "10001"
    assert reconciled.json()["executionTargetId"] == "okx-spot-demo-paper-1"
    assert metadata.json()[0]["instrumentId"] == "crypto-spot:BTC-USDT:OKX"
    assert connection.json()["diagnostics"]["simulatedTradingHeader"] is True


def test_v2_order_contract_rejects_non_decimal_number(monkeypatch) -> None:
    _adapter, client = app_client(monkeypatch)
    payload = order_request()
    payload["quantityDecimal"] = 0.001
    with client:
        response = client.post("/broker/v2/orders", json=payload)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "broker_v2_contract_invalid"
