from __future__ import annotations

from decimal import Decimal

import pytest

from src.orders.models import OrderRecord, OrderStatus
from src.orders.repository import OrderRepository


def test_order_record_serializes_and_loads_broker_neutral_decimal_fields() -> None:
    record = OrderRecord(
        adapter_id="ccxt_crypto",
        adapter_order_id="10001",
        instrument_id="crypto-spot:BTC-USDT:OKX",
        asset_class="CRYPTO_SPOT",
        venue="OKX",
        execution_target_id="okx-spot-demo-paper-1",
        broker_order_id="10001",
        quantity_decimal="0.00100000",
        price_decimal="60000.1000",
        symbol="BTC/USDT",
    )

    columns, values = record.to_insert_columns()
    payload = dict(zip(columns, values))
    assert payload["execution_target_id"] == "okx-spot-demo-paper-1"
    assert payload["broker_order_id"] == "10001"
    assert payload["quantity_decimal"] == "0.00100000"

    loaded = OrderRecord.from_row(
        {
            **payload,
            "status": "Submitted",
            "quantity_decimal": Decimal("0.001000000000000000"),
            "price_decimal": Decimal("60000.100000000000000000"),
        }
    )
    assert loaded.quantity_decimal == "0.001"
    assert loaded.price_decimal == "60000.1"


def test_repository_hydrates_broker_neutral_legacy_double_write() -> None:
    order = OrderRecord(
        adapter_id="ibkr_paper",
        adapter_order_id="42",
        adapter_order_ref="perm-7",
        adapter_metadata={
            "schemaVersion": 1,
            "native": {},
            "diagnostics": {},
            "extensions": {
                "brokerV2": {
                    "instrumentId": "future:MNQ:202609:CME",
                    "executionTargetId": "ibkr-paper-1",
                }
            },
        },
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        quantity=2.0,
        limit_price=27123.25,
        status=OrderStatus.SUBMITTED,
    )

    OrderRepository._hydrate_broker_neutral_order(order)

    assert order.instrument_id == "future:MNQ:202609:CME"
    assert order.execution_target_id == "ibkr-paper-1"
    assert order.broker_order_id == "42"
    assert order.broker_permanent_id == "perm-7"
    assert order.asset_class == "FUTURE"
    assert order.venue == "CME"
    assert order.quantity_decimal == "2"
    assert order.price_decimal == "27123.25"
    assert order.broker_native_status == "Submitted"


@pytest.mark.asyncio
async def test_additive_broker_neutral_schema_migration_and_backfill() -> None:
    class RecordingRepository(OrderRepository):
        def __init__(self) -> None:
            super().__init__(session_factory=lambda: None)
            self.available = {
                "id",
                "created_at",
                "adapter_order_id",
                "adapter_order_ref",
                "status",
                "exchange",
                "quantity",
                "price",
                "limit_price",
            }
            self.statements: list[str] = []

        async def _get_available_columns(self) -> set[str]:
            return set(self.available)

        async def execute(self, sql, params=None):
            statement = " ".join(str(sql).split())
            self.statements.append(statement)
            prefix = "ALTER TABLE orders ADD COLUMN "
            if statement.startswith(prefix):
                self.available.add(statement[len(prefix) :].split(" ", 1)[0])
            return None

    repository = RecordingRepository()
    await repository.ensure_broker_neutral_columns()

    expected_columns = {
        "instrument_id",
        "asset_class",
        "venue",
        "execution_target_id",
        "broker_order_id",
        "broker_permanent_id",
        "broker_native_status",
        "quantity_decimal",
        "price_decimal",
    }
    assert expected_columns.issubset(repository.available)
    assert any(
        "uq_orders_execution_target_broker_order" in statement
        for statement in repository.statements
    )
    assert any(
        "SET broker_order_id = adapter_order_id" in statement
        for statement in repository.statements
    )
    assert any(
        "SET quantity_decimal = quantity" in statement
        for statement in repository.statements
    )
