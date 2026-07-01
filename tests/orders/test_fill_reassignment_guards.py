from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.common.trade_update import TradeUpdate
from src.common.orders import OrderSide
from src.ib.orders import OrderResult
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderFillRecord, OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionService, OrderSubmission


class _FillRepository:
    def __init__(self, fill: OrderFillRecord) -> None:
        self._fill = fill

    async def get_fill_by_exec_id(self, exec_id: str) -> OrderFillRecord | None:
        if exec_id == self._fill.exec_id:
            return self._fill
        return None

    async def move_fill_to_order(self, exec_id: str, new_order_id: int):  # pragma: no cover - guard
        raise AssertionError("move_fill_to_order should not be called")


class _EmptyRepository:
    pass


class _MinimalApplyRepository:
    async def get_by_ib_order_id(self, ib_order_id: str):
        return None


class _ApplyWithAggregatedFillRepository(_MinimalApplyRepository):
    def __init__(self, aggregated: dict[str, object] | None) -> None:
        self._aggregated = aggregated

    async def aggregate_fill_metrics(self, _order_id: int):
        return self._aggregated


class _FillReassignRepository:
    def __init__(self, fill: OrderFillRecord, existing: OrderRecord, target: OrderRecord) -> None:
        self._fill = fill
        self._orders = {existing.id: existing, target.id: target}
        self.move_calls: list[tuple[str, int]] = []

    async def get_fill_by_exec_id(self, exec_id: str) -> OrderFillRecord | None:
        if exec_id == self._fill.exec_id:
            return self._fill
        return None

    async def get_by_id(self, order_id: int):
        return self._orders.get(order_id)

    async def move_fill_to_order(self, exec_id: str, new_order_id: int):
        if exec_id != self._fill.exec_id:
            return None, None
        previous = OrderFillRecord(
            id=self._fill.id,
            order_id=self._fill.order_id,
            exec_id=self._fill.exec_id,
            fill_time=self._fill.fill_time,
            quantity=self._fill.quantity,
            price=self._fill.price,
            commission=self._fill.commission,
            realized_pnl=self._fill.realized_pnl,
            currency=self._fill.currency,
            commission_currency=self._fill.commission_currency,
            pnl_currency=self._fill.pnl_currency,
            price_multiplier=self._fill.price_multiplier,
            source_hash=self._fill.source_hash,
            created_at=self._fill.created_at,
        )
        self._fill.order_id = new_order_id
        self.move_calls.append((exec_id, new_order_id))
        return previous, self._fill

    async def update_fill_fields(self, exec_id: str, **_: object):
        if exec_id == self._fill.exec_id:
            return self._fill
        return None


class _CancelRepository:
    def __init__(self, record: OrderRecord) -> None:
        self.record = record

    async def get_by_id(self, order_id: int) -> OrderRecord | None:
        if self.record.id == order_id:
            return self.record
        return None

    async def get_by_ib_order_id(self, _ib_order_id: str) -> OrderRecord | None:
        return None

    async def get_by_client_order_id(self, _client_order_id: str) -> OrderRecord | None:
        return None

    async def get_by_ib_perm_id(self, _perm_id: str) -> OrderRecord | None:
        return None

    async def update_fields(self, order_id: int, fields: dict[str, object]) -> OrderRecord | None:
        if self.record.id != order_id:
            return None
        for key, value in fields.items():
            setattr(self.record, key, value)
        return self.record

    async def aggregate_fill_metrics(self, _order_id: int):
        return None


class _ContextMatchRepository:
    def __init__(self, candidates: list[OrderRecord] | None = None) -> None:
        self.include_inactive_flags: list[bool] = []
        self._candidates = list(candidates or [])

    async def find_candidates_for_trade_match(
        self,
        *,
        symbols,
        account,
        side,
        event_time,
        window,
        limit,
        include_inactive,
    ):
        self.include_inactive_flags.append(bool(include_inactive))
        return list(self._candidates)

    async def find_commission_backfill_candidates(
        self,
        *,
        symbols,
        account,
        event_time,
        window,
        limit,
    ):
        return []


class _FlushRepository:
    def __init__(self, record: OrderRecord) -> None:
        self.record = record
        self.updated_payloads: list[dict[str, object]] = []

    async def update_fields(self, order_id: int, fields: dict[str, object]) -> OrderRecord | None:
        if self.record.id != order_id:
            return None
        self.updated_payloads.append(dict(fields))
        for key, value in fields.items():
            setattr(self.record, key, value)
        return self.record

    async def get_by_id(self, order_id: int) -> OrderRecord | None:
        if self.record.id == order_id:
            return self.record
        return None

    async def get_by_ib_order_id(self, _ib_order_id: str) -> OrderRecord | None:
        return None

    async def get_by_client_order_id(self, _client_order_id: str) -> OrderRecord | None:
        return None

    async def get_by_ib_perm_id(self, _perm_id: str) -> OrderRecord | None:
        return None


class _RefreshMetricsRepository(_FlushRepository):
    def __init__(self, record: OrderRecord, aggregated: dict[str, object] | None) -> None:
        super().__init__(record)
        self._aggregated = aggregated

    async def aggregate_fill_metrics(self, order_id: int):
        if self.record.id != order_id:
            return None
        return self._aggregated

    async def list_filled_orders_for_attribution(self, **_: object):
        return []


class _ExistingFillRefreshRepository(_RefreshMetricsRepository):
    def __init__(
        self,
        record: OrderRecord,
        fill: OrderFillRecord,
        aggregated: dict[str, object] | None,
    ) -> None:
        super().__init__(record, aggregated)
        self._fill = fill

    async def get_fill_by_exec_id(self, exec_id: str) -> OrderFillRecord | None:
        if exec_id == self._fill.exec_id:
            return self._fill
        return None

    async def update_fill_fields(self, exec_id: str, **fields: object):
        if exec_id != self._fill.exec_id:
            return None
        for key, value in fields.items():
            setattr(self._fill, key, value)
        return self._fill


class _ExistingCommissionBackfillRepository(_RefreshMetricsRepository):
    def __init__(
        self,
        record: OrderRecord,
        fill: OrderFillRecord,
        aggregated: dict[str, object] | None,
    ) -> None:
        super().__init__(record, aggregated)
        self._fill = fill
        self.updated_fill_payloads: list[dict[str, object]] = []

    async def get_by_ib_order_id(self, _ib_order_id: str):
        return None

    async def get_fill_by_exec_id(self, exec_id: str) -> OrderFillRecord | None:
        if exec_id == self._fill.exec_id:
            return self._fill
        return None

    async def update_fill_fields(self, exec_id: str, **fields: object):
        if exec_id != self._fill.exec_id:
            return None
        self.updated_fill_payloads.append(dict(fields))
        for key, value in fields.items():
            setattr(self._fill, key, value)
        return self._fill


