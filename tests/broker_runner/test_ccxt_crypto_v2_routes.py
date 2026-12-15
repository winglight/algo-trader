from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from algo_trader_broker_sdk import (
    AccountSummaryItem,
    BrokerAdapterManifest,
    BrokerCapabilities,
    BrokerConnectionState,
    TradeUpdate,
)
from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings


NOW = "2026-08-09T10:00:00Z"


class FakeV2Adapter:
    adapter_id = "ccxt_crypto"

    def __init__(self) -> None:
        self.order_payload = None
        self.cancel_payload = None
        self.read_targets = {}

    def manifest(self):
        return BrokerAdapterManifest(
            adapter_id=self.adapter_id,
            display_name="OKX Demo Spot + Perpetual (CCXT)",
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
            asset_classes={"CRYPTO_SPOT", "CRYPTO_PERPETUAL"},
            order_types={"MKT", "LMT"},
            time_in_force={"GTC"},
            native={
                "executionTargets": {
                    "CRYPTO_SPOT": "okx-spot-demo-paper-1",
                    "CRYPTO_PERPETUAL": "okx-perpetual-demo-paper-1",
                },
                "marketDataTargets": {
                    "CRYPTO_SPOT": "okx-spot-demo-market-1",
                    "CRYPTO_PERPETUAL": "okx-perpetual-demo-market-1",
                },
            },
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

    def set_reconciliation_handler(self, handler):
        raise AssertionError("Runner must not register broker reconciliation handlers")

    def set_market_data_update_handler(self, handler):
        self.market_data_handler = handler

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

    async def reconcile_v2(self, execution_target_id=None):
        self.read_targets["reconciliation"] = execution_target_id
        return {
            "schemaVersion": "broker-reconciliation.v1",
            "executionTargetId": "okx-spot-demo-paper-1",
            "orderUpdates": [],
            "fills": [],
            "positions": [],
            "balances": [],
        }

    async def market_metadata_v2(self, execution_target_id=None):
        self.read_targets["metadata"] = execution_target_id
        return [{"instrumentId": "crypto-spot:BTC-USDT:OKX", "metadataHash": "abc"}]

    async def market_data_objects_v1(self, market_data_target_id=None):
        self.read_targets["market_data"] = market_data_target_id
        return [
            {
                "schemaVersion": "market-data-object-envelope.v1",
                "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
                "relatedInstrumentId": None,
                "marketDataTargetId": "okx-perpetual-demo-market-1",
                "source": "OKX",
                "metadataHash": "a" * 64,
                "objectType": "mark",
                "objectSchemaVersion": "market-data.mark.v1",
                "sequence": 1,
                "eventTime": NOW,
                "availableAt": NOW,
                "observedAt": NOW,
                "payload": {"markPriceDecimal": "60000"},
            }
        ]

    async def position_risk_v1(self, execution_target_id=None):
        self.read_targets["position_risk"] = execution_target_id
        return [
            {
                "schemaVersion": "perpetual-position-risk.v1",
                "accountId": "okx-demo-perpetual",
                "executionTargetId": "okx-perpetual-demo-paper-1",
                "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
                "positionGroupId": "phase5-paper",
                "signedContractsDecimal": "10",
                "contractMultiplierDecimal": "0.001",
                "baseExposureDecimal": "0.01",
                "markNotionalDecimal": "600",
                "averageEntryPriceDecimal": "55000",
                "markPriceDecimal": "60000",
                "indexPriceDecimal": "59990",
                "leverageDecimal": "2",
                "marginMode": "ISOLATED",
                "positionMode": "ONE_WAY",
                "initialMarginDecimal": "300",
                "maintenanceMarginDecimal": "6",
                "marginRatioDecimal": "0.02",
                "liquidationPriceDecimal": "30000",
                "liquidationDistanceDecimal": "0.5",
                "unrealizedPnlDecimal": "50",
                "settlementCurrency": "USDT",
                "maintenanceTierId": "okx:tier-1",
                "metadataVersion": 1,
                "eventTime": NOW,
                "availableAt": NOW,
                "reconciledAt": NOW,
            }
        ]

    async def funding_ledger_v1(self, execution_target_id=None):
        self.read_targets["funding"] = execution_target_id
        return [
            {
                "schemaVersion": "funding-ledger-entry.v1",
                "fundingEntryId": "funding:target:bill-1",
                "brokerLedgerId": "bill-1",
                "accountId": "okx-demo-perpetual",
                "executionTargetId": "okx-perpetual-demo-paper-1",
                "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
                "positionGroupId": "phase5-paper",
                "signedContractsDecimal": "10",
                "markNotionalDecimal": "600",
                "fundingRateDecimal": "0.0001",
                "amountDecimal": "-0.06",
                "currency": "USDT",
                "source": "BROKER_ACTUAL",
                "eventTime": NOW,
                "availableAt": NOW,
                "reconciledAt": NOW,
            }
        ]

    async def request_open_orders(self):
        return [
            TradeUpdate(
                adapter_id=self.adapter_id,
                adapter_order_id="perpetual-order-1",
                status="Submitted",
                adapter_metadata={
                    "schemaVersion": 1,
                    "native": {"venue": "OKX"},
                    "diagnostics": {},
                    "extensions": {
                        "executionTargetId": "okx-perpetual-demo-paper-1",
                        "assetClass": "CRYPTO_PERPETUAL",
                    },
                },
            )
        ]

    async def get_account_summary(self, account=None):
        return [
            AccountSummaryItem(
                account="okx-demo",
                tag="NetLiquidation",
                value="1000",
                currency="USDT",
            ),
            AccountSummaryItem(
                account="okx-demo-perpetual",
                tag="NetLiquidation",
                value="800",
                currency="USDT",
            ),
        ]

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


def test_v2_business_request_cannot_select_a_native_route_or_require_account_headers(monkeypatch):
    adapter, client = app_client(monkeypatch)
    payload = order_request()
    payload.pop('executionTargetId')
    payload['assetClass'] = 'CRYPTO_SPOT'
    with client:
        response = client.post('/broker/v2/orders', json=payload,
            headers={'X-Expected-Profile-Id':'retired-profile','X-Expected-Account-Id':'retired-account'})
        assert response.status_code == 200, response.text
        assert adapter.order_payload['executionTargetId'] == 'okx-spot-demo-paper-1'
        payload['executionTargetId'] = 'caller-cannot-route-to-another-account'
        assert client.post('/broker/v2/orders', json=payload).status_code == 200
        assert adapter.order_payload['executionTargetId'] == 'okx-spot-demo-paper-1'


def test_live_strategy_runner_rechecks_signed_order_book_and_account_before_write(monkeypatch):
    class Production(FakeV2Adapter):
        def manifest(self):
            return BrokerAdapterManifest(
                adapter_id=self.adapter_id, display_name="OKX Spot (CCXT)", adapter_version="0.1.0",
                protocol_version="1.0", environment="LIVE", entrypoint="test:create", capabilities=self.capabilities(),
            )

        def capabilities(self):
            capabilities = super().capabilities()
            return replace(capabilities, environment="LIVE", native={
                **capabilities.native, "executionTargets": {"CRYPTO_SPOT": "spot-live"},
            })

        async def market_metadata_v2(self, execution_target_id=None):
            assert execution_target_id == "spot-live"
            return [{"instrumentId": "crypto-spot:BTC-USDC:OKX", "nativeInstrumentId": "BTC-USD",
                     "tickSize": "0.1", "lotSize": "0.00000001", "minSize": "0.00001", "metadataHash": "catalog"}]

        async def strategy_market_state_v1(self, target, instrument):
            assert target == "spot-live" and instrument == "crypto-spot:BTC-USDC:OKX"
            return {"accountId": "active-live-cash", "executionTargetId": target, "positionDecimal": "0"}

        async def place_order_v2(self, payload):
            self.order_payload = payload
            result = self._order_update("SUBMITTED")
            return {**result, "instrumentId":payload["instrumentId"],
                    "identity":{**result["identity"], "executionTargetId":payload["executionTargetId"]}}

        async def read_strategy_order(self, target, instrument_id, client_id):
            assert target == "spot-live" and instrument_id == "crypto-spot:BTC-USDC:OKX"
            return [TradeUpdate(self.adapter_id, "10001", client_order_id=client_id, status="Submitted",
                                adapter_metadata={"schemaVersion": 1, "native": {}, "diagnostics": {},
                                                  "extensions": {"executionTargetId": target, "instrumentId": instrument_id}})]

    adapter = Production()
    monkeypatch.setattr("src.broker_runner.application.load_adapter", lambda *_args: adapter)
    settings = BrokerRunnerSettings(profile_registry_enabled=False, adapter_entrypoint="test:create", service_registry_enabled=False)
    market = {
        "schemaVersion": "crypto-market.v1", "marketDataInstrumentId": "crypto_spot.BTC-USDC",
        "nativeInstrumentId": "BTC-USD", "quantityUnit": "BASE", "fixedQuantity": "0.001",
        "instrument": {
            "schemaVersion": "instrument.v1", "instrumentId": "crypto-spot:BTC-USDC:OKX",
            "assetClass": "CRYPTO_SPOT", "displaySymbol": "BTC/USDC", "venue": "OKX",
            "baseCurrency": "BTC", "quoteCurrency": "USDC", "settlementCurrency": "USDC",
            "contractMultiplier": "1", "tickSize": "0.1", "quantityStep": "0.00000001",
            "minimumQuantity": "0.00001", "tradingCalendarId": "CRYPTO_24X7",
            "valuationPolicyId": "spot.cash.v1", "metadataVersion": 1,
        },
    }
    with TestClient(create_app(settings)) as client:
        verified = client.post("/broker/execution/crypto-strategy-market", json=market)
        assert verified.status_code == 200, verified.text
        headers = {"X-Execution-Purpose": "LEDGER_TRADING"}
        body = {**order_request(), "instrumentId": "crypto-spot:BTC-USDC:OKX", "expectedStrategyMarket": market,
                "expectedStrategyState": verified.json()}
        wrong_book = {**body, "expectedStrategyMarket": {**market, "nativeInstrumentId": "BTC-USDC"}}
        wrong_account = {**body, "expectedStrategyState": {**verified.json(), "accountId": "retired"}}
        wrong_lot = {**body, "quantityDecimal": "0.002"}
        for altered in (wrong_book, wrong_account, wrong_lot):
            assert client.post("/broker/v2/orders", json=altered, headers=headers).status_code == 400
            assert adapter.order_payload is None
        recovery = {"market": market, "executionTargetId": "spot-live", "accountId": "active-live-cash",
                    "clientOrderId": "ati123", "brokerOrderId": "10001"}
        route = "/broker/execution/crypto-strategy-order-recovery"
        assert client.post(route, json={**recovery, "accountId": "different"}).status_code == 400
        assert client.post(route, json=recovery).json() == {"observations": 1}
        assert adapter.order_payload is None
        response = client.post("/broker/v2/orders", json=body, headers=headers)
        assert response.status_code == 200, response.text
        assert adapter.order_payload["executionTargetId"] == "spot-live"
        assert "expectedStrategyMarket" not in adapter.order_payload


def test_stock_route_rejects_changed_profile_before_calling_adapter(monkeypatch):
    adapter, client = app_client(monkeypatch)
    adapter.place_stock_order = AsyncMock()
    with client:
        response = client.post('/broker/orders/stock', json={
            'symbol': 'SPY', 'side': 'BUY', 'quantity': 1, 'order_type': 'MKT',
            'adapter_parameters': {'executionContext': {'profileId': 'old-profile', 'accountId': 'account-A'}},
        })
        assert response.status_code == 409
        adapter.place_stock_order.assert_not_called()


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
        reconciled = client.get(
            "/broker/v2/reconciliation",
            params={"executionTargetId": "okx-spot-demo-paper-1"},
        )
        metadata = client.get(
            "/broker/v2/market-metadata",
            params={"executionTargetId": "okx-spot-demo-paper-1"},
        )
        market_data = client.get(
            "/broker/v2/market-data-objects",
            params={"marketDataTargetId": "okx-perpetual-demo-market-1"},
        )
        position_risk = client.get(
            "/broker/v2/position-risk",
            params={"executionTargetId": "okx-perpetual-demo-paper-1"},
        )
        funding = client.get(
            "/broker/v2/funding-ledger",
            params={"executionTargetId": "okx-perpetual-demo-paper-1"},
        )
        open_orders = client.get("/broker/orders/open")
        account_summary = client.get("/broker/account/summary")
        connection = client.get("/broker/connection")

    assert submitted.status_code == 200
    assert submitted.json()["status"] == "SUBMITTED"
    assert adapter.order_payload["quantityDecimal"] == "0.001"
    assert cancelled.json()["status"] == "CANCELLED"
    assert adapter.cancel_payload["brokerOrderId"] == "10001"
    assert reconciled.status_code == 404
    assert metadata.json()[0]["instrumentId"] == "crypto-spot:BTC-USDT:OKX"
    assert market_data.json()[0]["marketDataTargetId"] == "okx-perpetual-demo-market-1"
    assert position_risk.json()[0]["liquidationDistanceDecimal"] == "0.5"
    assert funding.json()[0]["brokerLedgerId"] == "bill-1"
    assert open_orders.json()[0]["executionTargetId"] == "okx-perpetual-demo-paper-1"
    assert {
        item["account"]
        for item in account_summary.json()
        if item["tag"] == "BrokerAdapterId"
    } == {"okx-demo", "okx-demo-perpetual"}
    assert adapter.read_targets == {
        "metadata": "okx-spot-demo-paper-1",
        "market_data": "okx-perpetual-demo-market-1",
        "position_risk": "okx-perpetual-demo-paper-1",
        "funding": "okx-perpetual-demo-paper-1",
    }
    assert connection.json()["diagnostics"]["simulatedTradingHeader"] is True
    assert callable(adapter.market_data_handler)


def test_v2_order_contract_rejects_non_decimal_number(monkeypatch) -> None:
    _adapter, client = app_client(monkeypatch)
    payload = order_request()
    payload["quantityDecimal"] = 0.001
    with client:
        response = client.post("/broker/v2/orders", json=payload)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "broker_v2_contract_invalid"


def test_business_execution_purpose_is_consumed_before_native_adapter_parameters(monkeypatch):
    from algo_trader_broker_sdk import OrderResult
    adapter,client=app_client(monkeypatch)
    adapter.capabilities=lambda:BrokerCapabilities(adapter_name=adapter.adapter_id,environment='PAPER',
        asset_classes={'STK'},order_types={'MKT'},time_in_force={'DAY'})
    adapter.place_stock_order=AsyncMock(return_value=OrderResult(adapter_id=adapter.adapter_id,
        adapter_order_id='native-1',status='Submitted',filled=0,remaining=1,avg_fill_price=None,contract={}))
    with client:
        response=client.post('/broker/orders/stock',json={'symbol':'AAPL','side':'BUY','quantity':1,
            'order_type':'MKT','adapter_parameters':{'executionPurpose':'LEDGER_TRADING'}})
        assert response.status_code==200,response.text
    native=adapter.place_stock_order.await_args.args[0]
    assert native.adapter_parameters=={}
