"""BUG-863: retain the original close-position intent at the native boundary."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSide, OrderStatus, OrderType, PositionEffect
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission
from tests.broker_runner.test_position_quantity_limits import fixture
from src.broker_runner.position_limits import verify_quantity


# The four incident orders persisted this shape with position_effect=NULL.
# Identifiers are retained only to describe the original opening lot.
ORIGINAL_CLOSE = {
    "contract_id": 320227571, "type": "MKT", "transmit": True,
    "source": "close-position", "close_position": True,
    "metadata": {"performanceEntryLinks": [{"order_id": "1560", "quantity": 40}]},
}


def native_service(held):
    control, adapter, _, target, _ = fixture("QQQ", 40, held)
    sent = []

    async def place(request):
        # Exercise the actual native quantity guard, rather than asserting a flag.
        assert await verify_quantity(control, adapter, request, target) == target
        sent.append(request)
        return "native-ack"

    broker = SimpleNamespace(place_stock_order=AsyncMock(side_effect=place))
    service = OrderExecutionService(SimpleNamespace(), OrdersServiceSettings())
    service._ensure_ib_client = AsyncMock(return_value=broker)
    return service, broker, sent


def close_submission(held, *, raw=None, effect=None, reducing=False, quantity=40):
    return OrderSubmission(
        symbol="QQQ", side=OrderSide.BUY if held < 0 else OrderSide.SELL,
        quantity=quantity, order_type=OrderType.MARKET, sec_type="STK",
        position_effect=effect, reduce_only=reducing,
        raw_payload=deepcopy(ORIGINAL_CLOSE if raw is None else raw),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [-40, 40])
@pytest.mark.parametrize("raw,effect,reducing", [
    (ORIGINAL_CLOSE, None, False),
    ({"metadata": {"close_position": True}}, None, False),
    ({"metadata": {"reduceOnly": True}}, None, False),
    ({}, None, True),
    ({}, PositionEffect.CLOSE, False),
    ({}, PositionEffect.REDUCE, False),
])
async def test_legacy_close_intent_reaches_native_reduction_guard(held, raw, effect, reducing):
    service, _, sent = native_service(held)
    submission = close_submission(held, raw=raw, effect=effect, reducing=reducing)
    original = deepcopy(submission.raw_payload)
    assert await service._submit_to_ib(
        submission=submission, sec_type="STK", exchange="SMART", currency="USD", tif="DAY",
    ) == "native-ack"
    assert len(sent) == 1
    assert sent[0].position_effect == "CLOSE"
    assert sent[0].quantity == 40
    assert submission.raw_payload == original


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [-40, 40])
async def test_original_close_shape_is_normalized_before_pending_persistence(held):
    service, _, sent = native_service(held)
    submission = close_submission(held)
    pending = SimpleNamespace(id=None)
    service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
    service._load_open_position = AsyncMock(return_value=SimpleNamespace(account="DU_TEST"))

    async def persist(submitted, *args):
        assert submitted.reduce_only is True
        assert submitted.position_effect is PositionEffect.CLOSE
        return pending

    # Only storage, Account transport and acknowledgement persistence are replaced.
    # submit_order, its normalizer and the actual native guard all execute.
    service._create_pending_record = AsyncMock(side_effect=persist)
    service._admit_close_submission = AsyncMock()
    service._finalise_submission = AsyncMock(return_value=pending)
    service._maybe_schedule_market_timeout = lambda *_: None
    assert await service.submit_order(submission) is pending
    service._admit_close_submission.assert_awaited_once()
    assert len(sent) == 1 and sent[0].position_effect == "CLOSE"


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [-40, 40])
async def test_legacy_stop_modification_restores_close_intent(held):
    service, _, sent = native_service(held)
    legacy = OrderRecord(id=1564, adapter_id="ibkr_paper", adapter_order_id="210057",
        symbol="QQQ", side=OrderSide.BUY if held < 0 else OrderSide.SELL,
        quantity=40, order_type=OrderType.STOP, status=OrderStatus.SUBMITTED,
        sec_type="STK", raw_payload=deepcopy(ORIGINAL_CLOSE))
    service._repository.get_by_identifiers = AsyncMock(return_value=legacy)
    service._finalise_submission = AsyncMock(return_value=legacy)
    assert await service.modify_stop_order(id=1564, stop_price=666) is legacy
    assert len(sent) == 1
    assert sent[0].position_effect == "CLOSE"
    assert sent[0].adapter_order_id == "210057"
    assert sent[0].quantity == 40


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [{}, {"source": "close-position"}, {"close_position": False}])
async def test_opposite_side_alone_does_not_bypass_entry_quantity_limit(raw):
    from ati_shared_sdk.common.options.errors import OptionDomainError

    service, _, sent = native_service(-40)
    with pytest.raises(OptionDomainError, match="MAX_SYMBOL_POSITION"):
        await service._submit_to_ib(submission=close_submission(-40, raw=raw),
            sec_type="STK", exchange="SMART", currency="USD", tif="DAY")
    assert sent == []


@pytest.mark.asyncio
async def test_close_flag_conflicting_with_explicit_entry_is_rejected():
    service, broker, _ = native_service(-40)
    with pytest.raises(OrderExecutionError, match="reduce_only_conflicts_with_open"):
        await service._submit_to_ib(submission=close_submission(-40, effect=PositionEffect.OPEN),
            sec_type="STK", exchange="SMART", currency="USD", tif="DAY")
    broker.place_stock_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_marker_cannot_reverse_or_overclose_native_position():
    from ati_shared_sdk.common.options.errors import OptionDomainError

    service, broker, sent = native_service(-40)
    with pytest.raises(OrderExecutionError, match="reduce_only_conflicts_with_reverse"):
        await service._submit_to_ib(submission=close_submission(-40, effect=PositionEffect.REVERSE),
            sec_type="STK", exchange="SMART", currency="USD", tif="DAY")
    broker.place_stock_order.assert_not_awaited()
    with pytest.raises(OptionDomainError, match="POSITION_REDUCTION_UNCONFIRMED"):
        await service._submit_to_ib(submission=close_submission(-40, quantity=41),
            sec_type="STK", exchange="SMART", currency="USD", tif="DAY")
    assert sent == []
