from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.ib.orders import OrderResult
from src.orders import (
    OrderExecutionService,
    OrderSide,
    OrderStatus,
    OrderSubmission,
    OrderType,
    OrdersServiceSettings,
    TradeUpdate,
)

from .test_service import DummyPublisher, _create_repository


pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_trade_updates_buffer_until_ib_identifier_is_known():
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = OrdersServiceSettings()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10,
        order_type=OrderType.MARKET,
        client_order_id="client-123",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-1",
        sec_type="STK",
        exchange="SMART",
        tif="DAY",
        now=now,
    )

    early_update = TradeUpdate(
        ib_order_id=3210,
        status="Filled",
        filled=5.0,
        remaining=5.0,
        commission=1.25,
        realized_pnl=2.75,
        event_time=now,
        client_order_id="client-123",
    )

    result = await service.handle_trade_update(early_update)
    assert result is None

    cache_key = str(early_update.ib_order_id)
    # Access protected cache for verification within the test.
    async with service._pending_updates_lock:
        assert cache_key in service._pending_updates
        assert early_update in service._pending_updates[cache_key]

    order_result = OrderResult(
        order_id=3210,
        status="Submitted",
        filled=0.0,
        remaining=10.0,
        avg_fill_price=None,
        contract={"exchange": "SMART"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="STK",
        exchange="SMART",
        tif="DAY",
    )

    assert final_order.status in {OrderStatus.FILLED, OrderStatus.SUBMITTED}
    assert final_order.ib_order_id == "3210"
    assert final_order.filled_quantity == pytest.approx(5.0)
    assert final_order.remaining_quantity == pytest.approx(5.0)
    assert final_order.commission == pytest.approx(1.25)
    assert final_order.pnl == pytest.approx(2.75)
    assert final_order.realized_pnl == pytest.approx(2.75)
    assert final_order.unrealized_pnl is None
    assert final_order.rejection_reason is None

    # Access protected cache for verification within the test.
    async with service._pending_updates_lock:
        assert cache_key not in service._pending_updates

    fill_channel = service._channel(settings.redis_fill_channel)
    fill_messages = [
        message
        for channel, message in publisher.messages
        if channel == fill_channel
    ]
    assert fill_messages
    assert fill_messages[-1]["fill_delta"] == pytest.approx(5.0)

    await service.shutdown()
    await engine.dispose()


async def test_rejected_order_updates_persist_rejection_reason_and_pnl():
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = OrdersServiceSettings()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="MSFT",
        side=OrderSide.SELL,
        quantity=3,
        order_type=OrderType.LIMIT,
        client_order_id="reject-456",
        limit_price=312.5,
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-reject",
        sec_type="STK",
        exchange="SMART",
        tif="DAY",
        now=now,
    )

    buffered_update = TradeUpdate(
        ib_order_id=9876,
        status="Rejected",
        filled=0.0,
        remaining=3.0,
        commission=4.5,
        realized_pnl=-12.25,
        unrealized_pnl=1.75,
        rejection_reason="insufficient margin",
        event_time=now,
        client_order_id="reject-456",
    )

    result = await service.handle_trade_update(buffered_update)
    assert result is None

    order_result = OrderResult(
        order_id=9876,
        status="Submitted",
        filled=0.0,
        remaining=3.0,
        avg_fill_price=None,
        contract={"exchange": "SMART"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="STK",
        exchange="SMART",
        tif="DAY",
    )

    assert final_order.status is OrderStatus.REJECTED
    assert final_order.rejection_reason == "insufficient margin"
    assert final_order.commission == pytest.approx(4.5)
    assert final_order.pnl == pytest.approx(-10.5)
    assert final_order.realized_pnl == pytest.approx(-12.25)
    assert final_order.unrealized_pnl == pytest.approx(1.75)

    stored = await repository.get_by_id(final_order.id or -1)
    assert stored is not None
    assert stored.rejection_reason == "insufficient margin"
    assert stored.realized_pnl == pytest.approx(-12.25)
    assert stored.unrealized_pnl == pytest.approx(1.75)
    assert stored.pnl == pytest.approx(-10.5)

    await service.shutdown()
    await engine.dispose()
