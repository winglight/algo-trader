from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.orders import OrderSide, OrderStatus
from ati_shared_sdk.common.schemas.runtime_objects import OrderIntent
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderType, PositionEffect
from src.orders.service import (
    OrderExecutionError,
    OrderExecutionService,
    OrderSubmission,
)


INSTRUMENT_ID = "crypto-perpetual:BTC-USDT:USDT:OKX"
TARGET_ID = "okx-perpetual-demo-paper-1"
MARKET_TARGET_ID = "okx-perpetual-demo-market-1"
POLICY_ID = "okx-demo-usdt-perpetual-isolated-2x-v1"

MANIFEST = {
    "adapter_id": "ccxt_crypto",
    "environment": "PAPER",
    "capabilities": {
        "asset_classes": ["CRYPTO_SPOT","CRYPTO_PERPETUAL"],
        "order_types": ["MKT","LMT"],
        "time_in_force": ["GTC"],
        "requires_explicit_asset_class": True,
        "native": {
            "paperOnly": True,
            "executionTargets": {
                "CRYPTO_SPOT": "okx-spot-demo-paper-1",
                "CRYPTO_PERPETUAL": TARGET_ID,
            },
            "marketDataTargets": {
                "CRYPTO_SPOT": "okx-spot-demo-market-1",
                "CRYPTO_PERPETUAL": MARKET_TARGET_ID,
            },
            "perpetualPolicy": {
                "positionMode": "ONE_WAY",
                "marginMode": "ISOLATED",
                "fixedLeverage": "2",
            },
        }
    },
}


def _time(offset: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) + offset).isoformat().replace("+00:00", "Z")


class _Client:
    def __init__(self, *, stale: bool = False, timeout: bool = False) -> None:
        self.submitted: list[dict[str, object]] = []
        self.stale = stale
        self.timeout = timeout

    def manifest(self):
        return MANIFEST

    def connection_state_snapshot(self):
        from types import SimpleNamespace
        return SimpleNamespace(connected=True)

    async def prepare_execution(self, **request):
        assert request["instrument_id"] == INSTRUMENT_ID
        return {"orderType": "LMT", "limitPrice": "60000", "timeInForce": "GTC"}

    async def prepare_perpetual_order(self, payload):
        from types import SimpleNamespace
        from src.broker_runner.perpetual_admission import prepare_perpetual_order
        request = SimpleNamespace(instrument_id=payload['instrumentId'], quantity_decimal=payload['quantityDecimal'],
            side=payload['side'], reduce_only=payload['reduceOnly'])
        return await prepare_perpetual_order(self, request, TARGET_ID)

    async def market_metadata_v2(self, execution_target_id=None):
        assert execution_target_id == TARGET_ID
        if self.timeout:
            raise TimeoutError
        return [
            {
                "schemaVersion": "instrument.v1",
                "instrumentId": INSTRUMENT_ID,
                "assetClass": "CRYPTO_PERPETUAL",
                "displaySymbol": "BTC/USDT:USDT",
                "rootSymbol": "BTC",
                "contractSymbol": None,
                "rollPolicyId": None,
                "venue": "OKX",
                "baseCurrency": "BTC",
                "quoteCurrency": "USDT",
                "settlementCurrency": "USDT",
                "underlyingInstrumentId": None,
                "expiry": None,
                "strike": None,
                "optionRight": None,
                "optionStyle": None,
                "perpetualContractKind": "LINEAR",
                "contractMultiplier": "0.001",
                "tickSize": "0.1",
                "quantityStep": "0.01",
                "minimumQuantity": "1",
                "minimumNotional": None,
                "tradingCalendarId": "CRYPTO_24X7",
                "valuationPolicyId": "crypto.perpetual.linear.usdt.v1",
                "metadataVersion": 1,
                "metadataHash": "a" * 64,
            }
        ]

    async def market_data_objects_v1(self, market_data_target_id=None):
        assert market_data_target_id == MARKET_TARGET_ID
        available = _time(timedelta(minutes=-2) if self.stale else timedelta())
        common = {
            "schemaVersion": "market-data-object-envelope.v1",
            "instrumentId": INSTRUMENT_ID,
            "relatedInstrumentId": None,
            "marketDataTargetId": MARKET_TARGET_ID,
            "source": "OKX",
            "metadataHash": "a" * 64,
            "eventTime": available,
            "availableAt": available,
            "observedAt": available,
        }
        return [
            {
                **common,
                "objectType": "mark",
                "objectSchemaVersion": "market-data.mark.v1",
                "sequence": 1,
                "payload": {"markPriceDecimal": "60000"},
            },
            {
                **common,
                "objectType": "index",
                "objectSchemaVersion": "market-data.index.v1",
                "sequence": 2,
                "payload": {"indexPriceDecimal": "59990"},
            },
            {
                **common,
                "objectType": "funding",
                "objectSchemaVersion": "market-data.funding.v1",
                "sequence": 3,
                "payload": {
                    "fundingRateDecimal": "0.0001",
                    "nextFundingTime": _time(timedelta(hours=8)),
                },
            },
        ]

    async def position_risk_v1(self, execution_target_id=None):
        assert execution_target_id == TARGET_ID
        return []

    async def funding_ledger_v1(self, execution_target_id=None):
        assert execution_target_id == TARGET_ID
        return []

    async def reconcile_v2(self, execution_target_id=None):
        pytest.fail("Perpetual admission must use the retained position-risk view")

    async def place_order_v2(self, payload, *, execution_purpose=None):
        self.submitted.append(dict(payload))
        return {
            "schemaVersion": "broker-order-update.v2",
            "identity": {
                "schemaVersion": "broker-order-identity.v2",
                "executionTargetId": TARGET_ID,
                "brokerOrderId": "perpetual-order-1",
            },
            "commandId": payload["commandId"],
            "clientOrderId": payload["clientOrderId"],
            "instrumentId": INSTRUMENT_ID,
            "status": "SUBMITTED",
            "cumulativeFilledDecimal": "0",
            "remainingDecimal": payload["quantityDecimal"],
            "averageFillPriceDecimal": None,
            "eventTime": _time(),
            "availableAt": _time(),
        }


