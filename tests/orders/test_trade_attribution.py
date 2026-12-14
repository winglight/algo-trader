from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.trade_attribution import (
    FilledOrderSnapshot,
    build_close_order_attributions,
)
from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSource, OrderStatus, OrderType, PositionEffect
from src.orders.service import OrderExecutionService, OrderSubmission


def _dt(hour: int, minute: int) -> datetime:
    return datetime(2026, 4, 24, hour, minute, tzinfo=timezone.utc)


def test_short_close_order_is_linked_to_latest_short_entry() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=5350,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=1.0,
            executed_at=_dt(1, 33),
            realized_pnl=None,
            strategy_id="18",
            strategy_name="Short18",
        ),
        FilledOrderSnapshot(
            order_id=5353,
            symbol="MNQ",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(1, 38),
            realized_pnl=-25.74,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["5353"]
    assert attribution.position_side == "Short"
    assert attribution.opened_at == _dt(1, 33)
    assert attribution.strategy_ids == ["18"]
    assert attribution.strategy_names == ["Short18"]
    assert len(attribution.entry_links) == 1
    assert attribution.entry_links[0].order_id == "5350"
    assert attribution.entry_links[0].quantity == 1.0


@pytest.mark.asyncio
async def test_exit_cleanup_uses_owned_orders_and_requires_a_terminal_result() -> None:
    matched = OrderRecord(id=1, adapter_id='ibkr_paper', adapter_order_id='native-1', symbol='MNQ',
        account='DU1', side=OrderSide.BUY, status=OrderStatus.SUBMITTED, sec_type='FUT',
        position_effect=PositionEffect.CLOSE, contract_fingerprint='conid:770561201')
    repository = SimpleNamespace(list_open_orders=AsyncMock(return_value=[matched,
        replace(matched, id=2, account='DU2'), replace(matched, id=3, adapter_id='other'),
        replace(matched, id=4, side=OrderSide.SELL), replace(matched, id=5, contract_fingerprint='conid:99'),
        replace(matched, id=6, metrics_owner_id='delivery:separate-lot'), replace(matched, id=7, sec_type='OPT')]))
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())
    service._active_adapter_identity = AsyncMock(return_value=('ibkr_paper', 'PAPER'))
    service._cancel_record = AsyncMock(side_effect=[matched, replace(matched, status=OrderStatus.API_CANCELLED)])
    service._ensure_ib_client = AsyncMock(side_effect=AssertionError('Unexpected broker result read'))

    scope = dict(symbol='MNQ', account='DU1', side=OrderSide.BUY, contract_id=770561201)
    pending = await service.cancel_matching_broker_exit_orders(**scope)
    assert pending.cancelled == 0 and pending.failed == [('native-1', 'exit_cancellation_unconfirmed')]
    terminal = await service.cancel_matching_broker_exit_orders(**scope)
    assert terminal.cancelled == 1 and terminal.failed == []
    assert [call.args[0].id for call in service._cancel_record.await_args_list] == [1, 1]
    service._ensure_ib_client.assert_not_awaited()


