from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.broker.errors import BrokerOrderError
from ati_shared_sdk.common.schemas import OrderIntent
from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionService, OrderSubmission


MANIFEST = {
    "adapter_id": "ccxt_crypto",
    "environment": "PAPER",
    "capabilities": {
        "asset_classes": ["CRYPTO_SPOT"],
        "order_types": ["MKT","LMT"],
        "time_in_force": ["GTC"],
        "requires_explicit_asset_class": True,
        "native": {"executionTargetId": "okx-spot-demo-paper-1"}
    },
}


def update_payload(*, status: str = "SUBMITTED") -> dict[str, object]:
    return {
        "schemaVersion": "broker-order-update.v2",
        "identity": {
            "schemaVersion": "broker-order-identity.v2",
            "executionTargetId": "okx-spot-demo-paper-1",
            "brokerOrderId": "okx-order-1",
        },
        "commandId": "command-1",
        "clientOrderId": "client-1",
        "instrumentId": "crypto-spot:BTC-USDT:OKX",
        "status": status,
        "cumulativeFilledDecimal": "0",
        "remainingDecimal": "0.00005",
        "averageFillPriceDecimal": None,
        "eventTime": "2026-08-12T05:00:00Z",
        "availableAt": "2026-08-12T05:00:01Z",
    }


class _Client:
    def __init__(self) -> None:
        self.submitted: list[dict[str, object]] = []
        self.cancelled: list[dict[str, object]] = []
        self.legacy_calls = 0

    async def place_order_v2(self, payload: dict[str, object], *, execution_purpose=None) -> dict[str, object]:
        self.submitted.append(payload)
        return update_payload()

    async def cancel_order_v2(self, payload: dict[str, object]) -> dict[str, object]:
        self.cancelled.append(payload)
        result = update_payload(status="CANCELLED")
        result["commandId"] = payload["commandId"]
        return result

    async def place_stock_order(self, _request: object) -> None:
        self.legacy_calls += 1
        raise AssertionError("Crypto Spot must not call the legacy stock route")

    async def request_open_orders(self) -> None:
        self.legacy_calls += 1
        raise AssertionError("Crypto Spot cancel must not call legacy open orders")

    async def cancel_order(self, _identifier: object) -> None:
        self.legacy_calls += 1
        raise AssertionError("Crypto Spot must not call legacy cancel")


class _Repository:
    def __init__(self) -> None:
        self.record: OrderRecord | None = None

    async def get_by_command_id(self, _command_id: str) -> None:
        return None

    async def create(self, record: OrderRecord) -> OrderRecord:
        record.id = 41
        self.record = record
        return record

    async def get_by_id(self, _order_id: int) -> OrderRecord | None:
        return self.record

    async def get_by_identifiers(self, **_identifiers: object) -> OrderRecord | None:
        return self.record

    async def update_fields(self, _order_id: int, values: dict[str, object]) -> OrderRecord:
        assert self.record is not None
        for key, value in values.items():
            setattr(self.record, key, value)
        return self.record

    async def get_by_adapter_order_id(self, _adapter_id: str, _order_id: str) -> None:
        return None

    async def aggregate_fill_metrics(self, _order_id: int) -> None:
        return None


@pytest.mark.asyncio
async def test_restart_recovers_retained_crypto_order_only_by_client_id():
    market = {"nativeInstrumentId": "BTC-USD"}
    pending = SimpleNamespace(id=41, adapter_id="ccxt_crypto", client_order_id="ati123",
                              account="cash-account", execution_target_id="spot-live", broker_order_id=None,
                              raw_payload={"metadata": {"cryptoStrategyMarket": market}})
    legacy = SimpleNamespace(**{**vars(pending), "id": 42, "raw_payload": {}})
    in_flight = SimpleNamespace(**{**vars(pending), "id": 43})
    repository = SimpleNamespace(list_open_orders=AsyncMock(return_value=[pending, legacy, in_flight]))
    service = OrderExecutionService(settings=OrdersServiceSettings(), repository=repository)
    service._inflight_submission_ids.add(in_flight.id)
    client = SimpleNamespace(recover_crypto_strategy_order=AsyncMock())
    service._queue_crypto_order_recovery(client)
    await service._crypto_recovery_task
    client.recover_crypto_strategy_order.assert_awaited_once_with({
        "market": market, "executionTargetId": "spot-live", "accountId": "cash-account",
        "clientOrderId": "ati123", "brokerOrderId": None,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["broker_order_outcome_unknown", "order_outcome_unknown"])
async def test_crypto_spot_unknown_ack_keeps_order_pending(monkeypatch, code: str) -> None:
    client = _Client()
    repository = _Repository()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    async def no_risk(_submission: OrderSubmission) -> None:
        return None

    async def lost_ack(payload, *, execution_purpose=None):
        client.submitted.append(payload)
        raise BrokerOrderError("Await the original OKX callback", code=code)

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_risk)
    monkeypatch.setattr(client, "place_order_v2", lost_ack)
    result = await service.submit_order(OrderSubmission(
        symbol="BTC/USDT",
        side=OrderSide.BUY,
        quantity=0.00005,
        order_type=OrderType.LIMIT,
        limit_price=1000,
        tif="GTC",
        sec_type="CRYPTO_SPOT",
        command_id="command-unknown",
        client_order_id="client-unknown",
        position_group_id=7,
    ))
    assert len(client.submitted) == 1
    assert result.status is OrderStatus.PENDING_SUBMIT
    assert result.client_order_id == "client-unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize('adapter_id',['ccxt_crypto','fixture-v3'])
