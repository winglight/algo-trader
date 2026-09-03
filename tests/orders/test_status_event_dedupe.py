from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionService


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
