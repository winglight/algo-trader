"""Order 418 stop fill must not permit order 419 from a stale -20 projection."""
from datetime import datetime, timezone
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.strategy_orders_api import OrdersClientResponseError
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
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
async def test_initial_stop_retries_unavailable_ownership_without_repeating_each_snapshot(monkeypatch):
    from src.risk_service import position_protection

    service, _, _, context = setup_case()
    protection = service._position_protection
    prepare = AsyncMock(side_effect=[OrdersClientResponseError(
        status_code=503, detail="strategy_position_flat_boundary_unavailable"), None])
    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare)
    now = 100
    monkeypatch.setattr(position_protection, "time", SimpleNamespace(monotonic=lambda: now))
    await protection._refresh_initial_stop(context)
    for now in range(101, 110):
        await protection._refresh_initial_stop(context)
    prepare.assert_awaited_once_with(context)
    now = 110
    await protection._refresh_initial_stop(context)
    assert prepare.await_count == 2


@pytest.mark.asyncio
async def test_live_evaluator_keeps_first_crossing_while_protective_cancel_is_pending():
    service = RiskService(RiskServiceSettings())
    cancel_started, release_cancel, dispatched = (asyncio.Event() for _ in range(3))
    evaluated = []

    async def decide(context, **_):
        evaluated.append(context.market_price)
        if context.market_price >= 27795.5:
            return object(), {"action": "close"}, "decision"
        return None, None, None

    def make_event(*, context, **_):
        return RiskEvent(rule_id="spec-ee:copilot:copilot-stop", symbol="MNQ",
            message="crossing", level=RiskEventLevel.CRITICAL, created_at=datetime.now(timezone.utc),
            metrics={"market_price": context.market_price},
            actions=(RiskAction(action=RiskActionType.CLOSE_POSITION, symbol="MNQ", side=OrderSide.BUY),))

    async def cancel(**_):
        cancel_started.set()
        await release_cancel.wait()
        return True, 418

    async def dispatch(events):
        dispatched.set()

    service._evaluate_spec_exit_decision = decide
    service._spec_exit_event_from_decision = make_event
    service._cancel_tracked_protective_stop = AsyncMock(side_effect=cancel)
    service._cancel_tracked_take_profit_target = AsyncMock(return_value=True)
    service._handle_events = AsyncMock(side_effect=dispatch)

    def position(price):
        return PositionRiskContext("MNQ", -1, 27784, market_price=price,
            contract_id=815824267, position_lifecycle_id="fixture-opening")

    try:
        assert await service.evaluate_position(position(27795.5), defer_order_io=True)
        await asyncio.wait_for(cancel_started.wait(), 1)
        await service.evaluate_position(position(27797), defer_order_io=True)
        await service.evaluate_position(position(27794), defer_order_io=True)
        assert evaluated == [27795.5, 27797, 27794]
        service._handle_events.assert_not_awaited()
        release_cancel.set()
        await asyncio.wait_for(dispatched.wait(), 1)
        await service.stop_live_position_orders()
        service._cancel_tracked_protective_stop.assert_awaited_once()
        service._handle_events.assert_awaited_once()
        event = service._handle_events.await_args.args[0][0]
        assert event.metrics["market_price"] == 27795.5
        assert event.metrics["protective_order_id"] == 418
    finally:
        release_cancel.set()
        await service.stop_live_position_orders()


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
async def test_managed_inactive_receipt_cannot_release_broker_stop():
    service, _, states, context = setup_case(status="Inactive")
    states["test"].managed_broker_stop = True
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