async def test_crypto_spot_submit_uses_v2_and_persists_neutral_identity(
    monkeypatch: pytest.MonkeyPatch,adapter_id,
) -> None:
    repository = _Repository()
    client = _Client()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = {**MANIFEST,'adapter_id':adapter_id}

    async def no_risk(_submission: OrderSubmission) -> None:
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_risk)
    result = await service.submit_order(
        OrderSubmission(
            symbol="BTC/USDT",
            side=OrderSide.BUY,
            quantity=0.00005,
            order_type=OrderType.LIMIT,
            limit_price=1000,
            tif="GTC",
            sec_type="CRYPTO_SPOT",
            command_id="command-1",
            client_order_id="client-1",
            position_group_id=7,
        )
    )

    assert client.legacy_calls == 0
    assert client.submitted[0]["instrumentId"] == "crypto-spot:BTC-USDT:OKX"
    assert client.submitted[0]["positionEffect"] == "AUTO"
    assert result.adapter_order_id == "okx-order-1"
    assert result.broker_order_id == "okx-order-1"
    assert result.execution_target_id == "okx-spot-demo-paper-1"
    assert result.instrument_id == "crypto-spot:BTC-USDT:OKX"
    assert result.asset_class == "CRYPTO_SPOT"
    assert result.adapter_id == adapter_id
    assert result.sec_type == "CRYPTO"
    assert result.exchange == "OKX"