@pytest.mark.asyncio
async def test_exit_fill_cancels_contract_specific_sibling_exits() -> None:
    service = OrderExecutionService(
        repository=None,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    calls: list[dict[str, object]] = []

    async def fake_cancel_matching(**kwargs):
        calls.append(dict(kwargs))

    service.cancel_matching_broker_exit_orders = fake_cancel_matching  # type: ignore[method-assign]
    previous = OrderRecord(
        adapter_id="ibkr_paper",
        id=7671,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.SUBMITTED,
        quantity=1.0,
        local_symbol="MNQM6",
        contract_fingerprint="conid:770561201",
        position_effect=PositionEffect.CLOSE,
    )
    updated = OrderRecord(
        adapter_id="ibkr_paper",
        id=7671,
        symbol="MNQ",
        sec_type="FUT",
        side=OrderSide.BUY,
        action="BUY",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        local_symbol="MNQM6",
        contract_fingerprint="conid:770561201",
        position_effect=PositionEffect.CLOSE,
    )

    await service._maybe_cancel_sibling_exit_orders_after_fill(  # noqa: SLF001
        previous=previous,
        updated=updated,
        previous_status=previous.status,
    )

    assert calls == [
        {
            "symbol": "MNQ",
            "account": None,
            "side": OrderSide.BUY,
            "contract_id": 770561201,
            "local_symbol": "MNQM6",
            "reason": "Cancelled sibling exit after order 7671 filled",
        }
    ]


def test_close_attribution_does_not_mix_future_expiries() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=7671,
            symbol="MNQ",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(12, 2),
            realized_pnl=None,
            strategy_id="mnqm-entry",
            strategy_name="MNQM6 Entry",
            local_symbol="MNQM6",
            contract_fingerprint="conid:770561201",
        ),
        FilledOrderSnapshot(
            order_id=7677,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=1.0,
            executed_at=_dt(12, 11),
            realized_pnl=None,
            strategy_id="mnqu-entry",
            strategy_name="MNQU6 Entry",
            local_symbol="MNQU6",
            contract_fingerprint="conid:793356225",
        ),
        FilledOrderSnapshot(
            order_id=7680,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=1.0,
            executed_at=_dt(12, 30),
            realized_pnl=12.5,
            local_symbol="MNQM6",
            contract_fingerprint="conid:770561201",
            close_only=True,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["7680"]
    assert [link.order_id for link in attribution.entry_links] == ["7671"]
    assert attribution.strategy_ids == ["mnqm-entry"]
    assert attribution.strategy_names == ["MNQM6 Entry"]


def test_multi_strategy_close_order_keeps_all_opening_links() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=1,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(9, 30),
            realized_pnl=None,
            strategy_id="1",
            strategy_name="Dom1",
        ),
        FilledOrderSnapshot(
            order_id=2,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(9, 31),
            realized_pnl=None,
            strategy_id="2",
            strategy_name="Dom2",
        ),
        FilledOrderSnapshot(
            order_id=3,
            symbol="MES",
            account="DU1",
            side="SELL",
            quantity=2.0,
            executed_at=_dt(9, 32),
            realized_pnl=90.0,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["3"]
    assert attribution.position_side == "Long"
    assert attribution.opened_at == _dt(9, 30)
    assert attribution.strategy_ids == ["1", "2"]
    assert attribution.strategy_names == ["Dom1", "Dom2"]
    assert [link.order_id for link in attribution.entry_links] == ["1", "2"]
    assert [link.quantity for link in attribution.entry_links] == [1.0, 1.0]


def test_close_order_can_match_accountless_entry_lot() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=5350,
            symbol="MNQ",
            account=None,
            side="SELL",
            quantity=1.0,
            executed_at=_dt(1, 33),
            realized_pnl=None,
            strategy_id="18",
            strategy_name="Short18",
        ),
        FilledOrderSnapshot(
            order_id=5353,
            symbol="MNQ",
            account="DU9956252",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(1, 38),
            realized_pnl=-25.74,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["5353"]
    assert attribution.position_side == "Short"
    assert attribution.opened_at == _dt(1, 33)
    assert attribution.strategy_ids == ["18"]
    assert [link.order_id for link in attribution.entry_links] == ["5350"]


def test_entry_lot_with_zero_realized_pnl_still_opens_position() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=1,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=1.0,
            executed_at=_dt(10, 0),
            realized_pnl=0.0,
            strategy_id="18",
            strategy_name="Trend",
        ),
        FilledOrderSnapshot(
            order_id=2,
            symbol="MNQ",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(10, 5),
            realized_pnl=25.0,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["2"]
    assert attribution.position_side == "Short"
    assert attribution.opened_at == _dt(10, 0)
    assert attribution.strategy_ids == ["18"]
    assert attribution.strategy_names == ["Trend"]
    assert [link.order_id for link in attribution.entry_links] == ["1"]


def test_reversing_fill_closes_existing_lot_and_opens_new_residual_lot() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=10,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(11, 0),
            realized_pnl=0.0,
            strategy_id="1",
            strategy_name="Long1",
        ),
        FilledOrderSnapshot(
            order_id=11,
            symbol="MES",
            account="DU1",
            side="SELL",
            quantity=2.0,
            executed_at=_dt(11, 5),
            realized_pnl=40.0,
            strategy_id="2",
            strategy_name="Short2",
        ),
        FilledOrderSnapshot(
            order_id=12,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(11, 10),
            realized_pnl=15.0,
        ),
    ]

    result = build_close_order_attributions(records)

    first_close = result["11"]
    assert first_close.position_side == "Long"
    assert [link.order_id for link in first_close.entry_links] == ["10"]

    second_close = result["12"]
    assert second_close.position_side == "Short"
    assert [link.order_id for link in second_close.entry_links] == ["11"]


