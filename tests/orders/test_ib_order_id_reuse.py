from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSide, OrderStatus
from src.orders.service import OrderExecutionService


class _DummyRepository:
    pass


class _LocateRepository:
    def __init__(self, existing: OrderRecord) -> None:
        self.existing = existing
        self.records: dict[int, OrderRecord] = {}
        if existing.id is not None:
            self.records[existing.id] = existing
        self.update_calls: list[tuple[int, dict[str, object]]] = []

    async def get_by_adapter_order_id(self, _adapter_id: str, _adapter_order_id: str) -> OrderRecord | None:
        return self.existing

    async def get_by_adapter_order_ref(self, _adapter_id: str, _adapter_order_ref: str) -> OrderRecord | None:
        return None

    async def get_by_client_order_id(self, _client_order_id: str) -> OrderRecord | None:
        return None

    async def get_fill_by_adapter_execution_id(self, _adapter_id: str, _exec_id: str):
        return None

    async def update_fields(self, order_id: int, fields: dict[str, object]):
        self.update_calls.append((order_id, fields))
        record = self.records.get(order_id)
        if record is not None:
            for key, value in fields.items():
                setattr(record, key, value)
            return record
        return self.existing

    async def get_by_id(self, order_id: int) -> OrderRecord | None:
        return self.records.get(order_id, self.existing)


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
        adapter_order_id="14",
        adapter_order_ref="old-perm",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(minutes=3),
    )
    target = _order(
        id=72,
        adapter_order_ref="new-perm",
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
        adapter_order_id="99",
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
        adapter_order_id="15",
        adapter_order_ref="old-perm",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(seconds=10),
    )
    target = _order(
        id=23,
        adapter_order_ref="new-perm",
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
        adapter_order_id="77",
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
        adapter_order_id="88",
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


def test_reuse_reason_rejects_stale_terminal_recycle_for_active_target_with_execution_history() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=85,
        symbol="MES",
        side=OrderSide.BUY,
        adapter_order_id="10",
        adapter_order_ref="old-perm",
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

    assert reason is None


def test_reuse_reason_rejects_terminal_recycle_for_medium_stale_active_target_with_execution_history() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=301,
        symbol="MES",
        side=OrderSide.BUY,
        adapter_order_id="20",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(minutes=19),
    )
    target = _order(
        id=302,
        symbol="MES",
        side=OrderSide.SELL,
        adapter_order_ref="new-perm-302",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="20",
    )

    assert reason is None


def test_reuse_reason_allows_old_same_symbol_terminal_owner_when_new_perm_confirms_recycle() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=7347,
        symbol="MNQ",
        side=OrderSide.BUY,
        adapter_order_id="5544",
        adapter_order_ref="old-perm-7347",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(hours=9),
        executed_at=now - timedelta(hours=9),
        filled_quantity=1.0,
        remaining_quantity=0.0,
    )
    target = _order(
        id=7376,
        symbol="MNQ",
        side=OrderSide.BUY,
        adapter_order_ref="new-perm-7376",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="5544",
    )

    assert reason == "terminal_order_id_recycled_active_target_perm_mismatch"


def test_reuse_reason_allows_old_same_symbol_terminal_owner_when_client_ref_confirms_new_order() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=7569,
        symbol="MNQ",
        side=OrderSide.SELL,
        adapter_order_id="5837",
        adapter_order_ref="907764332",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(days=3),
        executed_at=now - timedelta(days=3),
        filled_quantity=1.0,
        remaining_quantity=0.0,
    )
    target = _order(
        id=7666,
        symbol="MNQ",
        side=OrderSide.SELL,
        client_order_id="risk-tp-16ac0678cf444dbaab5c",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="5837",
    )

    assert reason == "terminal_order_id_recycled_active_target_client_ref"


@pytest.mark.asyncio
async def test_can_reassign_recycled_same_symbol_terminal_owner_to_new_active_order() -> None:
    service = OrderExecutionService(
        repository=_DummyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    now = datetime.now(timezone.utc)
    existing = _order(
        id=7632,
        symbol="MNQ",
        side=OrderSide.SELL,
        adapter_order_id="5975",
        adapter_order_ref="907765361",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(days=4),
        executed_at=now - timedelta(days=4),
        filled_quantity=1.0,
        remaining_quantity=0.0,
    )
    target = _order(
        id=7756,
        symbol="MNQ",
        side=OrderSide.BUY,
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    allowed = await service._can_reassign_adapter_order_id(  # noqa: SLF001
        existing=existing,
        target=target,
        identifier="5975",
    )

    assert allowed is True


def test_reuse_reason_allows_old_empty_inactive_same_symbol_owner_for_active_target() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=7509,
        symbol="MNQ",
        side=OrderSide.SELL,
        adapter_order_id="5832",
        status=OrderStatus.INACTIVE,
        order_timestamp=now - timedelta(hours=20),
        filled_quantity=0.0,
        remaining_quantity=0.0,
        avg_fill_price=None,
        fill_price=None,
        commission=None,
        pnl=None,
        realized_pnl=None,
        unrealized_pnl=None,
    )
    target = _order(
        id=7651,
        symbol="MNQ",
        side=OrderSide.SELL,
        status=OrderStatus.PRESUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="5832",
    )

    assert reason == "empty_terminal_order_id_recycled_active_target"


def test_reuse_reason_allows_cross_symbol_recycle_for_stale_unfilled_terminal_owner() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=117,
        symbol="MNQ",
        adapter_order_id="504",
        status=OrderStatus.INACTIVE,
        order_timestamp=now - timedelta(days=8),
        filled_quantity=0,
        remaining_quantity=0,
    )
    target = _order(
        id=118,
        symbol="MES",
        adapter_order_ref="perm-118",
        status=OrderStatus.FILLED,
        order_timestamp=now,
        filled_quantity=1,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="504",
    )

    assert reason == "cross_symbol_terminal_order_id_recycled"


