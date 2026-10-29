"""Order 418 stop fill must not permit order 419 from a stale -20 projection."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.strategy_orders_api import OrdersClientResponseError
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService, _ProtectiveStopState


def setup_case(side=-1, status="Cancelled", filled=0, current=20):
    now = datetime.now(timezone.utc)
    state = _ProtectiveStopState(
        symbol="QQQ", account="DU123", side=OrderSide.BUY if side < 0 else OrderSide.SELL,
        quantity=100, stop_price=710.41, client_order_id="risk-stop-418", order_id=418,
        submitted_at=now, updated_at=now,
    )
    client = SimpleNamespace(cancel_order=AsyncMock(return_value={
        "id": 418, "status": status, "filled_quantity": filled,
    }))
    service = RiskService(RiskServiceSettings(), orders_client=client)
    service.refresh_positions_from_account = AsyncMock(return_value=(SimpleNamespace(
        symbol="QQQ", account="DU123", contract_id=320227571,
        local_symbol="QQQ", quantity=side * current,
    ),))
    states = {"test": state}
    context = PositionRiskContext(symbol="QQQ", account="DU123", quantity=side * 20,
                                  avg_cost=708.41, market_price=710.41,
                                  contract_id=320227571, local_symbol="QQQ")
    return service, client, states, context


async def handoff(service, states, context):
    return await service._cancel_tracked_exit_order(
        states=states, key="test", context=context, reason="spec_ee_exit_position")


@pytest.mark.asyncio
@pytest.mark.parametrize("side", [-1, 1])
async def test_full_stop_fill_blocks_stale_partial_snapshot_repeatedly(side):
    service, client, states, context = setup_case(side, "Filled", 100)
    assert not await handoff(service, states, context)
    assert not await handoff(service, states, context)
    assert "test" in states
    assert client.cancel_order.call_args.kwargs == {"id": 418, "reason": "spec_ee_exit_position"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PendingCancel", "Submitted", "", "Unknown"])
async def test_nonterminal_or_unknown_ack_keeps_reservation(status):
    service, client, states, context = setup_case(status=status)
    assert not await handoff(service, states, context)
    assert "test" in states
    service.refresh_positions_from_account.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_failure_retains_tracker_and_never_refreshes_as_success():
    service, client, states, context = setup_case()
    client.cancel_order.side_effect = OrdersClientResponseError(422, "exactly one identifier required")
    assert not await handoff(service, states, context)
    assert "test" in states
    service.refresh_positions_from_account.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", [-1, 1])
async def test_partial_cancel_only_releases_reconciled_remaining_capacity(side):
    service, client, states, context = setup_case(side, "Cancelled", 80, 20)
    assert await handoff(service, states, context)
    assert not states
    service.refresh_positions_from_account.assert_awaited_once_with(reason="protective_exit_handoff")


@pytest.mark.asyncio
async def test_partial_cancel_waits_for_position_projection():
    service, client, states, context = setup_case(status="Cancelled", filled=80, current=100)
    assert not await handoff(service, states, context)
    assert "test" in states


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [0, -20])
async def test_flat_or_opposite_position_discards_old_event(current):
    service, client, states, context = setup_case(status="Filled", filled=100, current=current)
    assert not await handoff(service, states, context)
    assert not states


@pytest.mark.asyncio
async def test_unavailable_authoritative_position_keeps_tracker():
    service, client, states, context = setup_case()
    service.refresh_positions_from_account.return_value = None
    assert not await handoff(service, states, context)
    assert "test" in states


@pytest.mark.asyncio
async def test_client_order_identifier_fallback_is_exclusive():
    service, client, states, context = setup_case()
    states["test"].order_id = None
    assert await handoff(service, states, context)
    assert client.cancel_order.call_args.kwargs == {
        "client_order_id": "risk-stop-418", "reason": "spec_ee_exit_position"}

@pytest.mark.asyncio
async def test_failed_cancel_reconciles_exact_terminal_order_in_history():
    service, client, states, context = setup_case(status="Cancelled", filled=80)
    client.cancel_order.side_effect = OrdersClientResponseError(409, "already terminal")
    client.list_orders = AsyncMock(return_value={"items": [
        {"id": 999, "status": "Cancelled", "filled_quantity": 0},
        {"id": 418, "status": "Filled", "filled_quantity": 100},
    ], "total": 2})
    assert not await handoff(service, states, context)
    assert "test" in states
    service.refresh_positions_from_account.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_cancel_missing_history_does_not_release():
    service, client, states, context = setup_case()
    client.cancel_order.side_effect = OrdersClientResponseError(404, "not yet projected")
    client.list_orders = AsyncMock(return_value={"items": [], "total": 0})
    assert not await handoff(service, states, context)
    assert "test" in states

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [RuntimeError("transport failed"), {"cancelled": [], "failed": [418]}, None])
async def test_generic_cleanup_failure_never_authorizes_close(outcome):
    service, client, states, context = setup_case()
    client.cancel_matching_exit_orders = AsyncMock()
    if isinstance(outcome, Exception):
        client.cancel_matching_exit_orders.side_effect = outcome
    else:
        client.cancel_matching_exit_orders.return_value = outcome
    assert not await service._cancel_conflicting_broker_exit_orders(
        symbol="QQQ", account="DU123", side=OrderSide.BUY, position=None, rule_id="stop",
    )