def test_current_position_hint_prevents_false_close_when_strategy_is_flat() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=10,
            symbol="MNQ",
            account=None,
            side="SELL",
            quantity=1.0,
            executed_at=_dt(11, 0),
            current_position=1.0,
        ),
        FilledOrderSnapshot(
            order_id=11,
            symbol="MNQ",
            account=None,
            side="BUY",
            quantity=1.0,
            executed_at=_dt(11, 5),
            current_position=0.0,
            strategy_id="18",
            strategy_name="Trend Coded Signal",
        ),
        FilledOrderSnapshot(
            order_id=12,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=1.0,
            executed_at=_dt(11, 10),
            current_position=1.0,
            close_only=True,
            realized_pnl=-10.0,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["12"]
    assert attribution.position_side == "Long"
    assert attribution.strategy_ids == ["18"]
    assert attribution.strategy_names == ["Trend Coded Signal"]
    assert [link.order_id for link in attribution.entry_links] == ["11"]


def test_position_hint_supports_recreated_chain_for_reported_orders() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=5709,
            symbol="MNQ",
            account=None,
            side="BUY",
            quantity=1.0,
            executed_at=datetime(2026, 5, 1, 3, 48, 58, tzinfo=timezone.utc),
            strategy_id="18",
            strategy_name="Trend Coded Signal",
            current_position=0.0,
        ),
        FilledOrderSnapshot(
            order_id=5710,
            symbol="MNQ",
            account="DU9956252",
            side="SELL",
            quantity=1.0,
            executed_at=datetime(2026, 5, 1, 4, 3, 38, tzinfo=timezone.utc),
            realized_pnl=-23.74,
            current_position=1.0,
            close_only=True,
        ),
        FilledOrderSnapshot(
            order_id=5711,
            symbol="MNQ",
            account=None,
            side="BUY",
            quantity=1.0,
            executed_at=datetime(2026, 5, 1, 4, 5, 50, tzinfo=timezone.utc),
            strategy_id="18",
            strategy_name="Trend Coded Signal",
            current_position=0.0,
        ),
        FilledOrderSnapshot(
            order_id=5715,
            symbol="MNQ",
            account="DU9956252",
            side="SELL",
            quantity=1.0,
            executed_at=datetime(2026, 5, 1, 4, 43, 29, tzinfo=timezone.utc),
            realized_pnl=-15.24,
            current_position=1.0,
            close_only=True,
        ),
        FilledOrderSnapshot(
            order_id=5717,
            symbol="MNQ",
            account=None,
            side="SELL",
            quantity=1.0,
            executed_at=datetime(2026, 5, 1, 5, 20, 21, tzinfo=timezone.utc),
            strategy_id="18",
            strategy_name="Trend Coded Signal",
            current_position=0.0,
        ),
        FilledOrderSnapshot(
            order_id=5719,
            symbol="MNQ",
            account="DU9956252",
            side="BUY",
            quantity=1.0,
            executed_at=datetime(2026, 5, 1, 5, 22, 45, tzinfo=timezone.utc),
            realized_pnl=-18.74,
            current_position=-1.0,
            close_only=True,
        ),
    ]

    result = build_close_order_attributions(records)

    assert [link.order_id for link in result["5710"].entry_links] == ["5709"]
    assert result["5710"].strategy_names == ["Trend Coded Signal"]
    assert [link.order_id for link in result["5715"].entry_links] == ["5711"]
    assert result["5715"].strategy_names == ["Trend Coded Signal"]
    assert [link.order_id for link in result["5719"].entry_links] == ["5717"]
    assert result["5719"].strategy_names == ["Trend Coded Signal"]


def test_partial_close_uses_remaining_close_quantity_when_position_hint_is_present() -> (
    None
):
    records = [
        FilledOrderSnapshot(
            order_id=1,
            symbol="MNQ",
            account="DU1",
            side="BUY",
            quantity=3.0,
            executed_at=_dt(9, 30),
            strategy_id="A",
            strategy_name="First",
        ),
        FilledOrderSnapshot(
            order_id=2,
            symbol="MNQ",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(9, 31),
            strategy_id="B",
            strategy_name="Second",
        ),
        FilledOrderSnapshot(
            order_id=3,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=4.0,
            executed_at=_dt(9, 32),
            current_position=2.0,
            close_only=False,
            strategy_id="C",
            strategy_name="Reverse",
        ),
    ]

    result = build_close_order_attributions(records)

    reverse = result["3"]
    assert [link.order_id for link in reverse.entry_links] == ["1"]
    assert [link.quantity for link in reverse.entry_links] == [2.0]


class _DummyRepository:
    pass


class _UpdatingRepository:
    def __init__(self) -> None:
        self.updated_fields: dict[str, object] | None = None

    async def update_fields(self, order_id: int, fields: dict[str, object]):
        self.updated_fields = dict(fields)
        return OrderRecord(id=order_id, **fields)


class _CreateRepository:
    def __init__(self) -> None:
        self.created: OrderRecord | None = None

    async def create(self, record: OrderRecord):
        self.created = record
        return record


class _BackfillRepository:
    def __init__(self) -> None:
        self.calls: list[bool] = []
        self.updated_fields: dict[str, object] | None = None

    async def list_filled_orders_for_attribution(self, *, only_missing: bool, **kwargs):
        self.calls.append(only_missing)
        close_order = OrderRecord(
            adapter_id="ibkr_paper",
            id=402,
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1.0,
            status=OrderStatus.FILLED,
            executed_at=_dt(9, 5),
            realized_pnl=-20.0,
            raw_payload={"metadata": {"close_position": True}},
        )
        if only_missing:
            return [close_order]
        return [
            OrderRecord(
                adapter_id="ibkr_paper",
                id=401,
                symbol="MNQ",
                side=OrderSide.SELL,
                quantity=1.0,
                status=OrderStatus.FILLED,
                executed_at=_dt(9, 0),
                strategy="spec-deployment:8",
                strategy_name="TrendTracker 2.1 Pro v2",
            ),
            close_order,
        ]

    async def update_fields(self, order_id: int, fields: dict[str, object]):
        self.updated_fields = dict(fields)
        return OrderRecord(id=order_id, **fields)


def _service() -> OrderExecutionService:
    return OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )


@pytest.mark.asyncio
async def test_declared_fill_ledger_calculates_alpaca_close_order_pnl() -> None:
    repository = _UpdatingRepository()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    accounting_metadata = {
        "schemaVersion": 1,
        "native": {"event": "fill"},
        "diagnostics": {},
        "extensions": {
            "accounting": {
                "realizedPnl": {
                    "model": "matched_fill_ledger_v1",
                    "currency": "USD",
                    "priceMultiplier": 1.0,
                }
            }
        },
    }
    entry = OrderRecord(
        adapter_id="alpaca_paper",
        id=801,
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=2.0,
        filled_quantity=2.0,
        avg_fill_price=210.0,
        status=OrderStatus.FILLED,
        executed_at=_dt(9, 30),
    )
    close = OrderRecord(
        adapter_id="alpaca_paper",
        adapter_metadata=accounting_metadata,
        id=802,
        symbol="AAPL",
        side=OrderSide.SELL,
        quantity=2.0,
        filled_quantity=2.0,
        avg_fill_price=212.25,
        status=OrderStatus.FILLED,
        executed_at=_dt(9, 35),
    )
    attribution = build_close_order_attributions(
        [
            service._to_filled_order_snapshot(entry),  # noqa: SLF001
            service._to_filled_order_snapshot(close),  # noqa: SLF001
        ]
    )["802"]

    changed = await service._persist_declared_realized_pnl(  # noqa: SLF001
        close,
        attribution,
        [entry, close],
    )

    assert changed is True
    assert repository.updated_fields == {"realized_pnl": 4.5, "pnl": 4.5}
    assert close.realized_pnl == 4.5
    assert close.pnl == 4.5


@pytest.mark.asyncio
async def test_declared_fill_ledger_can_include_broker_commission() -> None:
    repository = _UpdatingRepository()
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    accounting_metadata = {
        "schemaVersion": 1,
        "native": {"event": "fill"},
        "diagnostics": {},
        "extensions": {
            "accounting": {
                "realizedPnl": {
                    "model": "matched_fill_ledger_v1",
                    "currency": "USDT",
                    "priceMultiplier": 1.0,
                    "includeCommission": True,
                }
            }
        },
    }
    entry = OrderRecord(
        adapter_id="ccxt_crypto",
        id=901,
        symbol="BTC/USDT",
        side=OrderSide.BUY,
        quantity=0.0001,
        filled_quantity=0.0001,
        avg_fill_price=63607.9,
        commission=0.00636079,
        status=OrderStatus.FILLED,
        executed_at=_dt(9, 30),
    )
    close = OrderRecord(
        adapter_id="ccxt_crypto",
        adapter_metadata=accounting_metadata,
        id=902,
        symbol="BTC/USDT",
        side=OrderSide.SELL,
        quantity=0.0000999,
        filled_quantity=0.0000999,
        avg_fill_price=63608.4,
        commission=0.00635448,
        status=OrderStatus.FILLED,
        executed_at=_dt(9, 35),
    )
    attribution = build_close_order_attributions(
        [
            service._to_filled_order_snapshot(entry),  # noqa: SLF001
            service._to_filled_order_snapshot(close),  # noqa: SLF001
        ]
    )["902"]

    changed = await service._persist_declared_realized_pnl(  # noqa: SLF001
        close,
        attribution,
        [entry, close],
    )

    assert changed is True
    assert repository.updated_fields == {"realized_pnl": -0.01, "pnl": -0.01}


@pytest.mark.asyncio
async def test_create_pending_record_uses_metrics_owner_as_strategy_identity() -> None:
    repository = _CreateRepository()
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )
    submission = OrderSubmission(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        order_source=OrderSource.STRATEGY,
        strategy="guest-default-context__wf-179d25a865",
        strategy_name="TrendTracker 2.1 Pro v2",
        metrics_owner_id="spec-deployment:8",
        workflow_id="guest-default-context__wf-179d25a865",
        deployment_id=8,
    )

    record = await service._create_pending_record(
        submission,
        adapter_id="ibkr_paper",
        command_id="cmd-1",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=_dt(9, 15),
    )

    assert repository.created is record
    assert record.strategy == "spec-deployment:8"
    assert record.metrics_owner_id == "spec-deployment:8"
    assert record.workflow_id == "guest-default-context__wf-179d25a865"
    assert submission.metrics_owner_id == "spec-deployment:8"


@pytest.mark.asyncio
async def test_refresh_trade_attribution_runs_for_filled_order_without_realized_pnl(
    monkeypatch,
) -> None:
    service = _service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        id=99,
        symbol="MNQ",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        pnl=12.5,
    )
    called = False

    async def fake_refresh(target: OrderRecord) -> None:
        nonlocal called
        called = True
        assert target is order

    monkeypatch.setattr(service, "_refresh_trade_attribution_for_order", fake_refresh)

    await service._refresh_trade_attribution_if_needed(order)

    assert called is True


def test_missing_trade_attribution_logs_audit_friendly_warning(caplog) -> None:
    service = _service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        id=101,
        symbol="MNQ",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        account="DU1",
        raw_payload={"metadata": {"execution_kind": "exit"}},
    )

    with caplog.at_level(logging.WARNING):
        service._log_missing_trade_attribution(order, [order], executed_to=_dt(12, 0))

    record = next(
        item
        for item in caplog.records
        if getattr(item, "event", "") == "orders.trade_attribution.missing_open_order"
    )
    assert record.reason == "no_prior_filled_orders_before_close"
    assert record.order_id == 101