@pytest.mark.asyncio
async def test_crypto_spot_cancel_uses_v2_identity() -> None:
    repository = _Repository()
    repository.record = OrderRecord(
        id=42,
        adapter_id="ccxt_crypto",
        adapter_order_id="okx-order-1",
        broker_order_id="okx-order-1",
        instrument_id="crypto-spot:BTC-USDT:OKX",
        execution_target_id="okx-spot-demo-paper-1",
        asset_class="CRYPTO_SPOT",
        symbol="BTC/USDT",
        side=OrderSide.BUY,
        quantity=0.00005,
        order_type=OrderType.LIMIT,
        status=OrderStatus.SUBMITTED,
        order_timestamp=datetime.now(timezone.utc),
    )
    client = _Client()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    result = await service.cancel_order(42, reason="gate-d-canary")

    assert client.legacy_calls == 0
    assert client.cancelled[0]["executionTargetId"] == "okx-spot-demo-paper-1"
    assert client.cancelled[0]["brokerOrderId"] == "okx-order-1"
    assert client.cancelled[0]["instrumentId"] == "crypto-spot:BTC-USDT:OKX"
    assert result.status is OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_live_strategy_spot_reserves_exact_post_fee_inventory(monkeypatch) -> None:
    instrument = "crypto-spot:BTC-USDC:OKX"
    market = {
        "schemaVersion": "crypto-market.v1", "marketDataInstrumentId": "crypto_spot.BTC-USDC",
        "nativeInstrumentId": "BTC-USD", "quantityUnit": "BASE", "fixedQuantity": "0.01234567",
        "instrument": {
            "schemaVersion": "instrument.v1", "instrumentId": instrument, "assetClass": "CRYPTO_SPOT",
            "displaySymbol": "BTC/USDC", "venue": "OKX", "baseCurrency": "BTC",
            "quoteCurrency": "USDC", "settlementCurrency": "USDC", "contractMultiplier": "1",
            "tickSize": "0.1", "quantityStep": "0.00000001", "minimumQuantity": "0.00001",
            "tradingCalendarId": "CRYPTO_24X7", "valuationPolicyId": "spot.cash.v1", "metadataVersion": 1,
        },
    }

    class Client(_Client):
        position = "0"

        async def crypto_strategy_market(self, expected):
            assert expected["nativeInstrumentId"] == "BTC-USD"
            return {"accountId": "spot-live-account", "executionTargetId": "spot-live-target",
                    "positionDecimal": self.position, "availableBaseDecimal": self.position,
                    "availableQuoteDecimal": "1000", "instrumentId": instrument, "metadataHash": "native-v1"}

        async def place_order_v2(self, payload, *, execution_purpose=None):
            assert execution_purpose == "LEDGER_TRADING"
            self.submitted.append(payload)
            return {**update_payload(), "instrumentId": instrument, "commandId": payload["commandId"],
                    "clientOrderId": payload["clientOrderId"], "remainingDecimal": payload["quantityDecimal"],
                    "identity": {"schemaVersion": "broker-order-identity.v2", "executionTargetId": "spot-live-target",
                                 "brokerOrderId": str(len(self.submitted))}}

    class Repository(_Repository):
        async def list_close_admission_orders(self, **_filters):
            return []

    repository = Repository()
    client = Client()
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings(), ib_client_factory=lambda: client,
                                    market_auto_cancel_delay=0)
    service._broker_manifest_cache = {**MANIFEST, "environment": "LIVE"}
    monkeypatch.setattr(service, "_market_auto_cancel_delay", 0.0)

    async def allow(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", allow)
    timestamp = datetime.now(timezone.utc).isoformat()

    def intent(effect, quantity):
        return OrderIntent(
            intentId=f"order-{effect}-{quantity}", symbol="BTC/USDC", side="buy" if effect == "OPEN" else "sell",
            quantity=float(quantity), orderType="market", ts=timestamp, source="studio",
            trace={"workflowId": "btc-study", "strategyId": "btc-study"},
            metadata={"deploymentId": 7, "positionGroupId": 9, "specHash": "frozen-spec",
                      "metricsOwnerId": "spec-deployment:7", "clientOrderId": f"native-{effect}-{quantity}"},
            cryptoOrder={"instrumentId": instrument, "assetClass": "CRYPTO_SPOT", "quantityUnit": "BASE",
                         "quantityDecimal": quantity, "positionEffect": effect, "market": market},
        )

    opened = await service.submit_order_intent(intent("OPEN", "0.01234567"))
    assert opened.status is OrderStatus.SUBMITTED
    assert opened.account == "spot-live-account"
    assert client.submitted[0]["expectedStrategyState"]["positionDecimal"] == "0"
    assert client.submitted[0]["quantityDecimal"] == "0.01234567"
    client.position = "0.01234444"
    facts = [{
        "order_id": opened.id, "fill_time": timestamp, "adapter_id": "ccxt_crypto", "adapter_execution_id": "fill-1",
        "instrument_id": instrument, "account": "spot-live-account", "symbol": "BTC/USDC", "side": "BUY",
        "sec_type": "CRYPTO", "position_effect": "OPEN", "currency": "USDC", "price_multiplier": "1",
        "workflow_id": "btc-study", "spec_hash": "frozen-spec", "deployment_id": 7,
        "metrics_owner_id": "spec-deployment:7", "quantity": "0.01234567", "price": "60000",
        "adapter_metadata": {"native": {"fillQuantityDecimal": "0.01234567",
            "fee": {"amount": "0.00000123", "currency": "BTC"}}},
    }]

    async def replay(_self, **_scope):
        return PerformanceLedger(facts)

    monkeypatch.setattr("src.orders.performance_service.PerformanceService.ledger", replay)
    rejected = await service.submit_order_intent(intent("CLOSE", "0.01234567"))
    assert rejected.status is OrderStatus.REJECTED
    assert len(client.submitted) == 1
    closed = await service.submit_order_intent(intent("CLOSE", "0.01234444"))
    assert closed.status is OrderStatus.SUBMITTED
    assert client.submitted[1]["reduceOnly"] is False
    assert client.submitted[1]["quantityDecimal"] == "0.01234444"
    assert closed.entry_order_links[0]["quantity"] == "0.01234444"