def test_reuse_reason_allows_cross_symbol_recycle_for_stale_filled_active_target() -> None:
    service = _service()
    now = datetime.now(timezone.utc)
    existing = _order(
        id=211,
        symbol="M2K",
        adapter_order_id="5134",
        adapter_order_ref="old-perm-211",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(hours=2),
        executed_at=now - timedelta(hours=2),
        filled_quantity=1.0,
        remaining_quantity=0.0,
    )
    target = _order(
        id=212,
        symbol="MNQ",
        adapter_order_ref="new-perm-212",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )

    reason = service._reuse_reassignment_reason(
        existing=existing,
        target=target,
        identifier="5134",
    )

    assert reason == "cross_symbol_terminal_order_id_recycled_active_target"


@pytest.mark.asyncio
async def test_locate_order_does_not_reassign_adapter_order_id_after_symbol_mismatch() -> None:
    existing = _order(id=42, symbol="M2K", adapter_order_id="7", status=OrderStatus.FILLED)
    alternate = _order(id=165, symbol="MES", status=OrderStatus.SUBMITTED)
    repository = _LocateRepository(existing)
    repository.records[165] = alternate
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    async def _context_match(_update: TradeUpdate) -> OrderRecord | None:
        return alternate

    service._match_order_by_context = _context_match  # type: ignore[method-assign]

    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="7",
        event_time=datetime.now(timezone.utc),
        message={
            "contract": {"symbol": "MES"},
            "status": {"symbol": "MES"},
        },
    )

    matched = await service._locate_order(update)

    assert matched is not None
    assert matched.id == 165
    assert repository.update_calls == []


@pytest.mark.asyncio
async def test_locate_order_reassigns_recycled_adapter_order_id_after_symbol_mismatch_for_new_active_order() -> None:
    now = datetime.now(timezone.utc)
    existing = _order(
        id=7279,
        symbol="M2K",
        adapter_order_id="5476",
        adapter_order_ref="1424867364",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(hours=10),
        executed_at=now - timedelta(hours=10),
        filled_quantity=1.0,
        remaining_quantity=0.0,
    )
    alternate = _order(
        id=7290,
        symbol="MNQ",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
    )
    repository = _LocateRepository(existing)
    repository.records[7290] = alternate
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    async def _context_match(_update: TradeUpdate) -> OrderRecord | None:
        return alternate

    service._match_order_by_context = _context_match  # type: ignore[method-assign]

    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="5476",
        event_time=now,
        message={
            "contract": {"symbol": "MNQ"},
            "status": {"symbol": "MNQ"},
        },
    )

    matched = await service._locate_order(update)

    assert matched is not None
    assert matched.id == 7290
    assert repository.update_calls == [
        (7279, {"adapter_order_id": None}),
        (7290, {"adapter_order_id": "5476"}),
    ]


@pytest.mark.asyncio
async def test_locate_order_does_not_context_override_stale_adapter_order_id_for_filled_record() -> None:
    now = datetime.now(timezone.utc)
    existing = _order(
        id=7031,
        symbol="MNQ",
        adapter_order_id="5256",
        status=OrderStatus.FILLED,
        order_timestamp=now - timedelta(hours=14),
        executed_at=now - timedelta(hours=14),
        filled_quantity=1.0,
        remaining_quantity=0.0,
    )
    alternate = _order(
        id=7058,
        symbol="MNQ",
        adapter_order_ref="perm-7058",
        status=OrderStatus.SUBMITTED,
        order_timestamp=now - timedelta(seconds=30),
    )
    repository = _LocateRepository(existing)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    async def _context_match(_update: TradeUpdate) -> OrderRecord | None:
        return alternate

    service._match_order_by_context = _context_match  # type: ignore[method-assign]

    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="5256",
        event_time=now,
        message={
            "contract": {"symbol": "MNQ"},
            "status": {"symbol": "MNQ", "permId": "perm-7058"},
        },
    )

    matched = await service._locate_order(update)

    assert matched is not None
    assert matched.id == 7058
    assert repository.update_calls == []