@pytest.mark.asyncio
async def test_persist_trade_attribution_backfills_exit_order_owner() -> None:
    repository = _UpdatingRepository()
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(
        adapter_id="ibkr_paper",
        id=202,
        symbol="MNQ",
        side=OrderSide.BUY,
        status=OrderStatus.FILLED,
        order_source=OrderSource.RISK,
        raw_payload={"metadata": {"close_position": True, "reduce_only": True}},
    )
    attribution = build_close_order_attributions(
        [
            FilledOrderSnapshot(
                order_id=201,
                symbol="MNQ",
                account=None,
                side="SELL",
                quantity=1.0,
                executed_at=_dt(9, 0),
                strategy_id="spec-deployment:8",
                strategy_name="TrendTracker 2.1 Pro v2",
            ),
            FilledOrderSnapshot(
                order_id=202,
                symbol="MNQ",
                account=None,
                side="BUY",
                quantity=1.0,
                executed_at=_dt(9, 5),
                realized_pnl=-40.0,
                close_only=True,
            ),
        ]
    )["202"]

    changed = await service._persist_trade_attribution(order, attribution)

    assert changed is True
    assert repository.updated_fields is not None
    assert repository.updated_fields["strategy"] == "spec-deployment:8"
    assert repository.updated_fields["metrics_owner_id"] == "spec-deployment:8"
    assert repository.updated_fields["strategy_name"] == "TrendTracker 2.1 Pro v2"
    assert order.strategy == "spec-deployment:8"
    assert order.metrics_owner_id == "spec-deployment:8"
    assert order.strategy_name == "TrendTracker 2.1 Pro v2"
    assert repository.updated_fields["position_effect"] == PositionEffect.CLOSE


@pytest.mark.asyncio
async def test_trade_attribution_identifies_manual_close_and_reversal() -> None:
    service = _service()
    entry = FilledOrderSnapshot(
        order_id=401,
        symbol="AAPL",
        account=None,
        side="BUY",
        quantity=1.0,
        executed_at=_dt(9, 0),
    )
    close_snapshot = FilledOrderSnapshot(
        order_id=402,
        symbol="AAPL",
        account=None,
        side="SELL",
        quantity=1.0,
        executed_at=_dt(9, 5),
    )
    close_attribution = build_close_order_attributions([entry, close_snapshot])["402"]
    close = OrderRecord(
        adapter_id="alpaca_paper",
        id=402,
        symbol="AAPL",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
    )

    assert (
        service._infer_attributed_position_effect(close, close_attribution)  # noqa: SLF001
        is PositionEffect.CLOSE
    )

    reversal_snapshot = FilledOrderSnapshot(
        order_id=403,
        symbol="AAPL",
        account=None,
        side="SELL",
        quantity=2.0,
        executed_at=_dt(9, 10),
    )
    reversal_attribution = build_close_order_attributions(
        [entry, reversal_snapshot]
    )["403"]
    reversal = OrderRecord(
        adapter_id="alpaca_paper",
        id=403,
        symbol="AAPL",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        quantity=2.0,
        filled_quantity=2.0,
    )

    assert (
        service._infer_attributed_position_effect(  # noqa: SLF001
            reversal,
            reversal_attribution,
        )
        is PositionEffect.REVERSE
    )


@pytest.mark.asyncio
async def test_declared_open_self_heals_false_close_attribution() -> None:
    repository = _UpdatingRepository()
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(
        adapter_id="ibkr_paper",
        id=16,
        symbol="MNQ",
        side=OrderSide.BUY,
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        position_effect=PositionEffect.CLOSE,
        position_side="Short",
        entry_order_links=[{"order_id": "stale-short", "quantity": 1.0}],
        raw_payload={
            "position_effect": "OPEN",
            "intent_type": "ENTRY",
            "metadata": {
                "positionEffect": "OPEN",
                "intentType": "ENTRY",
                "execution_kind": "intent",
            },
        },
    )
    false_attribution = build_close_order_attributions(
        [
            FilledOrderSnapshot(
                order_id="stale-short",
                symbol="MNQ",
                account=None,
                side="SELL",
                quantity=1.0,
                executed_at=_dt(12, 45),
            ),
            FilledOrderSnapshot(
                order_id=16,
                symbol="MNQ",
                account=None,
                side="BUY",
                quantity=1.0,
                executed_at=_dt(12, 50),
            ),
        ]
    )["16"]

    changed = await service._persist_trade_attribution(order, false_attribution)

    assert changed is True
    assert repository.updated_fields is not None
    assert repository.updated_fields["position_effect"] is PositionEffect.OPEN
    assert repository.updated_fields["position_side"] is None
    assert repository.updated_fields["entry_order_links"] is None
    assert order.position_effect is PositionEffect.OPEN


