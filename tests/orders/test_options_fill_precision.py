import asyncio
from decimal import Decimal

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.models import OrderFillRecord, OrderRecord, OrderSource, is_option_journal_order
from src.orders.repository import OrderRepository
from src.orders.config import OrdersServiceSettings
from src.orders.service import OrderExecutionService, OrderExecutionError


def test_exact_nullable_columns_roundtrip_without_changing_legacy_payload():
    legacy = OrderFillRecord(adapter_execution_id="legacy", quantity=2.0, price=1.25)
    assert not any(key.endswith("_decimal") for key in legacy.as_dict())
    row = OrderFillRecord.from_row(dict(id=3, adapter_execution_id="opt:fixture", quantity=None, price=None,
        quantity_decimal=Decimal("2.000000000000"), price_decimal=Decimal("1.123456789012"),
        commission_decimal=None, price_multiplier_decimal=Decimal("100.000000000000")))
    assert row.price_decimal == "1.123456789012" and row.quantity_decimal == "2"
    assert row.quantity is None and row.price is None and row.commission_decimal is None
    assert row.as_dict()["price_decimal"] == "1.123456789012"
    assert "commission_decimal" not in row.as_dict()
    columns, values = row.to_insert_columns()
    assert dict(zip(columns, values))["price_decimal"] == "1.123456789012"


def test_float_is_never_accepted_as_exact_option_storage_evidence():
    with pytest.raises(OptionDomainError):
        OrderFillRecord.from_row({"price_decimal": 1.25})


def test_legacy_mutation_and_float_metrics_cannot_overwrite_or_reassign_option_fill():
    async def scenario():
        repository = OrderRepository(lambda: None)
        with pytest.raises(ValueError, match="exact"):
            await repository.insert_fill(OrderFillRecord(adapter_execution_id="opt:fixture"))
        with pytest.raises(ValueError, match="overwritten"):
            await repository.update_fill_fields("alpaca_paper", "opt:fixture", commission=1.23)
        with pytest.raises(ValueError, match="immutable"):
            await repository.move_fill_to_order("alpaca_paper", "opt:fixture", 99)
        async def fetch(*args): return [{"adapter_execution_id": "opt:fixture", "quantity_decimal": Decimal("2")}]
        repository.fetch_all = fetch
        assert await repository.aggregate_fill_metrics(99) is None
    asyncio.run(scenario())


@pytest.mark.parametrize("marker", ["source", "journal-metadata"])
def test_journal_leg_cannot_enter_legacy_cancel_modify_fill_or_symbol_matching(marker):
    async def scenario():
        order = OrderRecord(id=19, symbol="SPY", adapter_id="alpaca_paper")
        if marker == "source":
            order.order_source = OrderSource.OPTIONS
        else:
            order.adapter_metadata["extensions"]["options_v9"] = {"journal_version": 1, "order_group_id": "group"}
        repository = SimpleNamespace(get_by_identifiers=AsyncMock(return_value=order))
        service = OrderExecutionService(repository, OrdersServiceSettings())
        for operation in (lambda: service._cancel_record(order), lambda: service._apply_trade_update(order, None),
                          lambda: service._record_order_fill(order, None), lambda: service._backfill_existing_fill_metrics_from_update(order, None),
                          lambda: service.modify_stop_order(id=19, stop_price=1)):
            with pytest.raises(OrderExecutionError, match="option order group"):
                await operation()
        assert service._should_skip_context_candidate(order, update=None, context=None, prefer_non_terminal=False)
        assert not is_option_journal_order(OrderRecord(id=20, symbol="SPY", sec_type="OPT"))
    asyncio.run(scenario())
