"""Order 422: stale legacy inventory must not replace the current opening lot."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSource, OrderStatus, PositionEffect
from src.orders.order_performance import project_order_pnl
from src.orders.performance_service import PerformanceService
from src.orders.service import OrderExecutionService
from tests.orders.performance_fixtures import FactsRepository, execution


OPENED = datetime(2026, 10, 20, 14, 35, 4, tzinfo=timezone.utc)
CLOSED = datetime(2026, 10, 20, 15, 12, 46, tzinfo=timezone.utc)


def records():
    def entry(identifier, when, owner, price):
        return OrderRecord(
            id=identifier,
            adapter_id="ibkr_paper",
            symbol="MNQ",
            sec_type="FUT",
            local_symbol="MNQZ6",
            contract_fingerprint="conid:815824267",
            side=OrderSide.BUY,
            quantity=1,
            filled_quantity=1,
            status=OrderStatus.FILLED,
            executed_at=when,
            avg_fill_price=price,
            commission=0.61,
            position_effect=PositionEffect.OPEN,
            metrics_owner_id=owner,
            strategy=owner,
        )

    return [
        entry(
            151,
            datetime(2026, 9, 14, 10, 45, 3, tzinfo=timezone.utc),
            "spec-deployment:6",
            29225.25,
        ),
        entry(421, OPENED, "spec-deployment:44", 29834.75),
    ]


def close_order(identifier=None):
    return OrderRecord(
        id=identifier,
        adapter_id="ibkr_paper",
        symbol="MNQ",
        sec_type="FUT",
        local_symbol="MNQZ6",
        contract_fingerprint="conid:815824267",
        account="TEST_ACCOUNT",
        side=OrderSide.SELL,
        action="SELL",
        quantity=1,
        filled_quantity=1 if identifier else None,
        status=OrderStatus.FILLED if identifier else OrderStatus.SUBMITTED,
        order_timestamp=CLOSED,
        executed_at=CLOSED if identifier else None,
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.CLOSE,
        metrics_owner_id="spec-deployment:44",
        deployment_id=44,
        raw_payload={
            "metadata": {
                "close_position": True,
                "position": 1,
                "expected_position_opened_at": OPENED.isoformat(),
                "expected_position_side": "LONG",
            }
        },
    )


@pytest.mark.asyncio
async def test_exit_preview_is_bounded_by_the_current_position_opening():
    repository = AsyncMock()
    repository.add_change_listener = Mock()
    repository.list_filled_orders_for_attribution.return_value = records()
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())
    attribution = await service._preview_exit_trade_attribution(close_order())
    assert attribution is not None
    assert [link.order_id for link in attribution.entry_links] == ["421"]
    assert attribution.strategy_ids == ["spec-deployment:44"]
    assert attribution.opened_at == OPENED


@pytest.mark.asyncio
async def test_fill_refresh_keeps_the_same_current_position_boundary():
    order = close_order(422)
    repository = AsyncMock()
    repository.add_change_listener = Mock()
    repository.list_filled_orders_for_attribution.return_value = [*records(), order]
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())
    service._persist_trade_attribution = AsyncMock()
    service._persist_declared_realized_pnl = AsyncMock()
    await service._refresh_trade_attribution_for_order(order)
    attribution = service._persist_trade_attribution.call_args.args[1]
    assert attribution is not None
    assert [link.order_id for link in attribution.entry_links] == ["421"]


def matched_facts(contract_multiplier=None):
    rows = [
        execution("entry-421", 421, "BUY", 1, 29834.75, "spec-deployment:44", 0.61),
        execution("close-422", 422, "SELL", 1, 29750.75, "spec-deployment:44", 0.61),
    ]
    for row, when in zip(rows, (OPENED, CLOSED)):
        row.update(
            symbol="MNQ",
            sec_type="FUT",
            instrument_id="conid:815824267",
            fill_time=when,
            execution_multiplier=1,
        )
        accounting = row["fill_metadata"]["extensions"]["accounting"]
        accounting["executionEvidence"] = {"account": "DU1"}
        if contract_multiplier is not None:
            accounting["executionEvidence"]["contractMultiplier"] = contract_multiplier
    rows[1]["entry_order_links"] = [{"order_id": "421", "quantity": 1}]
    rows[0]["account"] = None  # Entry identity is proven by its execution callback.
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("contract_multiplier,expected", [(None, -169.22), ("3", -253.22)])
async def test_futures_pnl_uses_contract_value_not_display_price_scale(
    contract_multiplier, expected
):
    ledger = await PerformanceService(FactsRepository(matched_facts(contract_multiplier))).ledger()
    snapshot = ledger.snapshot(reporting_policy="paper_matched_only")
    assert project_order_pnl(snapshot, {"422"})["pnl"] == pytest.approx(expected)
    assert all(event["owner"] == "spec-deployment:44" for event in snapshot["events"])


@pytest.mark.asyncio
async def test_missing_current_opening_never_falls_back_to_the_old_episode():
    repository = AsyncMock()
    repository.add_change_listener = Mock()
    repository.list_filled_orders_for_attribution.return_value = records()[:1]
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())
    assert await service._preview_exit_trade_attribution(close_order()) is None


@pytest.mark.asyncio
async def test_frozen_bad_link_remains_unavailable_until_explicitly_repaired():
    rows = matched_facts()
    rows[1]["fill_metadata"]["extensions"]["accounting"]["ownership"] = {
        "ownerId": "spec-deployment:6",
        "entryLinks": [{"order_id": "151", "quantity": 1}],
    }
    ledger = await PerformanceService(FactsRepository(rows)).ledger()
    assert (
        project_order_pnl(ledger.snapshot(reporting_policy="paper_matched_only"), {"422"})["pnl"]
        is None
    )


@pytest.mark.asyncio
async def test_preview_to_frozen_fill_to_order_pnl_uses_the_correct_episode():
    repository = AsyncMock()
    repository.add_change_listener = Mock()
    repository.list_filled_orders_for_attribution.return_value = records()
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())
    order = close_order()
    attribution = await service._preview_exit_trade_attribution(order)
    assert attribution is not None
    service._apply_trade_attribution_owner(order, attribution)
    order.entry_order_links = [link.as_dict() for link in attribution.entry_links]
    rows = matched_facts()
    rows[1]["fill_metadata"] = service._freeze_fill_ownership(rows[1]["fill_metadata"], order)
    frozen = rows[1]["fill_metadata"]["extensions"]["accounting"]["ownership"]
    assert frozen["ownerId"] == "spec-deployment:44"
    assert [link["order_id"] for link in frozen["entryLinks"]] == ["421"]
    ledger = await PerformanceService(FactsRepository(rows)).ledger()
    assert project_order_pnl(ledger.snapshot(reporting_policy="paper_matched_only"), {"422"})[
        "pnl"
    ] == pytest.approx(-169.22)


def test_contract_multiplier_is_frozen_separately_from_price_display_scale():
    service = OrderExecutionService(repository=None, settings=OrdersServiceSettings())
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="8274",
        status="Filled",
        event_time=CLOSED,
        adapter_execution_id="close-422",
        last_fill_quantity=1,
        last_fill_price=29750.75,
        message={
            "execution": {"execId": "close-422", "acctNumber": "TEST_ACCOUNT"},
            "contract": {"conId": 815824267, "symbol": "MNQ", "currency": "USD", "multiplier": "2"},
        },
    )
    fill = service._extract_execution_fill(update)
    assert fill is not None
    assert fill.price == 29750.75
    assert (
        fill.adapter_metadata["extensions"]["accounting"]["executionEvidence"]["contractMultiplier"]
        == "2"
    )