def test_declared_open_snapshot_cannot_consume_stale_opposite_lot() -> None:
    service = _service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        id=16,
        symbol="MNQ",
        side=OrderSide.BUY,
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        executed_at=_dt(12, 50),
        position_effect=PositionEffect.OPEN,
        raw_payload={"metadata": {"positionEffect": "OPEN", "intentType": "ENTRY"}},
    )

    snapshot = service._to_filled_order_snapshot(order)  # noqa: SLF001
    result = build_close_order_attributions(
        [
            FilledOrderSnapshot(
                order_id="stale-short",
                symbol="MNQ",
                account=None,
                side="SELL",
                quantity=1.0,
                executed_at=_dt(12, 45),
            ),
            snapshot,
        ]
    )

    assert "16" not in result


@pytest.mark.parametrize("filled, expected", [(0.5, PositionEffect.REDUCE), (1.0, PositionEffect.CLOSE), (2.0, PositionEffect.REVERSE)])
def test_cross_strategy_entry_uses_recorded_account_position(filled, expected) -> None:
    from src.orders.routes.orders import _record_payload

    service = _service()
    entry = OrderRecord(
        adapter_id="ibkr_paper", id=229, symbol="MNQ", side=OrderSide.BUY,
        quantity=1.0, filled_quantity=1.0, status=OrderStatus.FILLED,
        executed_at=_dt(10, 15), strategy="spec-deployment:6",
        raw_payload={"position_effect": "OPEN"},
    )
    order = OrderRecord(
        adapter_id="ibkr_paper", id=230, symbol="MNQ", side=OrderSide.SELL,
        quantity=filled, filled_quantity=filled, status=OrderStatus.FILLED,
        executed_at=_dt(11, 10), strategy="spec-deployment:8",
        position_effect=PositionEffect.OPEN,
        raw_payload={"position_effect": "OPEN", "current_position": 1.0},
    )
    result = build_close_order_attributions([
        service._to_filled_order_snapshot(entry), service._to_filled_order_snapshot(order),
    ])
    assert result["230"].entry_links[0].order_id == "229"
    assert _record_payload(order)["position_effect"] == expected.value
    assert order.raw_payload["position_effect"] == "OPEN"
    assert service._infer_attributed_position_effect(order, result["230"]) is expected
    updates, _ = service._build_fill_metric_updates(
        order, {"realized_pnl": -89.72}, last_fill_time=None, allow_trade_metrics=True,
    )
    assert updates["realized_pnl"] == -89.72
    assert updates["pnl"] == -89.72


@pytest.mark.asyncio
async def test_backfill_uses_full_ledger_for_missing_owner_candidates() -> None:
    repository = _BackfillRepository()
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )

    updated = await service.backfill_missing_trade_attributions()

    assert updated == 1
    assert repository.calls == [True, False]
    assert repository.updated_fields is not None
    assert repository.updated_fields["strategy"] == "spec-deployment:8"
    assert repository.updated_fields["metrics_owner_id"] == "spec-deployment:8"


@pytest.mark.asyncio
async def test_persist_trade_attribution_uses_latest_owner_for_mixed_strategy_tie() -> None:
    repository = _UpdatingRepository()
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(
        adapter_id="ibkr_paper",
        id=303,
        symbol="MNQ",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        order_source=OrderSource.RISK,
        raw_payload={"metadata": {"close_position": True}},
    )
    attribution = build_close_order_attributions(
        [
            FilledOrderSnapshot(
                order_id=301,
                symbol="MNQ",
                account=None,
                side="BUY",
                quantity=1.0,
                executed_at=_dt(10, 0),
                strategy_id="spec-deployment:8",
                strategy_name="TrendTracker",
            ),
            FilledOrderSnapshot(
                order_id=302,
                symbol="MNQ",
                account=None,
                side="BUY",
                quantity=1.0,
                executed_at=_dt(10, 1),
                strategy_id="spec-deployment:9",
                strategy_name="Other Strategy",
            ),
            FilledOrderSnapshot(
                order_id=303,
                symbol="MNQ",
                account=None,
                side="SELL",
                quantity=2.0,
                executed_at=_dt(10, 5),
                realized_pnl=10.0,
                close_only=True,
            ),
        ]
    )["303"]

    changed = await service._persist_trade_attribution(order, attribution)

    assert changed is True
    assert repository.updated_fields is not None
    assert repository.updated_fields["strategy"] == "spec-deployment:9"
    assert repository.updated_fields["metrics_owner_id"] == "spec-deployment:9"
    assert repository.updated_fields["strategy_name"] == "Other Strategy"