class _Repository:
    def __init__(self) -> None:
        self.record: OrderRecord | None = None
        self.funding_entries: list[dict[str, object]] = []

    async def get_by_command_id(self, _command_id):
        return None

    async def create(self, record):
        record.id = 51
        self.record = record
        return record

    async def get_by_id(self, _order_id):
        return self.record

    async def update_fields(self, _order_id, values):
        assert self.record is not None
        for key, value in values.items():
            setattr(self.record, key, value)
        return self.record

    async def get_by_adapter_order_id(self, _adapter_id, _order_id):
        return None

    async def upsert_funding_entry(self, entry):
        self.funding_entries.append(entry)
        return entry

    async def list_open_orders(self):
        return [self.record] if self.record is not None else []


def _submission() -> OrderSubmission:
    return OrderSubmission(
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        quantity=1,
        quantity_decimal="1",
        order_type=OrderType.LIMIT,
        limit_price=60000,
        limit_price_decimal="60000",
        tif="GTC",
        sec_type="CRYPTO_PERPETUAL",
        command_id="command-1",
        client_order_id="client-1",
        execution_policy_id=POLICY_ID,
        reduce_only=False,
        position_effect=PositionEffect.OPEN,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('adapter_id',['ccxt_crypto','fixture-v3'])
async def test_perpetual_submit_is_explicit_risk_gated_and_audited(monkeypatch,adapter_id) -> None:
    repository = _Repository()
    client = _Client()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = {**MANIFEST,'adapter_id':adapter_id}

    async def no_global_risk(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_global_risk)
    result = await service.submit_order(_submission())

    assert client.submitted[0]["instrumentId"] == INSTRUMENT_ID
    assert client.submitted[0]["reduceOnly"] is False
    assert client.submitted[0]["positionEffect"] == "OPEN"
    assert result.asset_class == "CRYPTO_PERPETUAL"
    assert result.adapter_id == adapter_id
    assert result.execution_policy_id == POLICY_ID
    assert result.margin_mode == "ISOLATED"
    assert result.leverage_decimal == "2"
    assert result.quantity_decimal == "1"
    assert service._inflight_submission_ids == set()


@pytest.mark.asyncio
async def test_perpetual_intent_retains_exact_quantity_without_runner_configuration(monkeypatch):
    client = _Client()
    service = OrderExecutionService(
        repository=_Repository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    async def no_global_risk(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_global_risk)
    intent = OrderIntent.model_validate({
        "source": "studio",
        "intentId": "strategy-open",
        "symbol": "BTC/USDT:USDT",
        "side": "buy",
        "orderType": "limit",
        "quantity": 1.23,
        "limitPrice": 60000,
        "ts": _time(),
        "metadata": {"positionGroupId": 7, "currentPosition": 0},
        "cryptoOrder": {
            "instrumentId": INSTRUMENT_ID,
            "assetClass": "CRYPTO_PERPETUAL",
            "quantityUnit": "CONTRACTS",
            "quantityDecimal": "1.2300",
            "limitPriceDecimal": "60000",
            "positionEffect": "OPEN",
        },
    })
    result = await service.submit_order_intent(intent)
    assert client.submitted[0]["quantityDecimal"] == "1.23"
    assert result.quantity_decimal == "1.23"
    assert "executionTargetId" not in client.submitted[0]
    assert "executionPolicyId" not in client.submitted[0]


@pytest.mark.asyncio
async def test_zombie_monitor_does_not_race_an_inflight_perpetual_submit(
    monkeypatch,
) -> None:
    class _DelayedClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def place_order_v2(self, payload, *, execution_purpose=None):
            self.entered.set()
            await self.release.wait()
            return await super().place_order_v2(payload)

    repository = _Repository()
    client = _DelayedClient()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST
    service._zombie_age_threshold = 0

    async def no_global_risk(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_global_risk)
    submit_task = asyncio.create_task(service.submit_order(_submission()))
    await client.entered.wait()
    assert repository.record is not None
    assert repository.record.id in service._inflight_submission_ids

    await service._lifecycle_events.process()
    assert repository.record.status.value != "Inactive"

    client.release.set()
    await submit_task
    assert service._inflight_submission_ids == set()


@pytest.mark.asyncio
async def test_perpetual_stale_market_data_blocks_before_broker(monkeypatch) -> None:
    service = OrderExecutionService(
        repository=_Repository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: _Client(stale=True),  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    async def no_global_risk(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_global_risk)
    result = await service.submit_order(_submission())

    assert result.status.value == "Rejected"
    assert "stale_" in str(result.rejection_reason)


@pytest.mark.asyncio
async def test_perpetual_timeout_records_nonempty_rejection_reason(monkeypatch) -> None:
    repository = _Repository()
    client = _Client(timeout=True)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    async def no_global_risk(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_global_risk)
    result = await service.submit_order(_submission())

    assert result.status.value == "Rejected"
    assert result.rejection_reason == "TimeoutError"
    assert client.submitted == []


@pytest.mark.asyncio
async def test_perpetual_funding_persistence_failure_never_calls_broker(
    monkeypatch,
) -> None:
    class _FundingClient(_Client):
        async def funding_ledger_v1(self, execution_target_id=None):
            assert execution_target_id == TARGET_ID
            now = _time()
            return [
                {
                    "schemaVersion": "funding-ledger-entry.v1",
                    "fundingEntryId": "funding:target:bill-1",
                    "brokerLedgerId": "bill-1",
                    "accountId": "okx-demo-perpetual",
                    "executionTargetId": TARGET_ID,
                    "instrumentId": INSTRUMENT_ID,
                    "positionGroupId": "phase5-paper",
                    "signedContractsDecimal": "10",
                    "markNotionalDecimal": "600",
                    "fundingRateDecimal": "0.0001",
                    "amountDecimal": "-0.06",
                    "currency": "USDT",
                    "source": "BROKER_ACTUAL",
                    "eventTime": now,
                    "availableAt": now,
                    "reconciledAt": now,
                }
            ]

    class _UnavailableRepository(_Repository):
        async def upsert_funding_entry(self, entry):
            raise RuntimeError("funding database unavailable")

    repository = _UnavailableRepository()
    client = _FundingClient()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    async def no_global_risk(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_global_risk)
    result = await service.submit_order(_submission())

    assert result.status.value == "Rejected"
    assert result.rejection_reason == "funding database unavailable"
    assert client.submitted == []


@pytest.mark.asyncio
async def test_perpetual_redis_unavailable_blocks_before_persistence_or_broker() -> None:
    class _UnavailableRedisManager:
        async def get_client(self):
            raise ConnectionError("redis unavailable")

    repository = _Repository()
    client = _Client()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        redis_manager=_UnavailableRedisManager(),  # type: ignore[arg-type]
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.broker.errors import BrokerOrderError
    client.check_trading_gate = AsyncMock(side_effect=BrokerOrderError('Configured global risk state unavailable', code='risk_global_state_unavailable'))
    with pytest.raises(BrokerOrderError, match="Configured global risk state unavailable"):
        await service.submit_order(_submission())

    assert repository.record is None
    assert client.submitted == []


@pytest.mark.asyncio
async def test_perpetual_provenance_mismatch_blocks_before_persistence_or_broker(
    monkeypatch,
) -> None:
    repository = _Repository()
    client = _Client()
    original_market_data = client.market_data_objects_v1

    async def mismatched_market_data(market_data_target_id=None):
        rows = await original_market_data(market_data_target_id)
        rows[0]["metadataHash"] = "b" * 64
        return rows

    client.market_data_objects_v1 = mismatched_market_data
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: client,  # type: ignore[arg-type]
    )
    service._broker_manifest_cache = MANIFEST

    async def no_global_risk(_submission):
        return None

    monkeypatch.setattr(service, "_enforce_global_risk_gate", no_global_risk)
    result = await service.submit_order(_submission())

    assert result.status.value == "Rejected"
    assert client.submitted == []
    assert repository.funding_entries == []


def test_perpetual_rejects_native_params_and_implicit_asset() -> None:
    service = OrderExecutionService(
        repository=_Repository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=_Client,  # type: ignore[arg-type]
    )
    submission = _submission()
    submission.raw_payload = {"tdMode": "cross"}
    with pytest.raises(OrderExecutionError, match="native"):
        service._validate_crypto_perpetual_submission(
            submission, order_type=OrderType.LIMIT, tif="GTC"
        )


@pytest.mark.asyncio
async def test_perpetual_admission_does_not_read_undeclared_funding_history() -> None:
    from copy import deepcopy

    class CallbackOnlyClient(_Client):
        def manifest(self):
            manifest = deepcopy(super().manifest())
            manifest["capabilities"]["native"]["perpetualPolicy"]["fundingLedgerCoverage"] = "unavailable"
            return manifest

        async def funding_ledger_v1(self, execution_target_id=None):
            raise AssertionError("Funding history must not be requested")

    prepared = await CallbackOnlyClient().prepare_perpetual_order({
        "instrumentId": INSTRUMENT_ID, "quantityDecimal": "1",
        "side": "BUY", "reduceOnly": False,
    })

    assert prepared == {"fundingEntries": [], "fundingLedgerCoverage": "unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "quantity", "expected"), [
    ("CANCELLED", "0.4", "Cancelled"),
    ("EXPIRED", "0.4", "Cancelled"),
    ("FILLED", "1", "Filled"),
    ("SUBMITTED", "0", "Submitted"),
])
async def test_perpetual_cancel_projects_only_the_native_terminal_result(status, quantity, expected):
    class CancelClient(_Client):
        async def cancel_order_v2(self, payload):
            return {
                "schemaVersion": "broker-order-update.v2",
                "identity": {
                    "schemaVersion": "broker-order-identity.v2",
                    "executionTargetId": TARGET_ID,
                    "brokerOrderId": "perpetual-order-1",
                },
                "commandId": payload["commandId"],
                "clientOrderId": "client-1",
                "instrumentId": INSTRUMENT_ID,
                "status": status,
                "cumulativeFilledDecimal": quantity,
                "remainingDecimal": "0" if status == "FILLED" else "1",
                "averageFillPriceDecimal": "59800" if quantity != "0" else None,
                "eventTime": _time(),
                "availableAt": _time(),
            }

    class CancelRepo(_Repository):
        async def aggregate_fill_metrics(self, _order_id):
            return None

    repo = CancelRepo()
    record = await repo.create(OrderRecord(
        symbol="BTC/USDT:USDT", side=OrderSide.BUY, status=OrderStatus.SUBMITTED,
        adapter_id="ccxt_crypto", adapter_order_id="perpetual-order-1",
        quantity=1.0, remaining_quantity=1.0, asset_class="CRYPTO_PERPETUAL",
        execution_target_id=TARGET_ID, instrument_id=INSTRUMENT_ID,
    ))
    service = OrderExecutionService(
        repository=repo, settings=OrdersServiceSettings(), ib_client_factory=CancelClient,
    )
    if status == "SUBMITTED":
        with pytest.raises(OrderExecutionError, match="awaits its terminal callback"):
            await service._cancel_record(record)
        assert record.remaining_quantity == 1.0
    else:
        await service._cancel_record(record)
        assert record.remaining_quantity == 0.0
        assert record.filled_quantity == float(quantity)
        assert record.avg_fill_price == 59800
    assert record.status.value == expected
