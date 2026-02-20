from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSide, OrderStatus
from src.orders.service import OrderExecutionService


class _DummyRepository:
    pass


def _service() -> OrderExecutionService:
    return OrderExecutionService(
        repository=_DummyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )


def _order(**overrides) -> OrderRecord:
    record = OrderRecord(symbol="MES", side=OrderSide.BUY, status=OrderStatus.SUBMITTED)
    for key, value in overrides.items():
        setattr(record, key, value)
    return record


def test_reuse_reason_rejects_terminal_owner_with_perm_mismatch_outside_reuse_window() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=11,
        ib_order_id="14",
        ib_perm_id="old-perm",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(minutes=3),
    )
    target = _order(
        id=72,
        ib_perm_id="new-perm",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="14",
    )

    assert reason is None


def test_reuse_reason_rejects_terminal_owner_with_symbol_mismatch_outside_reuse_window() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=20,
        symbol="M2K",
        ib_order_id="99",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(minutes=2),
    )
    target = _order(
        id=21,
        symbol="MES",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="99",
    )

    assert reason is None


def test_reuse_reason_allows_terminal_owner_with_perm_mismatch_inside_reuse_window() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=22,
        ib_order_id="15",
        ib_perm_id="old-perm",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(seconds=10),
    )
    target = _order(
        id=23,
        ib_perm_id="new-perm",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="15",
    )

    assert reason == "perm_mismatch_reuse"


def test_reuse_reason_rejects_non_terminal_existing_owner() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=30,
        ib_order_id="77",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now - timedelta(minutes=1),
    )
    target = _order(
        id=31,
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="77",
    )

    assert reason is None


def test_reuse_reason_rejects_when_target_is_older_than_existing() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=40,
        ib_order_id="88",
        status=OrderStatus.FILLED,
        order_timestamp=now,
    )
    target = _order(
        id=41,
        status=OrderStatus.SUBMITTED,
        order_timestamp=now - timedelta(minutes=10),
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="88",
    )

    assert reason is None


def test_reuse_reason_allows_stale_terminal_recycle_for_active_target_without_perm() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=85,
        symbol="MES",
        side=OrderSide.BUY,
        ib_order_id="10",
        ib_perm_id="old-perm",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(hours=12),
    )
    target = _order(
        id=94,
        symbol="MES",
        side=OrderSide.SELL,
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="10",
    )

    assert reason == "stale_terminal_ib_reuse_active_target"
