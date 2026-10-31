from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.orders import OrderSide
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