@pytest.mark.asyncio
async def test_preview_exit_trade_attribution_uses_opening_strategy_before_fill() -> None:
    service = _service()

    class _PreviewRepository:
        async def list_filled_orders_for_attribution(self, **kwargs):
            return [
                OrderRecord(
                    adapter_id="ibkr_paper",
                    id=6476,
                    symbol="MNQ",
                    side=OrderSide.SELL,
                    quantity=1.0,
                    status=OrderStatus.FILLED,
                    executed_at=_dt(2, 30),
                    strategy="26",
                    strategy_name="Trend Coded Signal",
                    account="DU9956252",
                ),
                OrderRecord(
                    adapter_id="ibkr_paper",
                    id=6477,
                    symbol="MNQ",
                    side=OrderSide.SELL,
                    quantity=1.0,
                    status=OrderStatus.FILLED,
                    executed_at=_dt(2, 35),
                    strategy="26",
                    strategy_name="Trend Coded Signal",
                    account="DU9956252",
                ),
            ]

    service._repository = _PreviewRepository()

    order = OrderRecord(
        adapter_id="ibkr_paper",
        symbol="MNQ",
        side=OrderSide.BUY,
        action="BUY",
        quantity=2.0,
        order_timestamp=_dt(2, 40),
        order_source=OrderSource.RISK,
        strategy="22",
        strategy_name="Combined RSI Pivot Reversal MNQ 5m",
        rule_id="intent:22:MNQ",
        account="DU9956252",
        raw_payload={
            "metadata": {
                "execution_kind": "exit",
                "close_position": True,
                "reduce_only": True,
                "current_position": -2.0,
                "position": -2.0,
                "reason_code": "intent:22:MNQ",
                "reason": "Strategy intent requested exit",
            }
        },
    )

    attribution = await service._preview_exit_trade_attribution(order)

    assert attribution is not None
    assert attribution.strategy_ids == ["26"]
    assert attribution.strategy_names == ["Trend Coded Signal"]

    order.entry_strategy_ids = attribution.strategy_ids
    order.entry_strategy_names = attribution.strategy_names

    assert order.entry_strategy_names == ["Trend Coded Signal"]


@pytest.mark.asyncio
async def test_submit_order_intent_attaches_position_hint_to_payload(
    monkeypatch,
) -> None:
    service = _service()

    class _Position:
        position = 1.0

    async def fake_load_open_position(
        *,
        symbol: str,
        account: str | None = None,
        contract_id: int | None = None,
        local_symbol: str | None = None,
    ):
        assert symbol == "MNQ"
        assert account == "DU1"
        assert contract_id == 793356225
        assert local_symbol == "MNQU6"
        return _Position()

    captured_submission: dict[str, object] = {}

    async def fake_submit_order(submission):
        captured_submission["submission"] = submission
        return OrderRecord(symbol=submission.symbol, quantity=submission.quantity)

    monkeypatch.setattr(service, "_load_open_position", fake_load_open_position)
    monkeypatch.setattr(service, "submit_order", fake_submit_order)

    from ati_shared_sdk.common.schemas import OrderIntent

    intent = OrderIntent.model_validate(
        {
            "intentId": "intent-1",
            "symbol": "MNQ",
            "side": "buy",
            "quantity": 1,
            "orderType": "market",
            "localSymbol": "MNQU6",
            "contractId": 793356225,
            "ts": "2026-05-20T00:53:27Z",
            "source": "studio",
            "trace": {
                "strategyId": "spec-deployment:6",
                "correlationId": "corr-1",
            },
            "metadata": {
                "account": "DU1",
                "secType": "FUT",
                "localSymbol": "MNQU6",
                "contractId": 793356225,
                "metricsOwnerId": "spec-deployment:6",
                "strategyName": "TrendTracker",
            },
        }
    )

    await service.submit_order_intent(intent)

    submission = captured_submission["submission"]
    raw_payload = submission.raw_payload
    assert raw_payload["current_position"] == 1.0
    assert raw_payload["position"] == 1.0
    assert raw_payload["metadata"]["current_position"] == 1.0
    assert raw_payload["metadata"]["position"] == 1.0
    assert raw_payload["contract_id"] == 793356225
    assert raw_payload["local_symbol"] == "MNQU6"


@pytest.mark.asyncio
async def test_submit_order_intent_rejects_future_without_contract_identity(
    monkeypatch,
) -> None:
    service = _service()

    async def fake_submit_order(_submission):
        raise AssertionError("ambiguous FUT intent must not be submitted")

    monkeypatch.setattr(service, "submit_order", fake_submit_order)

    from ati_shared_sdk.common.schemas import OrderIntent
    from src.orders.service import OrderExecutionError

    intent = OrderIntent.model_validate(
        {
            "intentId": "intent-ambiguous",
            "symbol": "MNQ",
            "side": "sell",
            "quantity": 1,
            "orderType": "market",
            "ts": "2026-05-20T00:53:27Z",
            "source": "studio",
            "trace": {"strategyId": "spec-deployment:6"},
            "metadata": {
                "account": "DU1",
                "secType": "FUT",
                "positionEffect": "OPEN",
            },
        }
    )

    with pytest.raises(OrderExecutionError, match="FUT order intent must provide"):
        await service.submit_order_intent(intent)