class _Publisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message: dict[str, object]) -> int:
        self.messages.append((channel, dict(message)))
        return 1


@pytest.mark.asyncio
async def test_record_order_fill_does_not_move_existing_exec_between_orders() -> None:
    existing_fill = OrderFillRecord(
        order_id=101,
        exec_id="exec-1",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    service = OrderExecutionService(
        repository=_FillRepository(existing_fill),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(id=202, symbol="MNQ")
    update = TradeUpdate(
        ib_order_id="200",
        message={
            "fill": {
                "execution": {
                    "execId": "exec-1",
                    "time": "20260210 12:00:00",
                    "shares": 1,
                    "price": 100.0,
                    "symbol": "MNQ",
                }
            }
        },
    )

    changed, _, tracked, belongs_to_other_order = await service._record_order_fill(order, update)

    assert isinstance(changed, bool)
    assert tracked is True
    assert belongs_to_other_order is True


class _ApplyRepository(_FillRepository):
    async def get_by_ib_order_id(self, ib_order_id: str):
        return None

    async def aggregate_fill_metrics(self, order_id: int):  # pragma: no cover - not used in this scenario
        return None


class _TerminalGuardRepository(_ApplyRepository):
    async def insert_fill(self, record):  # pragma: no cover - guard
        raise AssertionError("insert_fill should not be called for stale terminal orders")


class _TerminalAllowRepository(_ApplyRepository):
    def __init__(self, fill: OrderFillRecord) -> None:
        super().__init__(fill)
        self.inserted: list[OrderFillRecord] = []

    async def insert_fill(self, record):
        self.inserted.append(record)
        return record, True


class _CachedCommissionAfterFillRepository:
    def __init__(self, record: OrderRecord) -> None:
        self.record = record
        self.fills: dict[str, OrderFillRecord] = {}
        self.updated_fill_payloads: list[dict[str, object]] = []

    async def get_by_ib_order_id(self, ib_order_id: str):
        if str(self.record.ib_order_id) == str(ib_order_id):
            return self.record
        return None

    async def get_by_id(self, order_id: int):
        if self.record.id == order_id:
            return self.record
        return None

    async def get_by_client_order_id(self, _client_order_id: str):
        return None

    async def get_by_ib_perm_id(self, _perm_id: str):
        return None

    async def get_fill_by_exec_id(self, exec_id: str) -> OrderFillRecord | None:
        return self.fills.get(exec_id)

    async def insert_fill(self, record: OrderFillRecord):
        self.fills[record.exec_id] = record
        return record, True

    async def update_fill_fields(self, exec_id: str, **fields: object):
        fill = self.fills.get(exec_id)
        if fill is None:
            return None
        self.updated_fill_payloads.append(dict(fields))
        for key, value in fields.items():
            setattr(fill, key, value)
        return fill

    async def aggregate_fill_metrics(self, order_id: int):
        if self.record.id != order_id:
            return None
        fills = [fill for fill in self.fills.values() if fill.order_id == order_id]
        if not fills:
            return None
        commission = sum(float(fill.commission or 0.0) for fill in fills if fill.commission is not None)
        realized = sum(float(fill.realized_pnl or 0.0) for fill in fills if fill.realized_pnl is not None)
        return {
            "filled_quantity": sum(float(fill.quantity or 0.0) for fill in fills),
            "avg_fill_price": fills[-1].price,
            "last_fill_price": fills[-1].price,
            "last_fill_time": fills[-1].fill_time,
            "commission": commission if commission else None,
            "realized_pnl": realized if realized else None,
            "pnl": realized if realized else None,
        }

    async def list_filled_orders_for_attribution(self, **_: object):
        return []


@pytest.mark.asyncio
async def test_cached_exec_commission_replays_after_fill_is_inserted() -> None:
    order = OrderRecord(
        id=9404,
        ib_order_id="404",
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
    )
    repository = _CachedCommissionAfterFillRepository(order)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    commission_first = TradeUpdate(
        ib_order_id=None,
        event_time=datetime.now(timezone.utc),
        message={
            "source": "commissionReportEvent",
            "commissionReport": {
                "execId": "exec-late-fill",
                "commission": 0.62,
                "currency": "USD",
            },
        },
    )
    fill_second = TradeUpdate(
        ib_order_id="404",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_quantity=1.0,
        last_fill_price=30556.5,
        avg_fill_price=30556.5,
        event_time=datetime.now(timezone.utc) + timedelta(seconds=1),
        message={
            "source": "execDetailsEvent",
            "contract": {"symbol": "MNQ", "secType": "FUT", "exchange": "CME"},
            "fill": {
                "execution": {
                    "execId": "exec-late-fill",
                    "orderId": 404,
                    "time": "20260623 00:10:03",
                    "shares": 1,
                    "price": 30556.5,
                    "cumQty": 1,
                    "avgPrice": 30556.5,
                    "symbol": "MNQ",
                }
            },
        },
    )

    assert await service.handle_trade_update(commission_first) is None
    updated = await service.handle_trade_update(fill_second)

    assert updated is not None
    assert repository.fills["exec-late-fill"].commission == pytest.approx(0.62)
    assert repository.fills["exec-late-fill"].commission_currency == "USD"
    assert updated.commission == pytest.approx(0.62)
    assert repository.updated_fill_payloads == [
        {"commission": 0.62, "currency": "USD", "commission_currency": "USD"}
    ]


@pytest.mark.asyncio
async def test_apply_trade_update_ignores_state_when_fill_exec_belongs_to_other_order() -> None:
    existing_fill = OrderFillRecord(
        order_id=101,
        exec_id="exec-1",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    service = OrderExecutionService(
        repository=_ApplyRepository(existing_fill),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    # Avoid background flush task noise; this test validates in-memory prediction path.
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(id=202, symbol="MNQ", status=OrderStatus.SUBMITTED, quantity=1.0)
    update = TradeUpdate(
        ib_order_id="202",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        message={
            "fill": {
                "execution": {
                    "execId": "exec-1",
                    "time": "20260210 12:00:00",
                    "shares": 1,
                    "price": 100.0,
                    "symbol": "MNQ",
                }
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.SUBMITTED
    assert updated.filled_quantity in (None, 0.0)


@pytest.mark.asyncio
async def test_apply_trade_update_ignores_new_exec_for_stale_terminal_order() -> None:
    existing_fill = OrderFillRecord(
        order_id=999,
        exec_id="other-exec",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    service = OrderExecutionService(
        repository=_TerminalGuardRepository(existing_fill),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=303,
        symbol="MNQ",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        executed_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        updated_at=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    update = TradeUpdate(
        ib_order_id="303",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        message={
            "fill": {
                "execution": {
                    "execId": "new-exec-for-other-order",
                    "time": "20260217 07:00:00",
                    "shares": 1,
                    "price": 101.0,
                    "symbol": "MNQ",
                }
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert updated.filled_quantity == 1.0


@pytest.mark.asyncio
async def test_apply_trade_update_allows_stale_terminal_fill_when_identifiers_match() -> None:
    existing_fill = OrderFillRecord(
        order_id=999,
        exec_id="other-exec",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    repository = _TerminalAllowRepository(existing_fill)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    reference = datetime.now(timezone.utc) - timedelta(minutes=10)
    order = OrderRecord(
        id=305,
        symbol="MNQ",
        ib_order_id="305",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        commission=1.2,
        realized_pnl=-1.0,
        pnl=-1.0,
        executed_at=reference,
        updated_at=reference,
    )
    update = TradeUpdate(
        ib_order_id="305",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        message={
            "fill": {
                "execution": {
                    "execId": "terminal-near-exec",
                    "time": reference.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1,
                    "price": 101.0,
                    "symbol": "MNQ",
                }
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert len(repository.inserted) == 1
    assert repository.inserted[0].exec_id == "terminal-near-exec"


@pytest.mark.asyncio
async def test_apply_trade_update_ignores_far_backfill_for_stale_terminal_order_even_without_trade_metrics() -> None:
    existing_fill = OrderFillRecord(
        order_id=999,
        exec_id="other-exec",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    service = OrderExecutionService(
        repository=_TerminalGuardRepository(existing_fill),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=304,
        symbol="MNQ",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        executed_at=datetime.now(timezone.utc) - timedelta(days=1),
        updated_at=datetime.now(timezone.utc) - timedelta(days=1),
        commission=None,
        realized_pnl=None,
        pnl=None,
    )
    update = TradeUpdate(
        ib_order_id="304",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        message={
            "fill": {
                "execution": {
                    "execId": "far-backfill-exec",
                    "time": "20260220 00:28:37",
                    "shares": 2,
                    "price": 6882.75,
                    "symbol": "MNQ",
                }
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert updated.filled_quantity == 1.0


def test_contextual_match_window_is_capped_to_hours() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._contextual_match_window = timedelta(days=2)  # type: ignore[attr-defined]
    context = service._extract_trade_match_context(
        TradeUpdate(
            ib_order_id=None,
            message={"contract": {"symbol": "MNQ"}},
            event_time=datetime.now(timezone.utc),
        )
    )
    assert context is not None

    windows = service._contextual_match_windows(context)

    assert windows
    assert max(windows) <= timedelta(hours=2)


def test_extract_execution_identifiers_only_uses_exec_id() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="29",
        message={
            "execId": "top-exec",
            "execution": {"execId": "exec-1", "permId": "749055353", "order_identifier": "29"},
            "fill": {
                "execution": {"execId": "exec-2", "permId": "749055353", "order_identifier": "29"},
                "commissionReport": {"execId": "exec-2", "permId": "749055353"},
            },
            "status": {"permId": "749055353", "order_identifier": "29"},
            "commissionReport": {"permId": "749055353"},
        },
    )

    identifiers = service._extract_execution_identifiers(update)

    assert identifiers == ("top-exec", "exec-1", "exec-2")


def test_empty_inactive_market_submission_result_is_unconfirmed() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    assert service._is_unconfirmed_empty_inactive_result(
        order_type=OrderType.MARKET,
        status=OrderStatus.INACTIVE,
        filled=0.0,
        remaining=0.0,
        avg_fill_price=None,
    )
    assert not service._is_unconfirmed_empty_inactive_result(
        order_type=OrderType.MARKET,
        status=OrderStatus.INACTIVE,
        filled=1.0,
        remaining=0.0,
        avg_fill_price=30458.0,
    )


def test_existing_empty_inactive_submission_ack_is_dropped() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(
        id=161,
        symbol="MNQ",
        side=OrderSide.SELL,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.INACTIVE,
        filled_quantity=0.0,
        remaining_quantity=0.0,
    )
    updates = {
        "status": OrderStatus.INACTIVE,
        "filled_quantity": 0.0,
        "remaining_quantity": 0.0,
        "avg_fill_price": None,
        "fill_price": None,
    }

    service._drop_unconfirmed_empty_inactive_update_fields(
        order,
        updates,
        latest_update=None,
    )

    assert updates == {"status": OrderStatus.SUBMITTED}


def test_empty_inactive_trade_update_without_commission_is_unconfirmed() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(
        id=125,
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
    )
    update = TradeUpdate(
        ib_order_id="22",
        status=OrderStatus.INACTIVE.value,
        filled=0.0,
        remaining=0.0,
        avg_fill_price=None,
        message={"source": "orderStatusEvent"},
    )

    assert service._is_unconfirmed_empty_inactive_update(order, update)


def test_empty_inactive_trade_update_with_commission_is_not_unconfirmed() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(
        id=126,
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
    )
    update = TradeUpdate(
        ib_order_id="25",
        status=OrderStatus.INACTIVE.value,
        filled=0.0,
        remaining=0.0,
        avg_fill_price=None,
        commission=0.62,
        message={"source": "orderStatusEvent", "commissionReport": {"commission": 0.62}},
    )

    assert not service._is_unconfirmed_empty_inactive_update(order, update)


def test_score_trade_match_candidate_prefers_newer_order_id_on_tie() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    event_time = datetime(2026, 2, 20, 0, 49, 0, tzinfo=timezone.utc)
    context = service._extract_trade_match_context(
        TradeUpdate(
            ib_order_id=None,
            event_time=event_time,
            avg_fill_price=6662.0,
            message={
                "contract": {"symbol": "MES"},
                "status": {"filled": 1, "remaining": 0, "avgFillPrice": 6662.0},
                "execution": {"time": "20260220 00:49:00", "shares": 1, "price": 6662.0},
            },
        )
    )
    assert context is not None

    older = OrderRecord(
        id=2394,
        symbol="MES",
        side=OrderSide.SELL,
        quantity=1.0,
        created_at=event_time,
        executed_at=event_time,
        avg_fill_price=6662.0,
    )
    newer = OrderRecord(
        id=2398,
        symbol="MES",
        side=OrderSide.SELL,
        quantity=1.0,
        created_at=event_time,
        executed_at=event_time,
        avg_fill_price=6662.0,
    )

    older_score = service._score_trade_match_candidate(
        older,
        context,
        ["MES"],
        None,
        timedelta(minutes=5),
    )
    newer_score = service._score_trade_match_candidate(
        newer,
        context,
        ["MES"],
        None,
        timedelta(minutes=5),
    )

    assert older_score is not None
    assert newer_score is not None
    assert newer_score < older_score


@pytest.mark.asyncio
async def test_record_order_fill_does_not_reassign_existing_exec_only_by_target_broker_ids() -> None:
    fill = OrderFillRecord(
        order_id=448,
        exec_id="exec-reassign",
        fill_time=datetime(2026, 2, 18, 12, 15, 18, tzinfo=timezone.utc),
        quantity=1.0,
        price=6897.5,
        commission=None,
    )
    existing = OrderRecord(
        id=448,
        symbol="MES",
        status=OrderStatus.FILLED,
        ib_order_id=None,
        ib_perm_id=None,
        created_at=datetime(2026, 2, 17, 14, 29, 9, tzinfo=timezone.utc),
        executed_at=datetime(2026, 2, 18, 12, 15, 18, tzinfo=timezone.utc),
    )
    target = OrderRecord(
        id=455,
        symbol="MES",
        status=OrderStatus.FILLED,
        ib_order_id="13",
        ib_perm_id="749055308",
        created_at=datetime(2026, 2, 18, 12, 15, 17, tzinfo=timezone.utc),
        executed_at=datetime(2026, 2, 18, 12, 15, 18, tzinfo=timezone.utc),
    )
    repository = _FillReassignRepository(fill, existing, target)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    async def _noop_refresh(*_: object, **__: object) -> None:
        return None

    service._refresh_order_metrics = _noop_refresh  # type: ignore[method-assign]

    update = TradeUpdate(
        ib_order_id="13",
        message={"fill": {"execution": {"execId": "exec-reassign", "time": "20260218 12:15:18", "symbol": "MES"}}},
    )

    changed, _, tracked, belongs_to_other_order = await service._record_order_fill(target, update)

    assert isinstance(changed, bool)
    assert tracked is True
    assert belongs_to_other_order is True
    assert repository.move_calls == []


@pytest.mark.asyncio
async def test_empty_inactive_market_update_without_commission_is_ignored() -> None:
    service = OrderExecutionService(
        repository=_ApplyWithAggregatedFillRepository(None),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    order = OrderRecord(
        id=7210,
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
        remaining_quantity=0.0,
        created_at=datetime(2026, 6, 2, 0, 20, 10, tzinfo=timezone.utc),
        order_timestamp=datetime(2026, 6, 2, 0, 20, 10, tzinfo=timezone.utc),
    )
    update = TradeUpdate(
        ib_order_id="5414",
        status="Inactive",
        filled=0.0,
        remaining=0.0,
        event_time=datetime(2026, 6, 2, 0, 20, 10, tzinfo=timezone.utc),
        message={
            "source": "orderStatusEvent",
            "contract": {"symbol": "MNQ"},
            "status": {"status": "Inactive", "filled": 0.0, "remaining": 0.0},
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.SUBMITTED
    assert updated.filled_quantity is None
    assert updated.remaining_quantity == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_finalise_submission_drops_empty_inactive_ack() -> None:
    order = OrderRecord(
        id=7211,
        symbol="MNQ",
        side=OrderSide.SELL,
        action="SELL",
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.PENDING_SUBMIT,
        created_at=datetime(2026, 6, 26, 9, 55, 6, tzinfo=timezone.utc),
        order_timestamp=datetime(2026, 6, 26, 9, 55, 6, tzinfo=timezone.utc),
    )
    repository = _FlushRepository(order)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    updated = await service._finalise_submission(  # noqa: SLF001
        order,
        OrderSubmission(
            symbol="MNQ",
            side=OrderSide.SELL,
            quantity=1.0,
            order_type=OrderType.MARKET,
            sec_type="FUT",
            exchange="CME",
        ),
        OrderResult(
            order_id=29,
            status="Inactive",
            filled=0.0,
            remaining=0.0,
            avg_fill_price=None,
            contract={},
        ),
        "FUT",
        "CME",
        "DAY",
    )

    assert repository.updated_payloads
    assert repository.updated_payloads[-1]["status"] == OrderStatus.SUBMITTED
    assert "filled_quantity" not in repository.updated_payloads[-1]
    assert "remaining_quantity" not in repository.updated_payloads[-1]
    assert updated.status == OrderStatus.SUBMITTED
    assert updated.filled_quantity is None
    assert updated.remaining_quantity is None


@pytest.mark.asyncio
async def test_empty_inactive_update_does_not_include_inactive_context_matches() -> None:
    repository = _ContextMatchRepository()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="5752",
        status="Inactive",
        filled=0.0,
        remaining=0.0,
        event_time=datetime(2026, 6, 11, 6, 5, 10, tzinfo=timezone.utc),
        message={
            "source": "orderStatusEvent",
            "contract": {"symbol": "MNQ"},
            "order": {"action": "SELL", "totalQuantity": 1.0, "account": "DU9956252"},
            "status": {"status": "Inactive", "filled": 0.0, "remaining": 0.0},
        },
    )

    matched = await service._match_order_by_context(update)  # noqa: SLF001

    assert matched is None
    assert repository.include_inactive_flags == []


@pytest.mark.asyncio
async def test_record_order_fill_does_not_reassign_existing_exec_with_side_mismatch() -> None:
    fill = OrderFillRecord(
        order_id=880,
        exec_id="exec-reassign-mismatch",
        fill_time=datetime(2026, 2, 20, 0, 49, 0, tzinfo=timezone.utc),
        quantity=2.0,
        price=6886.5,
        commission=1.24,
    )
    existing = OrderRecord(
        id=880,
        symbol="MES",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        ib_order_id=None,
        ib_perm_id=None,
        created_at=datetime(2026, 2, 17, 5, 40, 58, tzinfo=timezone.utc),
        executed_at=datetime(2026, 2, 20, 0, 49, 0, tzinfo=timezone.utc),
    )
    target = OrderRecord(
        id=901,
        symbol="MES",
        side=OrderSide.BUY,
        status=OrderStatus.FILLED,
        ib_order_id="22",
        ib_perm_id="1366840675",
        created_at=datetime(2026, 2, 20, 0, 48, 59, tzinfo=timezone.utc),
        executed_at=datetime(2026, 2, 20, 0, 49, 1, tzinfo=timezone.utc),
    )
    repository = _FillReassignRepository(fill, existing, target)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    async def _noop_refresh(*_: object, **__: object) -> None:
        return None

    service._refresh_order_metrics = _noop_refresh  # type: ignore[method-assign]

    update = TradeUpdate(
        ib_order_id="22",
        message={"fill": {"execution": {"execId": "exec-reassign-mismatch", "time": "20260220 00:49:00", "symbol": "MES"}}},
    )

    changed, _, tracked, belongs_to_other_order = await service._record_order_fill(target, update)

    assert changed is False
    assert tracked is True
    assert belongs_to_other_order is True
    assert repository.move_calls == []


@pytest.mark.asyncio
async def test_apply_trade_update_does_not_estimate_metrics_without_ib_payload() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=9001,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
        raw_payload={"metadata": {"close_position": True, "entry_price": 25017.81}},
    )
    update = TradeUpdate(
        ib_order_id="64",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        avg_fill_price=24957.25,
        event_time=datetime.now(timezone.utc),
        message={},
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert updated.commission is None
    assert updated.realized_pnl is None
    assert updated.pnl is None


@pytest.mark.asyncio
async def test_apply_trade_update_accumulates_partial_commission_reports_by_exec_id() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=9011,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.FILLED,
        quantity=4.0,
        filled_quantity=4.0,
        remaining_quantity=0.0,
    )
    first = TradeUpdate(
        ib_order_id="9011",
        status="Filled",
        event_time=datetime.now(timezone.utc),
        message={
            "commissionReport": {
                "execId": "exec-close-1",
                "commission": 0.62,
                "realizedPNL": 32.01,
            }
        },
    )
    second = TradeUpdate(
        ib_order_id="9011",
        status="Filled",
        event_time=datetime.now(timezone.utc) + timedelta(seconds=1),
        message={
            "commissionReport": {
                "execId": "exec-close-2",
                "commission": 1.86,
                "realizedPNL": 258.03,
            }
        },
    )
    duplicate_second = TradeUpdate(
        ib_order_id="9011",
        status="Filled",
        event_time=datetime.now(timezone.utc) + timedelta(seconds=2),
        message={
            "commissionReport": {
                "execId": "exec-close-2",
                "commission": 1.86,
                "realizedPNL": 258.03,
            }
        },
    )

    after_first = await service._apply_trade_update(order, first)
    after_second = await service._apply_trade_update(after_first, second)
    after_duplicate = await service._apply_trade_update(after_second, duplicate_second)

    assert after_first.realized_pnl == pytest.approx(32.01)
    assert after_first.commission == pytest.approx(0.62)
    assert after_second.realized_pnl == pytest.approx(290.04)
    assert after_second.commission == pytest.approx(2.48)
    assert after_second.pnl == pytest.approx(290.04)
    assert after_duplicate.realized_pnl == pytest.approx(290.04)
    assert after_duplicate.commission == pytest.approx(2.48)
    assert after_duplicate.pnl == pytest.approx(290.04)


@pytest.mark.asyncio
async def test_apply_trade_update_backfills_existing_fill_metrics_from_commission_report() -> None:
    order = OrderRecord(
        id=9022,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        remaining_quantity=0.0,
        avg_fill_price=29244.0,
    )
    fill = OrderFillRecord(
        id=77,
        order_id=9022,
        exec_id="exec-commission-1",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=29244.0,
        commission=None,
        realized_pnl=None,
        currency=None,
        commission_currency=None,
        pnl_currency=None,
        price_multiplier=1.0,
        source_hash="hash-77",
        created_at=datetime.now(timezone.utc),
    )
    aggregated = {
        "filled_quantity": 1.0,
        "avg_price": 29244.0,
        "costs_total": 0.62,
        "realized_pnl": 83.75,
        "last_fill_time": fill.fill_time,
        "last_fill_price": 29244.0,
    }
    repository = _ExistingCommissionBackfillRepository(order, fill, aggregated)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    service._refresh_trade_attribution_if_needed = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    service._refresh_order_display_labels = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    update = TradeUpdate(
        ib_order_id="9022",
        status="Filled",
        event_time=datetime.now(timezone.utc),
        commission=0.62,
        realized_pnl=83.75,
        message={
            "commissionReport": {
                "execId": "exec-commission-1",
                "commission": 0.62,
                "realizedPNL": 83.75,
                "currency": "USD",
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert repository.updated_fill_payloads == [
        {"commission": 0.62, "realized_pnl": 83.75, "currency": "USD", "commission_currency": "USD"}
    ]
    assert updated.commission == pytest.approx(0.62)
    assert updated.realized_pnl == pytest.approx(83.75)
    assert updated.pnl == pytest.approx(83.75)


@pytest.mark.asyncio
async def test_exit_order_zero_realized_report_does_not_overwrite_existing_pnl() -> None:
    order = OrderRecord(
        id=9023,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        remaining_quantity=0.0,
        avg_fill_price=30800.75,
        realized_pnl=-109.24,
        pnl=-109.24,
        commission=None,
        position_effect="CLOSE",
        ib_open_close="C",
    )
    fill = OrderFillRecord(
        id=78,
        order_id=9023,
        exec_id="exec-zero-realized-close",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=30800.75,
        commission=None,
        realized_pnl=None,
        currency=None,
        commission_currency=None,
        pnl_currency=None,
        price_multiplier=2.0,
        source_hash="hash-78",
        created_at=datetime.now(timezone.utc),
    )
    aggregated = {
        "filled_quantity": 1.0,
        "avg_price": 30800.75,
        "costs_total": 0.62,
        "realized_pnl": 0.0,
        "last_fill_time": fill.fill_time,
        "last_fill_price": 30800.75,
    }
    repository = _ExistingCommissionBackfillRepository(order, fill, aggregated)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    service._refresh_trade_attribution_if_needed = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    service._refresh_order_display_labels = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    update = TradeUpdate(
        ib_order_id="9023",
        status="Filled",
        event_time=datetime.now(timezone.utc),
        realized_pnl=0.0,
        message={
            "commissionReport": {
                "execId": "exec-zero-realized-close",
                "commission": 0.62,
                "realizedPNL": 0.0,
                "currency": "USD",
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert repository.updated_fill_payloads == [
        {"commission": 0.62, "currency": "USD", "commission_currency": "USD"}
    ]
    assert updated.commission == pytest.approx(0.62)
    assert updated.realized_pnl == pytest.approx(-109.24)
    assert updated.pnl == pytest.approx(-109.24)


def test_extract_execution_fill_ignores_zero_commission_report_values() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="5837",
        status="Filled",
        message={
            "fill": {
                "execution": {
                    "execId": "0000e1a7.6a434733.01.01",
                    "time": "20260615 03:17:11",
                    "shares": 1,
                    "price": 30214.25,
                    "permId": "1527727119",
                    "symbol": "MNQ",
                },
                "commissionReport": {
                    "execId": "",
                    "commission": 0.0,
                    "currency": "USD",
                    "realizedPNL": 0.0,
                },
            }
        },
    )

    fill = service._extract_execution_fill(update)  # noqa: SLF001

    assert fill is not None
    assert fill.exec_id == "0000e1a7.6a434733.01.01"
    assert fill.commission is None
    assert fill.realized_pnl is None
    assert fill.currency is None


def test_extract_execution_fill_ignores_zero_commission_when_bound_to_execution() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="211",
        status="Filled",
        message={
            "execution": {
                "execId": "0000e1a7.6a4b927b.01.01",
                "time": "2026-06-22 13:05:08+00:00",
                "shares": 1,
                "price": 30854.75,
                "permId": "848900867",
                "symbol": "MNQ",
            },
            "commissionReport": {
                "commission": 0.0,
                "realizedPNL": 0.0,
                "yield": 0.0,
                "yieldRedemptionDate": 0,
            },
        },
    )

    fill = service._extract_execution_fill(update)  # noqa: SLF001

    assert fill is not None
    assert fill.exec_id == "0000e1a7.6a4b927b.01.01"
    assert fill.commission is None
    assert fill.realized_pnl is None


def test_extract_execution_fill_keeps_commission_but_ignores_zero_realized_value() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="5837",
        status="Filled",
        message={
            "fill": {
                "execution": {
                    "execId": "0000e1a7.6a434733.01.01",
                    "time": "20260615 03:17:11",
                    "shares": 1,
                    "price": 30214.25,
                    "permId": "1527727119",
                    "symbol": "MNQ",
                },
                "commissionReport": {
                    "execId": "0000e1a7.6a434733.01.01",
                    "commission": 0.62,
                    "currency": "USD",
                    "realizedPNL": 0.0,
                },
            }
        },
    )

    fill = service._extract_execution_fill(update)  # noqa: SLF001

    assert fill is not None
    assert fill.commission == pytest.approx(0.62)
    assert fill.realized_pnl is None
    assert fill.currency == "USD"


@pytest.mark.asyncio
async def test_apply_trade_update_recovers_from_inactive_when_fill_signal_present() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=2399,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
    )
    update = TradeUpdate(
        ib_order_id="2399",
        status="Inactive",
        filled=1.0,
        remaining=0.0,
        avg_fill_price=6662.0,
        last_fill_quantity=1.0,
        event_time=datetime.now(timezone.utc),
        message={},
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert updated.filled_quantity == 1.0
    assert updated.remaining_quantity == 0.0


@pytest.mark.asyncio
async def test_apply_trade_update_does_not_resurrect_auto_inactive_zombie_order() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=2400,
        symbol="M2K",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
        rejection_reason="Auto-inactive: zombie order (no broker ID)",
    )
    update = TradeUpdate(
        ib_order_id="2400",
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        event_time=datetime.now(timezone.utc),
        message={},
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.SUBMITTED
    assert updated.rejection_reason == "Auto-inactive: zombie order (no broker ID)"


@pytest.mark.asyncio
async def test_apply_trade_update_recovers_from_cancelled_when_fill_signal_present() -> None:
    service = OrderExecutionService(
        repository=_MinimalApplyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=2400,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.CANCELLED,
        quantity=1.0,
    )
    update = TradeUpdate(
        ib_order_id="2400",
        status="Cancelled",
        filled=1.0,
        remaining=0.0,
        avg_fill_price=6662.0,
        last_fill_quantity=1.0,
        event_time=datetime.now(timezone.utc),
        message={},
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert updated.filled_quantity == 1.0
    assert updated.remaining_quantity == 0.0


@pytest.mark.asyncio
async def test_apply_trade_update_recovers_from_inactive_using_persisted_fill_metrics() -> None:
    fill_time = datetime.now(timezone.utc)
    service = OrderExecutionService(
        repository=_ApplyWithAggregatedFillRepository(
            {
                "filled_quantity": 1.0,
                "avg_price": 7535.75,
                "costs_total": 0.62,
                "realized_pnl": None,
                "last_fill_time": fill_time,
                "last_fill_price": 7535.75,
            }
        ),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=2401,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
    )
    update = TradeUpdate(
        ib_order_id="2401",
        status="Inactive",
        filled=0.0,
        remaining=0.0,
        event_time=fill_time + timedelta(seconds=1),
        message={"source": "orderStatusEvent"},
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert updated.filled_quantity == 1.0
    assert updated.remaining_quantity == 0.0
    assert updated.avg_fill_price == pytest.approx(7535.75)
    assert updated.commission == pytest.approx(0.62)


@pytest.mark.asyncio
async def test_flush_defers_transient_inactive_until_grace_window() -> None:
    record = OrderRecord(
        id=3001,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
    )
    repository = _FlushRepository(record)
    publisher = _Publisher()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    service._schedule_deferred_terminal_flush = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    inactive_update = TradeUpdate(
        ib_order_id="3001",
        status="Inactive",
        event_time=datetime.now(timezone.utc),
        message={"source": "orderStatusEvent"},
    )
    await service._buffer_order_update(  # noqa: SLF001
        record,
        {"status": OrderStatus.INACTIVE},
        inactive_update.event_time or datetime.now(timezone.utc),
        inactive_update,
    )

    await service._flush_order_updates()  # noqa: SLF001

    assert repository.updated_payloads == []
    assert publisher.messages == []
    assert 3001 in service._deferred_terminal_updates  # noqa: SLF001


@pytest.mark.asyncio
async def test_ib_rejected_order_status_publishes_notification_alert() -> None:
    record = OrderRecord(
        id=3021,
        command_id="intent-3021",
        ib_order_id="8812",
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
        strategy="spec-deployment:8",
        strategy_name="TrendTracker 2.1 Pro",
        metrics_owner_id="spec-deployment:8",
        deployment_id=8,
        decision_trace_id="spec-corr-8-signal-abc",
        local_symbol="MNQU6",
    )
    repository = _FlushRepository(record)
    publisher = _Publisher()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    event_time = datetime.now(timezone.utc)
    await service._buffer_order_update(  # noqa: SLF001
        record,
        {
            "status": OrderStatus.REJECTED,
            "rejection_reason": "IB error 201: Order rejected",
        },
        event_time,
        TradeUpdate(
            ib_order_id="8812",
            status="Rejected",
            rejection_reason="IB error 201: Order rejected",
            event_time=event_time,
            message={"source": "orderStatusEvent"},
        ),
    )
    await service._flush_order_updates()  # noqa: SLF001

    status_events = [message for channel, message in publisher.messages if channel == "orders.status"]
    assert len(status_events) == 1
    notification = next(payload for channel, payload in publisher.messages if channel == "notifications")
    assert notification["level"] == "error"
    assert notification["category"] == "orders"
    assert notification["metadata"]["event"] == "orders.ib_rejected"
    assert notification["metadata"]["orderId"] == 3021
    assert notification["metadata"]["decisionTraceId"] == "spec-corr-8-signal-abc"
    assert "rejected by IB" in notification["message"]
    risk_alert = next(payload for channel, payload in publisher.messages if channel == "risk.alert")
    assert risk_alert["rule_id"] == "orders.ib.rejected"
    assert risk_alert["created_at"] == risk_alert["timestamp"]
    assert risk_alert["created_at"] == notification["created_at"]
    assert risk_alert["metrics"]["intentId"] == "intent-3021"


@pytest.mark.asyncio
async def test_flush_drops_expired_empty_inactive_market_update_without_commission() -> None:
    record = OrderRecord(
        id=3011,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.SUBMITTED,
        order_type=OrderType.MARKET,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
        ib_order_id="5752",
    )
    repository = _FlushRepository(record)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    event_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    inactive_update = TradeUpdate(
        ib_order_id="5752",
        status="Inactive",
        filled=0.0,
        remaining=0.0,
        event_time=event_time,
        message={
            "source": "orderStatusEvent",
            "status": {"status": "Inactive", "filled": 0.0, "remaining": 0.0},
        },
    )

    await service._buffer_order_update(  # noqa: SLF001
        record,
        {
            "status": OrderStatus.INACTIVE,
            "filled_quantity": 0.0,
            "remaining_quantity": 0.0,
        },
        event_time,
        inactive_update,
    )
    await service._flush_order_updates()  # noqa: SLF001

    assert repository.updated_payloads == []
    assert record.status == OrderStatus.SUBMITTED


@pytest.mark.asyncio
async def test_flush_drops_expired_empty_inactive_market_update_with_string_order_type_without_commission() -> None:
    record = OrderRecord(
        id=3012,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        order_type="MKT",  # type: ignore[arg-type]
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
        ib_order_id="5963",
    )
    repository = _FlushRepository(record)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    event_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    inactive_update = TradeUpdate(
        ib_order_id="5963",
        status="Inactive",
        filled=0.0,
        remaining=0.0,
        event_time=event_time,
        message={
            "source": "orderStatusEvent",
            "status": {"status": "Inactive", "filled": 0.0, "remaining": 0.0},
        },
    )

    await service._buffer_order_update(  # noqa: SLF001
        record,
        {
            "status": OrderStatus.INACTIVE,
            "filled_quantity": 0.0,
            "remaining_quantity": 0.0,
        },
        event_time,
        inactive_update,
    )
    await service._flush_order_updates()  # noqa: SLF001

    assert repository.updated_payloads == []
    assert record.status == OrderStatus.SUBMITTED


@pytest.mark.asyncio
async def test_flush_drops_expired_empty_inactive_market_update_when_commission_exists() -> None:
    record = OrderRecord(
        id=3013,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.SUBMITTED,
        order_type=OrderType.MARKET,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
        commission=0.62,
        ib_order_id="5753",
    )
    repository = _FlushRepository(record)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    event_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    inactive_update = TradeUpdate(
        ib_order_id="5753",
        status="Inactive",
        filled=0.0,
        remaining=0.0,
        event_time=event_time,
        message={
            "source": "orderStatusEvent",
            "status": {"status": "Inactive", "filled": 0.0, "remaining": 0.0},
        },
    )

    await service._buffer_order_update(  # noqa: SLF001
        record,
        {
            "status": OrderStatus.INACTIVE,
            "filled_quantity": 0.0,
            "remaining_quantity": 0.0,
        },
        event_time,
        inactive_update,
    )
    await service._flush_order_updates()  # noqa: SLF001

    assert repository.updated_payloads == []
    assert record.status == OrderStatus.SUBMITTED


@pytest.mark.asyncio
async def test_flush_merges_inactive_then_fill_into_single_filled_publication() -> None:
    record = OrderRecord(
        id=3002,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
    )
    repository = _FlushRepository(record)
    publisher = _Publisher()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    service._schedule_deferred_terminal_flush = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    inactive_time = datetime.now(timezone.utc)
    await service._buffer_order_update(  # noqa: SLF001
        record,
        {"status": OrderStatus.INACTIVE},
        inactive_time,
        TradeUpdate(
            ib_order_id="3002",
            status="Inactive",
            event_time=inactive_time,
            message={"source": "orderStatusEvent"},
        ),
    )
    await service._flush_order_updates()  # noqa: SLF001

    fill_time = inactive_time + timedelta(milliseconds=300)
    await service._buffer_order_update(  # noqa: SLF001
        record,
        {
            "status": OrderStatus.FILLED,
            "filled_quantity": 1.0,
            "remaining_quantity": 0.0,
        },
        fill_time,
        TradeUpdate(
            ib_order_id="3002",
            filled=1.0,
            remaining=0.0,
            last_fill_quantity=1.0,
            event_time=fill_time,
            message={"source": "execDetailsEvent", "execution": {"shares": 1}},
        ),
    )
    await service._flush_order_updates()  # noqa: SLF001

    assert repository.record.status == OrderStatus.FILLED
    assert [payload.get("status") for payload in repository.updated_payloads] == [OrderStatus.FILLED]
    status_events = [message for channel, message in publisher.messages if channel == "orders.status"]
    assert len(status_events) == 1
    assert status_events[0]["status"] == OrderStatus.FILLED.value


@pytest.mark.asyncio
async def test_flush_keeps_market_inactive_deferred_long_enough_for_fill_recovery() -> None:
    record = OrderRecord(
        id=3003,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        order_type=OrderType.MARKET,
        quantity=1.0,
    )
    repository = _FlushRepository(record)
    publisher = _Publisher()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]
    service._schedule_deferred_terminal_flush = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    inactive_time = datetime.now(timezone.utc)
    await service._buffer_order_update(  # noqa: SLF001
        record,
        {"status": OrderStatus.INACTIVE},
        inactive_time,
        TradeUpdate(
            ib_order_id="3003",
            status="Inactive",
            event_time=inactive_time,
            message={"source": "orderStatusEvent"},
        ),
    )
    await service._flush_order_updates()  # noqa: SLF001

    deferred = service._deferred_terminal_updates[3003]  # noqa: SLF001
    assert deferred.ready_at >= inactive_time + timedelta(seconds=2.9)

    fill_time = inactive_time + timedelta(seconds=1.5)
    await service._buffer_order_update(  # noqa: SLF001
        record,
        {
            "status": OrderStatus.FILLED,
            "filled_quantity": 1.0,
            "remaining_quantity": 0.0,
        },
        fill_time,
        TradeUpdate(
            ib_order_id="3003",
            filled=1.0,
            remaining=0.0,
            last_fill_quantity=1.0,
            event_time=fill_time,
            message={"source": "execDetailsEvent", "execution": {"shares": 1}},
        ),
    )
    await service._flush_order_updates()  # noqa: SLF001

    assert repository.record.status == OrderStatus.FILLED
    assert [payload.get("status") for payload in repository.updated_payloads] == [OrderStatus.FILLED]
    status_events = [message for channel, message in publisher.messages if channel == "orders.status"]
    assert len(status_events) == 1
    assert status_events[0]["status"] == OrderStatus.FILLED.value


@pytest.mark.asyncio
async def test_refresh_order_metrics_promotes_inactive_filled_order_to_filled() -> None:
    fill_time = datetime.now(timezone.utc)
    record = OrderRecord(
        id=5358,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.INACTIVE,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
    )
    repository = _RefreshMetricsRepository(
        record,
        {
            "filled_quantity": 1.0,
            "avg_price": 27110.75,
            "costs_total": None,
            "realized_pnl": None,
            "last_fill_time": fill_time,
        },
    )
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    await service._refresh_order_metrics(record.id)  # noqa: SLF001

    assert repository.record.status == OrderStatus.FILLED
    assert repository.record.filled_quantity == 1.0
    assert repository.record.remaining_quantity == 0.0
    assert repository.updated_payloads
    assert any(
        payload.get("status") == OrderStatus.FILLED for payload in repository.updated_payloads
    )


@pytest.mark.asyncio
async def test_duplicate_fill_replay_refreshes_stale_inactive_parent_order() -> None:
    fill_time = datetime.now(timezone.utc)
    record = OrderRecord(
        id=6085,
        symbol="MES",
        sec_type="FUT",
        side=OrderSide.SELL,
        action="SELL",
        status=OrderStatus.INACTIVE,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
        ib_order_id="4466",
        ib_perm_id="1424749794",
        order_timestamp=fill_time,
        executed_at=fill_time,
    )
    fill = OrderFillRecord(
        id=19864,
        order_id=6085,
        exec_id="0000e1a7.69fe3fa1.01.01",
        fill_time=fill_time,
        quantity=1.0,
        price=7396.75,
    )
    repository = _ExistingFillRefreshRepository(
        record,
        fill,
        {
            "filled_quantity": 1.0,
            "avg_price": 7396.75,
            "costs_total": None,
            "realized_pnl": None,
            "last_fill_time": fill_time,
            "last_fill_price": 7396.75,
        },
    )
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="4466",
        status="Inactive",
        message={
            "fill": {
                "execution": {
                    "execId": "0000e1a7.69fe3fa1.01.01",
                    "time": fill_time.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1,
                    "price": 7396.75,
                    "side": "SLD",
                    "permId": "1424749794",
                    "symbol": "MES",
                }
            }
        },
    )

    changed, _, tracked, belongs_to_other_order = await service._record_order_fill(record, update)

    assert isinstance(changed, bool)
    assert tracked is True
    assert belongs_to_other_order is False
    assert repository.record.status == OrderStatus.FILLED
    assert repository.record.filled_quantity == 1.0
    assert any(
        payload.get("status") == OrderStatus.FILLED for payload in repository.updated_payloads
    )


@pytest.mark.asyncio
async def test_cancel_record_without_identifier_persists_rejection_reason() -> None:
    order = OrderRecord(
        id=3001,
        symbol="MNQ",
        status=OrderStatus.SUBMITTED,
        order_type=OrderType.MARKET,
        quantity=1.0,
    )
    repository = _CancelRepository(order)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    async def _fake_ib_client():
        return object()

    service._ensure_ib_client = _fake_ib_client  # type: ignore[method-assign]

    updated = await service._cancel_record(
        order,
        reason="market_auto_timeout",
        wait_for_identifier=False,
    )

    assert updated.status == OrderStatus.API_CANCELLED
    assert updated.rejection_reason == "market_auto_timeout"


def test_normalize_symbol_maps_mk_aliases_to_m2k() -> None:
    assert OrderExecutionService._normalize_symbol_for_match("MK") == "M2K"
    assert OrderExecutionService._normalize_symbol_for_match("MKH6") == "M2K"


@pytest.mark.asyncio
async def test_match_order_by_context_includes_inactive_for_fill_signal() -> None:
    repository = _ContextMatchRepository()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    now = datetime.now(timezone.utc)
    exec_time = now.strftime("%Y%m%d %H:%M:%S")
    update = TradeUpdate(
        ib_order_id="278",
        status="Submitted",
        event_time=now,
        message={
            "contract": {"symbol": "MES"},
            "fill": {"execution": {"execId": "exec-new", "time": exec_time, "shares": 1}},
        },
    )

    matched = await service._match_order_by_context(update)

    assert matched is None
    assert repository.include_inactive_flags
    assert all(repository.include_inactive_flags)


@pytest.mark.asyncio
async def test_match_order_by_context_skips_filled_candidates_for_realtime_fill_updates() -> None:
    base_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    filled = OrderRecord(
        id=4101,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        remaining_quantity=0.0,
        created_at=base_time,
        executed_at=base_time + timedelta(seconds=3),
        avg_fill_price=29355.0,
    )
    inactive = OrderRecord(
        id=4102,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.INACTIVE,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
        created_at=base_time,
        updated_at=base_time + timedelta(seconds=5),
    )
    repository = _ContextMatchRepository([filled, inactive])
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="5104",
        filled=1.0,
        last_fill_quantity=1.0,
        last_fill_price=29355.0,
        event_time=base_time + timedelta(seconds=6),
        message={
            "source": "execDetailsEvent",
            "contract": {"symbol": "MNQ"},
            "execution": {
                "execId": "0000e1a7.6a1655c6.01.01",
                "time": "20260521 02:00:06",
                "shares": 1,
                "price": 29355.0,
                "side": "BOT",
            },
        },
    )

    matched = await service._match_order_by_context(update)

    assert matched is not None
    assert matched.id == 4102


@pytest.mark.asyncio
async def test_match_order_by_context_skips_stale_inactive_candidates_without_identifiers() -> None:
    stale_inactive = OrderRecord(
        id=4201,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.INACTIVE,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=0.0,
        created_at=datetime(2026, 5, 21, 1, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 5, 21, 1, 5, tzinfo=timezone.utc),
    )
    repository = _ContextMatchRepository([stale_inactive])
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="5104",
        filled=1.0,
        last_fill_quantity=1.0,
        last_fill_price=29355.0,
        event_time=datetime(2026, 5, 21, 2, 0, 6, tzinfo=timezone.utc),
        message={
            "source": "execDetailsEvent",
            "contract": {"symbol": "MNQ"},
            "execution": {
                "execId": "0000e1a7.6a1655c6.01.01",
                "time": "20260521 02:00:06",
                "shares": 1,
                "price": 29355.0,
                "side": "BOT",
            },
        },
    )

    matched = await service._match_order_by_context(update)

    assert matched is None
