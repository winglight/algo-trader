from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.broker import OrderResult
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionService, OrderSubmission


class _Publisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message: dict[str, object]) -> int:
        self.messages.append((channel, dict(message)))
        return 1


def _build_record() -> OrderRecord:
    return OrderRecord(
        adapter_id="ibkr_paper",
        id=101,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        order_type=OrderType.LIMIT,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=1.0,
        limit_price=5250.0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("ui_events", [False, True])
async def test_fill_assessment_runs_on_committed_fill_not_status_change(monkeypatch, ui_events):
    post_event = AsyncMock()
    monkeypatch.setattr("src.orders.copilot_assessment.post_event", post_event)
    gate = object()
    publisher = _Publisher()
    service = OrderExecutionService(repository=object(),
        settings=OrdersServiceSettings(enable_status_events=ui_events, enable_fill_events=ui_events),
        publisher=publisher, assessment_gate=gate)
    previous = _build_record()
    current = service._snapshot_order(previous)
    current.status = OrderStatus.FILLED
    current.filled_quantity = 1.0
    current.remaining_quantity = 0.0
    now = datetime.now(timezone.utc)
    await service._maybe_publish_status(current, now, True, None, previous_record=previous)
    post_event.assert_not_awaited()
    await service._maybe_publish_fill(current, now, 1.0, None)
    post_event.assert_awaited_once_with(gate, current, "FILL",
        event_time=now.isoformat(), fill_delta=1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("ui_events", [False, True])
@pytest.mark.parametrize("filled", [0, 40])
async def test_native_ack_finalization_returns_receipt_without_replaying_a_fill(monkeypatch, ui_events, filled):
    """BUG-856: a native ack must survive status publication after persistence."""
    post_event = AsyncMock()
    monkeypatch.setattr("src.orders.copilot_assessment.post_event", post_event)
    order = replace(_build_record(), symbol="QQQ", sec_type="STK", side=OrderSide.SELL,
                    action="SELL", quantity=40, remaining_quantity=40,
                    order_type=OrderType.MARKET, status=OrderStatus.PENDING_SUBMIT)

    class Repository:
        current = order

        async def get_by_id(self, identity):
            assert identity == order.id
            return self.current

        async def get_by_adapter_order_id(self, adapter_id, identity):
            return self.current if self.current.adapter_order_id == identity else None

        async def update_fields(self, identity, fields):
            assert identity == order.id
            self.current = replace(self.current, **fields)
            return self.current

    repository, publisher, gate = Repository(), _Publisher(), object()
    service = OrderExecutionService(repository=repository,
        settings=OrdersServiceSettings(enable_status_events=ui_events, enable_fill_events=ui_events),
        publisher=publisher, assessment_gate=gate)
    submission = OrderSubmission(symbol="QQQ", side=OrderSide.SELL, quantity=40,
                                 order_type=OrderType.MARKET, sec_type="STK")
    ack = OrderResult(adapter_id=order.adapter_id, adapter_order_id="fixture-native-order",
        status="Filled" if filled else "Submitted", filled=filled, remaining=40-filled,
        avg_fill_price=665.1 if filled else None, contract={},
        adapter_metadata={"schemaVersion": 1, "native": {}, "diagnostics": {}, "extensions": {}})
    service._inflight_submission_ids.add(order.id)
    receipt = await service._finalise_submission(order, submission, ack, "STK", "SMART", "DAY")
    assert receipt.id == order.id and receipt.adapter_order_id == ack.adapter_order_id
    assert receipt.status is (OrderStatus.FILLED if filled else OrderStatus.SUBMITTED)
    assert receipt.filled_quantity == filled
    assert order.id not in service._inflight_submission_ids
    if filled:
        post_event.assert_awaited_once()
        assert post_event.await_args.args == (gate, receipt, "FILL")
        assert post_event.await_args.kwargs["fill_delta"] == filled
    else:
        post_event.assert_not_awaited()
    # A second native acknowledgement reads the already persisted fill and
    # must not assess it twice or lose the original receipt.
    repeated = await service._finalise_submission(order, submission, ack, "STK", "SMART", "DAY")
    assert repeated.id == receipt.id and repeated.filled_quantity == filled
    assert post_event.await_count == (1 if filled else 0)


@pytest.mark.asyncio
async def test_duplicate_replay_status_event_is_not_republished() -> None:
    publisher = _Publisher()
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )
    previous = _build_record()
    current = service._snapshot_order(previous)  # noqa: SLF001
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="101",
        status="Submitted",
        event_time=datetime.now(timezone.utc),
        message={"source": "poll.completed_orders"},
    )

    await service._maybe_publish_status(  # noqa: SLF001
        current,
        datetime.now(timezone.utc),
        False,
        update,
        previous_record=previous,
    )

    assert publisher.messages == []


@pytest.mark.asyncio
async def test_meaningful_status_payload_change_is_still_published() -> None:
    publisher = _Publisher()
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )
    previous = _build_record()
    current = service._snapshot_order(previous)  # noqa: SLF001
    current.commission = -1.25
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="101",
        status="Submitted",
        event_time=datetime.now(timezone.utc),
        message={"source": "poll.executions"},
    )

    await service._maybe_publish_status(  # noqa: SLF001
        current,
        datetime.now(timezone.utc),
        False,
        update,
        previous_record=previous,
    )

    assert len(publisher.messages) == 1
    channel, payload = publisher.messages[0]
    assert channel == "orders.status"
    assert payload["commission"] == -1.25


@pytest.mark.asyncio
async def test_fill_event_includes_position_effect_for_recovery_consumers() -> None:
    publisher = _Publisher()
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )
    record = _build_record()

    await service._maybe_publish_fill(  # noqa: SLF001
        record,
        datetime.now(timezone.utc),
        1.0,
        None,
    )

    channel, payload = publisher.messages[0]
    assert channel == "orders.fill"
    assert payload["side"] == "BUY"
    assert payload["reduce_only"] is False
    assert payload["position_effect"] == "OPEN"