@pytest.mark.parametrize("side,hint", [(OrderSide.SELL, 0), (OrderSide.SELL, 0.5), (OrderSide.BUY, 0), (OrderSide.BUY, -0.5)])
def test_executed_close_consumes_actual_quantity_despite_stale_position_hint(side, hint):
    service = _service()
    opening_side = OrderSide.BUY if side is OrderSide.SELL else OrderSide.SELL
    records = [
        OrderRecord(adapter_id="ib", id=380, symbol="MNQ", side=opening_side,
                    quantity=2, filled_quantity=2, status=OrderStatus.FILLED,
                    position_effect=PositionEffect.OPEN, executed_at=_dt(9, 0),
                    strategy="spec-deployment:6"),
        OrderRecord(adapter_id="ib", id=381, symbol="MNQ", side=side,
                    quantity=2, filled_quantity=2, status=OrderStatus.FILLED,
                    position_effect=PositionEffect.CLOSE, executed_at=_dt(9, 1),
                    raw_payload={"metadata": {"position": hint, "close_position": True}}),
        OrderRecord(adapter_id="ib", id=393, symbol="MNQ", side=opening_side,
                    quantity=1, filled_quantity=1, status=OrderStatus.FILLED,
                    position_effect=PositionEffect.OPEN, executed_at=_dt(9, 2),
                    strategy="spec-deployment:8"),
        OrderRecord(adapter_id="ib", id=394, symbol="MNQ", side=side,
                    quantity=1, filled_quantity=1, status=OrderStatus.FILLED,
                    position_effect=PositionEffect.CLOSE, executed_at=_dt(9, 3)),
    ]
    snapshots = [service._to_filled_order_snapshot(record) for record in records]
    result = build_close_order_attributions(snapshots)
    assert [(link.order_id, link.quantity) for link in result["381"].entry_links] == [("380", 2)]
    assert [(link.order_id, link.quantity) for link in result["394"].entry_links] == [("393", 1)]
    assert result["394"].strategy_ids == ["spec-deployment:8"]
    assert build_close_order_attributions(snapshots) == result


def test_executed_reduce_consumes_only_filled_quantity_and_never_opens_phantom_lot():
    service = _service()
    def record(identifier, side, qty, effect, minute, hint=None):
        return OrderRecord(adapter_id="ib", id=identifier, symbol="MNQ", side=side,
                           quantity=10, filled_quantity=qty, status=OrderStatus.FILLED,
                           position_effect=effect, executed_at=_dt(9, minute),
                           raw_payload={"metadata": {"position": hint}})
    records = [record(1, OrderSide.BUY, 3, PositionEffect.OPEN, 0),
               record(2, OrderSide.SELL, 1, PositionEffect.REDUCE, 1, 0),
               record(3, OrderSide.SELL, 2, PositionEffect.CLOSE, 2, 0),
               record(4, OrderSide.SELL, 1, PositionEffect.CLOSE, 3, 0),
               record(5, OrderSide.BUY, 1, PositionEffect.CLOSE, 4, 0)]
    result = build_close_order_attributions([service._to_filled_order_snapshot(r) for r in records])
    assert [link.quantity for link in result["2"].entry_links] == [1]
    assert [link.quantity for link in result["3"].entry_links] == [2]
    assert "4" not in result and "5" not in result


@pytest.mark.asyncio
async def test_replayed_links_conserve_multifill_inventory_and_realized_pnl():
    from src.orders.performance_service import PerformanceService
    from tests.orders.performance_fixtures import FactsRepository, execution

    service = _service()
    records = []
    for identifier, side, qty, owner, minute, effect in [
        (380, OrderSide.BUY, 2, 'spec-deployment:6', 0, PositionEffect.OPEN),
        (381, OrderSide.SELL, 2, 'spec-deployment:6', 1, PositionEffect.CLOSE),
        (393, OrderSide.BUY, 1, 'spec-deployment:8', 2, PositionEffect.OPEN),
        (394, OrderSide.SELL, 1, 'spec-deployment:8', 3, PositionEffect.CLOSE),
    ]:
        records.append(OrderRecord(adapter_id='ib', id=identifier, symbol='MNQ', side=side,
                                   quantity=qty, filled_quantity=qty, status=OrderStatus.FILLED,
                                   position_effect=effect, executed_at=_dt(9, minute), strategy=owner,
                                   raw_payload={'metadata': {'position': 0}}))
    attributions = build_close_order_attributions([service._to_filled_order_snapshot(r) for r in records])
    rows = []
    for identifier, order, side, qty, price, owner, fee, minute in [
        ('open6', 380, 'BUY', 2, 100, 'spec-deployment:6', 1, 0),
        ('close6a', 381, 'SELL', 1, 110, 'spec-deployment:6', .5, 1),
        ('close6b', 381, 'SELL', 1, 110, 'spec-deployment:6', .5, 1),
        ('open8', 393, 'BUY', 1, 120, 'spec-deployment:8', 1, 2),
        ('close8', 394, 'SELL', 1, 125, 'spec-deployment:8', 1, 3),
    ]:
        links = [link.as_dict() for link in attributions[str(order)].entry_links] if str(order) in attributions else []
        rows.append(execution(identifier, order, side, qty, price, owner, fee,
                              entry_order_links=links, position_effect='CLOSE' if links else 'OPEN'))
        rows[-1]['fill_time'] = _dt(9, minute)
    ledger = await PerformanceService(FactsRepository(rows)).ledger()
    result = ledger.snapshot()
    assert result['quality']['status'] == 'COMPLETE'
    assert float(result['metrics']['netRealizedPnl']) == 21
    assert all(lot.remaining == 0 for lots in ledger.lots.values() for lot in lots)
    assert float(ledger.snapshot(owners={'spec-deployment:8'})['metrics']['netRealizedPnl']) == 3
    duplicate = await PerformanceService(FactsRepository([*rows, rows[-1]])).ledger()
    assert duplicate.snapshot() == result
