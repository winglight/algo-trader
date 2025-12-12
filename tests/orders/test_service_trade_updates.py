from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import MethodType

import pytest
from sqlalchemy.exc import IntegrityError

from src.ib.orders import OrderResult
from src.orders import (
    OrderExecutionService,
    OrderQuery,
    OrderRecord,
    OrderSide,
    OrderStatus,
    OrderSubmission,
    OrderType,
    TradeUpdate,
)

from .test_service import DummyPublisher, _create_repository


pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_trade_updates_apply_with_client_identifier(
    orders_settings_factory,
    monkeypatch,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    monkeypatch.setattr(service, "_ensure_flush_task", lambda: None)

    update_calls: list[dict[str, object]] = []

    original_update_fields = service._repository.update_fields

    async def tracking_update_fields(self, order_id, updates):
        update_calls.append(dict(updates))
        return await original_update_fields(order_id, updates)

    monkeypatch.setattr(
        service._repository,
        "update_fields",
        MethodType(tracking_update_fields, service._repository),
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

    zero_update = TradeUpdate(
        ib_order_id=3210,
        status="Filled",
        filled=0.0,
        remaining=10.0,
        commission=0.0,
        realized_pnl=0.0,
        event_time=now,
        client_order_id="client-123",
    )

    later_update = TradeUpdate(
        ib_order_id=3210,
        status="Filled",
        filled=5.0,
        remaining=5.0,
        commission=1.25,
        realized_pnl=2.75,
        event_time=now + timedelta(milliseconds=5),
        client_order_id="client-123",
    )

    first_result = await service.handle_trade_update(zero_update)
    assert first_result is not None
    second_result = await service.handle_trade_update(later_update)
    assert second_result is not None

    await service._flush_order_updates()
    assert len(update_calls) == 1
    assert update_calls[0]["filled_quantity"] == pytest.approx(5.0)
    assert update_calls[0]["remaining_quantity"] == pytest.approx(5.0)
    assert update_calls[0]["commission"] == pytest.approx(1.25)
    assert update_calls[0]["realized_pnl"] == pytest.approx(2.75)

    cache_key = str(later_update.ib_order_id)
    async with service._pending_updates_lock:
        assert cache_key not in service._pending_updates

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
    fill_channel = service._channel(settings.redis_fill_channel)
    fill_messages = [
        message
        for channel, message in publisher.messages
        if channel == fill_channel
    ]
    assert fill_messages
    assert len(fill_messages) == 1
    assert fill_messages[-1]["fill_delta"] == pytest.approx(5.0)

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_retains_match_when_client_id_missing(
    orders_settings_factory,
    monkeypatch,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    monkeypatch.setattr(service, "_ensure_flush_task", lambda: None)

    submission = OrderSubmission(
        symbol="MES",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="client-retain-1",
    )
    now = datetime.now(timezone.utc)

    pending = await service._create_pending_record(
        submission,
        command_id="retain-ib-match",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now,
    )
    order_result = OrderResult(
        order_id=9999,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )

    final_order = await service._finalise_submission(
        pending,
        submission,
        order_result,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )
    assert final_order.id is not None
    # Simulate production schema lacking client_order_id by clearing the stored value.
    await repository.update_fields(final_order.id, {"client_order_id": None})
    refreshed = await repository.get_by_id(final_order.id)
    assert refreshed is not None
    assert refreshed.client_order_id is None

    exec_id = "retain-exec-1"
    trade_update = TradeUpdate(
        ib_order_id=order_result.order_id,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        avg_fill_price=6880.25,
        last_fill_price=6880.25,
        last_fill_quantity=1.0,
        client_order_id=submission.client_order_id,
        event_time=now + timedelta(seconds=1),
        message={
            "fill": {
                "time": (now + timedelta(seconds=1)).isoformat(),
                "execution": {
                    "execId": exec_id,
                    "shares": 1.0,
                    "price": 6880.25,
                    "side": "BOT",
                },
                "commissionReport": {
                    "execId": exec_id,
                    "commission": 0.62,
                    "currency": "USD",
                },
            }
        },
    )

    result = await service.handle_trade_update(trade_update)
    assert result is not None
    await service._flush_order_updates()

    stored = await repository.get_by_id(final_order.id)
    assert stored is not None
    assert stored.filled_quantity == pytest.approx(1.0)
    fills = await repository.list_fills_for_order(final_order.id)
    assert fills
    assert fills[0].exec_id == exec_id

    await service.shutdown()
    await engine.dispose()


async def test_parse_string_currency_commission(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    now = datetime.now(timezone.utc)
    final_order = OrderRecord(
        symbol="MES",
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
        ib_order_id="12345",
        account="DU123",
    )
    final_order = await repository.create(final_order)
    assert final_order.id is not None

    exec_id = "exec-string-commission"
    trade_update = TradeUpdate(
        ib_order_id=12345,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_price=6875.25,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": exec_id,
                    "time": now.isoformat(),
                    "shares": 1.0,
                    "price": 6875.25,
                },
                "commissionReport": {
                    "execId": exec_id,
                    "commission": "USD 0.62",
                    "currency": "USD",
                },
            }
        },
    )

    result = await service.handle_trade_update(trade_update)
    assert result is not None
    await service._flush_order_updates()

    stored = await repository.get_by_id(final_order.id)
    assert stored is not None
    assert stored.commission == pytest.approx(0.62)

    await service.shutdown()
    await engine.dispose()


async def test_parse_string_pnl_values(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    now = datetime.now(timezone.utc)
    order = OrderRecord(
        symbol="MES",
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
        order_timestamp=now,
        ib_order_id="9999",
        account="DU123",
    )
    order = await repository.create(order)
    assert order.id is not None

    exec_id = "exec-string-pnl"
    trade_update = TradeUpdate(
        ib_order_id=9999,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_price=6875.25,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": exec_id,
                    "time": now.isoformat(),
                    "shares": 1.0,
                    "price": 6875.25,
                },
                "commissionReport": {
                    "execId": exec_id,
                    "commission": 0.50,
                    "realizedPNL": "USD 4.25",
                    "currency": "USD",
                },
            },
            # Provide unrealized in status to exercise fallback
            "status": {
                "unrealizedPNL": "USD 1.10",
            },
        },
    )

    result = await service.handle_trade_update(trade_update)
    assert result is not None
    await service._flush_order_updates()

    stored = await repository.get_by_id(order.id)
    assert stored is not None
    assert stored.realized_pnl == pytest.approx(4.25)
    assert stored.unrealized_pnl == pytest.approx(1.10)
    assert stored.pnl == pytest.approx(5.35)

    await service.shutdown()
    await engine.dispose()


async def test_commission_report_matches_existing_fill_via_exec_id(
    orders_settings_factory,
    monkeypatch,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="ES",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="commission-exec-fallback",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-commission-exec-fallback",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=5005,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )
    assert final_order.id is not None

    fill_update = TradeUpdate(
        ib_order_id=order_result.order_id,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_price=6881.5,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "exec-fallback",
                    "time": now.isoformat(),
                    "shares": 1.0,
                    "price": 6881.5,
                }
            }
        },
    )
    await service.handle_trade_update(fill_update)
    await service._flush_order_updates()

    # Force contextual matcher to fail so we rely on execId fallback.
    async def fail_match(update):
        return None

    monkeypatch.setattr(service, "_match_order_by_context", fail_match)

    commission_update = TradeUpdate(
        ib_order_id=None,
        status="Filled",
        event_time=now + timedelta(seconds=1),
        message={
            "fill": {
                "commissionReport": {
                    "execId": "exec-fallback",
                    "commission": 2.25,
                    "currency": "USD",
                    "realizedPNL": -12.5,
                }
            }
        },
    )

    matched = await service.handle_trade_update(commission_update)
    assert matched is not None
    await service._flush_order_updates()

    fills = await repository.list_fills_for_order(final_order.id)
    assert fills and fills[0].commission == pytest.approx(2.25)
    stored = await repository.get_by_id(final_order.id)
    assert stored is not None
    assert stored.commission == pytest.approx(2.25)
    assert stored.realized_pnl == pytest.approx(-12.5)

    await service.shutdown()
    await engine.dispose()


async def test_commission_report_update_applies_pnl_and_commission(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    submission = OrderSubmission(
        symbol="CL",
        side=OrderSide.BUY,
        quantity=2,
        order_type=OrderType.MARKET,
        client_order_id="commission-test",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-commission",
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=5555,
        status="Submitted",
        filled=0.0,
        remaining=2.0,
        avg_fill_price=None,
        contract={"exchange": "NYMEX"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
    )

    assert final_order.ib_order_id == "5555"

    commission_update = TradeUpdate(
        ib_order_id=5555,
        commission=3.25,
        realized_pnl=4.5,
        unrealized_pnl=1.75,
        event_time=now,
        client_order_id="commission-test",
    )

    updated = await service.handle_trade_update(commission_update)
    assert updated is not None

    await asyncio.sleep(service._flush_interval * 2)

    assert updated.commission == pytest.approx(3.25)
    assert updated.realized_pnl == pytest.approx(4.5)
    assert updated.unrealized_pnl == pytest.approx(1.75)
    assert updated.pnl == pytest.approx(6.25)

    stored = await repository.get_by_id(updated.id)
    assert stored is not None
    assert stored.commission == pytest.approx(3.25)
    assert stored.realized_pnl == pytest.approx(4.5)
    assert stored.unrealized_pnl == pytest.approx(1.75)
    assert stored.pnl == pytest.approx(6.25)

    await service.shutdown()
    await engine.dispose()


async def test_fill_level_commission_reports_accumulate_totals(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="CL",
        side=OrderSide.BUY,
        quantity=2,
        order_type=OrderType.MARKET,
        client_order_id="commission-accumulate",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-commission-accumulate",
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=8888,
        status="Submitted",
        filled=0.0,
        remaining=2.0,
        avg_fill_price=None,
        contract={"exchange": "NYMEX"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
    )

    assert final_order.ib_order_id == "8888"

    first_update = TradeUpdate(
        ib_order_id=8888,
        commission=1.25,
        realized_pnl=3.5,
        unrealized_pnl=0.4,
        last_fill_quantity=1.0,
        event_time=now,
        client_order_id="commission-accumulate",
        message={
            "source": "commissionReportEvent",
            "fill": {
                "execution": {
                    "execId": "exec-acc-1",
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 1.25,
                },
                "commissionReport": {
                    "execId": "exec-acc-1",
                    "commission": 1.25,
                    "realizedPNL": 3.5,
                    "unrealizedPNL": 0.4,
                }
            },
        },
    )

    after_first = await service.handle_trade_update(first_update)
    assert after_first is not None
    assert after_first.commission == pytest.approx(1.25)
    assert after_first.realized_pnl == pytest.approx(3.5)
    assert after_first.unrealized_pnl == pytest.approx(0.4)
    assert after_first.pnl == pytest.approx(3.9)

    second_update = TradeUpdate(
        ib_order_id=8888,
        commission=0.75,
        realized_pnl=1.1,
        unrealized_pnl=-0.1,
        last_fill_quantity=1.0,
        event_time=now + timedelta(milliseconds=5),
        client_order_id="commission-accumulate",
        message={
            "source": "commissionReportEvent",
            "fill": {
                "execution": {
                    "execId": "exec-acc-2",
                    "time": (now + timedelta(milliseconds=5)).strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 0.75,
                },
                "commissionReport": {
                    "execId": "exec-acc-2",
                    "commission": 0.75,
                    "realizedPNL": 1.1,
                    "unrealizedPNL": -0.1,
                }
            },
        },
    )

    after_second = await service.handle_trade_update(second_update)
    assert after_second is not None

    await service._flush_order_updates()

    expected_commission = 2.0
    expected_realized = 4.6
    expected_unrealized = 0.3
    expected_total = expected_realized + expected_unrealized

    assert after_second.commission == pytest.approx(expected_commission)
    assert after_second.realized_pnl == pytest.approx(expected_realized)
    assert after_second.unrealized_pnl == pytest.approx(expected_unrealized)
    assert after_second.pnl == pytest.approx(expected_total)

    stored = await repository.get_by_id(after_second.id)
    assert stored is not None
    assert stored.commission == pytest.approx(expected_commission)
    assert stored.realized_pnl == pytest.approx(expected_realized)
    assert stored.unrealized_pnl == pytest.approx(expected_unrealized)
    assert stored.pnl == pytest.approx(expected_total)

    await service.shutdown()
    await engine.dispose()


async def test_commission_report_updates_existing_fill(
    orders_settings_factory,
    monkeypatch,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="MES",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="commission-sync",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-commission-sync",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=4321,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )
    assert final_order.ib_order_id == "4321"

    first_update = TradeUpdate(
        ib_order_id=4321,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_price=6875.0,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "exec-sync",
                    "time": now.isoformat(),
                    "shares": 1.0,
                    "price": 6875.0,
                }
            }
        },
    )
    await service.handle_trade_update(first_update)
    await service._flush_order_updates()

    second_update = TradeUpdate(
        ib_order_id=4321,
        status="Filled",
        event_time=now + timedelta(seconds=1),
        last_fill_quantity=1.0,
        message={
            "fill": {
                "commissionReport": {
                    "execId": "exec-sync",
                    "commission": 0.62,
                    "currency": "usd",
                    "realizedPNL": 4.5678,
                }
            }
        },
    )
    await service.handle_trade_update(second_update)
    await service._flush_order_updates()

    fills = await repository.list_fills_for_order(final_order.id)
    assert len(fills) == 1
    assert fills[0].commission == pytest.approx(0.62)
    assert fills[0].realized_pnl == pytest.approx(4.57, rel=1e-3)

    stored = await repository.get_by_id(final_order.id)
    assert stored is not None
    assert stored.commission == pytest.approx(0.62)
    assert stored.realized_pnl == pytest.approx(4.57, rel=1e-3)

    await service.shutdown()
    await engine.dispose()


async def test_fill_reassignment_moves_metrics(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    now = datetime.now(timezone.utc)
    submission_a = OrderSubmission(
        symbol="MES",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="order-a",
    )
    pending_a = await service._create_pending_record(
        submission_a,
        command_id="cmd-a",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now,
    )
    result_a = OrderResult(
        order_id=5401,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )
    order_a = await service._finalise_submission(
        pending_a,
        submission_a,
        result_a,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )

    submission_b = OrderSubmission(
        symbol="MES",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="order-b",
    )
    pending_b = await service._create_pending_record(
        submission_b,
        command_id="cmd-b",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now + timedelta(seconds=1),
    )
    result_b = OrderResult(
        order_id=5402,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )
    order_b = await service._finalise_submission(
        pending_b,
        submission_b,
        result_b,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )

    fill_update = TradeUpdate(
        ib_order_id=5401,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_price=6875.0,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "exec-shared",
                    "time": now.isoformat(),
                    "shares": 1.0,
                    "price": 6875.0,
                },
                "commissionReport": {
                    "execId": "exec-shared",
                    "commission": 0.62,
                    "currency": "USD",
                    "realizedPNL": 5.25,
                },
            }
        },
    )
    await service._record_order_fill(order_a, fill_update)

    fills_initial = await repository.list_fills_for_order(order_a.id)
    assert len(fills_initial) == 1

    # Reuse the same fill against a different order to trigger reassignment.
    recorded, _, tracked = await service._record_order_fill(order_b, fill_update)
    assert recorded is True
    assert tracked is True

    fills_a = await repository.list_fills_for_order(order_a.id)
    assert fills_a == []
    fills_b = await repository.list_fills_for_order(order_b.id)
    assert len(fills_b) == 1
    assert fills_b[0].order_id == order_b.id

    refreshed_a = await repository.get_by_id(order_a.id)
    assert refreshed_a is not None
    assert refreshed_a.filled_quantity in (None, 0.0)

    await service.shutdown()
    await engine.dispose()


async def test_metric_updates_persist_without_flush(
    orders_settings_factory,
    monkeypatch,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.5,
    )

    # Prevent background flush to verify immediate persistence
    monkeypatch.setattr(service, "_ensure_flush_task", lambda: None)

    submission = OrderSubmission(
        symbol="ES",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="persist-test",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-persist",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now,
    )
    order_result = OrderResult(
        order_id=777,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )
    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )

    trade_update = TradeUpdate(
        ib_order_id=777,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_price=6875.25,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "exec-persist",
                    "time": now.isoformat(),
                    "shares": 1.0,
                    "price": 6875.25,
                },
                "commissionReport": {
                    "execId": "exec-persist",
                    "commission": 0.62,
                    "currency": "USD",
                    "realizedPNL": 4.25,
                },
            }
        },
    )

    await service.handle_trade_update(trade_update)

    stored = await repository.get_by_id(final_order.id)
    assert stored is not None
    assert stored.commission == pytest.approx(0.62)

    await service._flush_order_updates()
    await service.shutdown()
    await engine.dispose()


async def test_status_snapshot_updates_do_not_increment_metrics(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="AAPL",
        side=OrderSide.SELL,
        quantity=5,
        order_type=OrderType.MARKET,
        client_order_id="status-snapshot",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-status-snapshot",
        sec_type="STK",
        exchange="SMART",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=5150,
        status="Submitted",
        filled=0.0,
        remaining=5.0,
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

    assert final_order.id is not None
    assert final_order.ib_order_id == "5150"

    status_snapshot_message = {
        "source": "orderStatus",
        "fill": {
            "status": {
                "filled": 5.0,
                "remaining": 0.0,
                "avgPrice": 189.25,
            }
        },
    }

    first_snapshot = TradeUpdate(
        ib_order_id=5150,
        status="Filled",
        commission=7.5,
        realized_pnl=12.0,
        unrealized_pnl=1.25,
        filled=5.0,
        remaining=0.0,
        event_time=now,
        client_order_id="status-snapshot",
        message=status_snapshot_message,
    )

    after_first = await service.handle_trade_update(first_snapshot)
    assert after_first is not None
    assert after_first.commission == pytest.approx(7.5)
    assert after_first.realized_pnl == pytest.approx(12.0)
    assert after_first.unrealized_pnl == pytest.approx(1.25)
    assert after_first.pnl == pytest.approx(13.25)

    duplicate_snapshot = TradeUpdate(
        ib_order_id=5150,
        status="Filled",
        commission=7.5,
        realized_pnl=12.0,
        unrealized_pnl=1.25,
        filled=5.0,
        remaining=0.0,
        event_time=now,
        client_order_id="status-snapshot",
        message=status_snapshot_message,
    )

    after_second = await service.handle_trade_update(duplicate_snapshot)
    assert after_second is not None
    assert after_second.commission == pytest.approx(7.5)
    assert after_second.realized_pnl == pytest.approx(12.0)
    assert after_second.unrealized_pnl == pytest.approx(1.25)
    assert after_second.pnl == pytest.approx(13.25)

    await service._flush_order_updates()

    stored = await repository.get_by_id(final_order.id)
    assert stored is not None
    assert stored.commission == pytest.approx(7.5)
    assert stored.realized_pnl == pytest.approx(12.0)
    assert stored.unrealized_pnl == pytest.approx(1.25)
    assert stored.pnl == pytest.approx(13.25)

    await service.shutdown()
    await engine.dispose()


async def test_contextual_match_uses_fill_timestamp_when_event_delayed(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="MNQ",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="match-delayed",
        account="DU9956252",
    )

    executed_at = datetime(2025, 12, 4, 2, 13, 41, tzinfo=timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-match-delayed",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=executed_at,
    )

    await repository.update_fields(
        pending_order.id,
        {
            "status": OrderStatus.FILLED.value,
            "executed_at": executed_at,
            "filled_quantity": 1.0,
            "remaining_quantity": 0.0,
            "avg_fill_price": 25619.13,
        },
    )

    delayed_event = executed_at + timedelta(hours=7)
    trade_update = TradeUpdate(
        ib_order_id=0,
        commission=0.62,
        realized_pnl=254.7,
        event_time=delayed_event,
        message={
            "source": "commissionReportEvent",
            "contract": {
                "symbol": "MNQ",
                "localSymbol": "MNQZ5",
                "tradingClass": "MNQ",
            },
            "order": {
                "symbol": "MNQ",
                "totalQuantity": 1.0,
                "account": "DU9956252",
                "action": "SELL",
            },
            "status": {
                "filled": 1.0,
                "remaining": 0.0,
                "avgFillPrice": 25619.13,
            },
            "fill": {
                "time": "20251204 02:13:41",
                "execution": {
                    "side": "SLD",
                    "shares": 1.0,
                    "price": 25619.13,
                    "avgPrice": 25619.13,
                    "acctNumber": "DU9956252",
                },
                "commissionReport": {
                    "commission": 0.62,
                    "realizedPNL": 254.7,
                },
            },
        },
    )

    matched = await service._match_order_by_context(trade_update)
    assert matched is not None
    assert matched.id == pending_order.id

    await service.shutdown()
    await engine.dispose()


async def test_contextual_match_tolerates_non_authoritative_event_time(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="ES",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="match-late",
        account="DU9956252",
    )

    executed_at = datetime(2025, 12, 4, 4, 55, 0, tzinfo=timezone.utc)
    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-match-late",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=executed_at,
    )

    await repository.update_fields(
        pending_order.id,
        {
            "status": OrderStatus.FILLED.value,
            "executed_at": executed_at,
            "filled_quantity": 1.0,
            "remaining_quantity": 0.0,
            "avg_fill_price": 6863.75,
        },
    )

    # Simulate a commission update that only carries aggregate status values
    # and arrives much later than the actual execution time.
    delayed_event = executed_at + timedelta(hours=8)
    trade_update = TradeUpdate(
        ib_order_id=0,
        commission=0.62,
        realized_pnl=-29.5,
        event_time=delayed_event,
        message={
            "source": "commissionReportEvent",
            "contract": {"symbol": "ES"},
            "order": {
                "symbol": "ES",
                "totalQuantity": 1.0,
                "account": "DU9956252",
                "action": "BUY",
            },
            "status": {
                "filled": 1.0,
                "remaining": 0.0,
                "avgFillPrice": 6863.75,
            },
            "commissionReport": {
                "commission": 0.62,
                "realizedPNL": -29.5,
            },
        },
    )

    matched = await service._match_order_by_context(trade_update)
    assert matched is not None
    assert matched.id == pending_order.id

    await service.shutdown()
    await engine.dispose()


async def test_contextual_match_allows_small_partial_without_explicit_last_fill(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="MES",
        side=OrderSide.SELL,
        quantity=10,
        order_type=OrderType.MARKET,
        client_order_id="partial-without-last",
        account="DU9956252",
    )

    executed_at = datetime(2025, 12, 4, 3, 26, 13, tzinfo=timezone.utc)
    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-partial-without-last",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=executed_at,
    )

    await repository.update_fields(
        pending_order.id,
        {
            "status": OrderStatus.FILLED.value,
            "executed_at": executed_at,
            "filled_quantity": 10.0,
            "remaining_quantity": 0.0,
            "avg_fill_price": 6858.75,
        },
    )

    delayed_event = executed_at + timedelta(hours=7)
    trade_update = TradeUpdate(
        ib_order_id=0,
        commission=0.62,
        realized_pnl=18.75,
        event_time=delayed_event,
        message={
            "source": "commissionReportEvent",
            "contract": {"symbol": "MES"},
            "status": {
                "filled": 1.0,
                "remaining": 0.0,
                "avgFillPrice": 6858.75,
            },
            "commissionReport": {
                "commission": 0.62,
                "realizedPNL": 18.75,
            },
        },
    )

    matched = await service._match_order_by_context(trade_update)
    assert matched is not None
    assert matched.id == pending_order.id

    await service.shutdown()
    await engine.dispose()


async def test_duplicate_fill_updates_do_not_double_count(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    submission = OrderSubmission(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="duplicate-fill",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-duplicate-fill",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=4242,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )

    assert final_order.id is not None
    assert final_order.ib_order_id == "4242"

    fill_message = {
        "source": "commissionReportEvent",
        "fill": {
            "commissionReport": {
                "execId": "EXEC-123",
                "commission": 0.63,
                "realizedPNL": 1.5,
            },
            "execution": {
                "execId": "EXEC-123",
                "orderId": 4242,
                "cumQty": 1.0,
                "avgPrice": 25976.75,
            },
        },
    }

    first_update = TradeUpdate(
        ib_order_id=4242,
        commission=0.63,
        realized_pnl=1.5,
        unrealized_pnl=0.0,
        filled=1.0,
        remaining=0.0,
        last_fill_quantity=1.0,
        event_time=now,
        client_order_id="duplicate-fill",
        message=fill_message,
    )

    after_first = await service.handle_trade_update(first_update)
    assert after_first is not None
    assert after_first.commission == pytest.approx(0.63)
    assert after_first.realized_pnl == pytest.approx(1.5)
    assert after_first.pnl == pytest.approx(1.5)

    duplicate_update = TradeUpdate(
        ib_order_id=4242,
        commission=0.63,
        realized_pnl=1.5,
        unrealized_pnl=0.0,
        filled=1.0,
        remaining=0.0,
        last_fill_quantity=1.0,
        event_time=now + timedelta(milliseconds=5),
        client_order_id="duplicate-fill",
        message=fill_message,
    )

    after_second = await service.handle_trade_update(duplicate_update)
    assert after_second is not None

    await service._flush_order_updates()

    stored = await repository.get_by_id(final_order.id)
    assert stored is not None
    assert stored.commission == pytest.approx(0.63)
    assert stored.realized_pnl == pytest.approx(1.5)
    assert stored.pnl == pytest.approx(1.5)
    fills = await repository.list_fills_for_order(final_order.id)
    assert len(fills) == 1

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_prefers_existing_order_for_conflicting_perm_id(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    perm_id = "PERM-777"
    existing = await repository.create(
        OrderRecord(
            symbol="ES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_perm_id=perm_id,
        )
    )
    assert existing.id is not None

    target = await repository.create(
        OrderRecord(
            symbol="ES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-2000",
        )
    )
    assert target.id is not None

    now = datetime.now(timezone.utc)
    fill_message = {
        "contract": {"symbol": "ES"},
        "fill": {
            "execution": {
                "execId": "EXEC-REASSIGN",
                "permId": perm_id,
                "time": now.strftime("%Y%m%d %H:%M:%S"),
                "shares": 1.0,
                "price": 4800.5,
                "symbol": "ES",
            },
            "commissionReport": {
                "execId": "EXEC-REASSIGN",
                "commission": 0.5,
                "realizedPNL": 0.25,
                "currency": "USD",
            },
        },
    }

    update = TradeUpdate(
        ib_order_id="IB-2000",
        filled=1.0,
        remaining=0.0,
        event_time=now,
        message=fill_message,
    )

    await service.handle_trade_update(update)

    refreshed_existing = await repository.get_by_id(existing.id)
    refreshed_target = await repository.get_by_id(target.id)
    assert refreshed_existing is not None
    assert refreshed_existing.ib_perm_id == perm_id
    assert refreshed_target is not None
    assert refreshed_target.ib_perm_id in (None, "")

    fills_existing = await repository.list_fills_for_order(existing.id)
    fills_target = await repository.list_fills_for_order(target.id)
    assert len(fills_existing) == 1
    assert fills_target == []

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_transfers_conflicting_perm_id_when_symbol_differs(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    perm_id = "PERM-MISMATCH"
    existing = await repository.create(
        OrderRecord(
            symbol="YM",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_perm_id=perm_id,
        )
    )
    assert existing.id is not None

    target = await repository.create(
        OrderRecord(
            symbol="ES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-7000",
        )
    )
    assert target.id is not None

    now = datetime.now(timezone.utc)
    fill_message = {
        "contract": {"symbol": "ESZ"},
        "fill": {
            "execution": {
                "execId": "EXEC-MISMATCH",
                "permId": perm_id,
                "time": now.strftime("%Y%m%d %H:%M:%S"),
                "shares": 1.0,
                "price": 4801.25,
                "symbol": "ES",
            },
            "commissionReport": {
                "execId": "EXEC-MISMATCH",
                "commission": 0.5,
                "realizedPNL": 0.5,
                "currency": "USD",
            },
        },
    }

    update = TradeUpdate(
        ib_order_id="IB-7000",
        filled=1.0,
        remaining=0.0,
        event_time=now,
        message=fill_message,
    )

    await service.handle_trade_update(update)

    refreshed_existing = await repository.get_by_id(existing.id)
    refreshed_target = await repository.get_by_id(target.id)
    assert refreshed_existing is not None
    assert refreshed_existing.ib_perm_id in (None, "")
    assert refreshed_target is not None
    assert refreshed_target.ib_perm_id == perm_id

    fills_existing = await repository.list_fills_for_order(existing.id)
    fills_target = await repository.list_fills_for_order(target.id)
    assert fills_existing == []
    assert len(fills_target) == 1

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_reassigns_perm_id_when_db_reports_conflict(orders_settings_factory, monkeypatch):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    perm_id = "PERM-CONFLICT"
    conflict = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_perm_id=perm_id,
        )
    )
    assert conflict.id is not None

    target = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-5000",
        )
    )
    assert target.id is not None

    original_update_fields = repository.update_fields

    async def flaky_update_fields(order_id, fields):
        if order_id == target.id and "ib_perm_id" in fields:
            raise IntegrityError("duplicate", None, None)
        return await original_update_fields(order_id, fields)

    original_get_perm = repository.get_by_ib_perm_id
    calls = {"count": 0}

    async def staged_get_by_perm(value):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return await original_get_perm(value)

    monkeypatch.setattr(repository, "update_fields", flaky_update_fields)
    monkeypatch.setattr(repository, "get_by_ib_perm_id", staged_get_by_perm)

    now = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id="IB-5000",
        filled=1.0,
        remaining=0.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "EXEC-CONFLICT",
                    "permId": perm_id,
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 6866.25,
                    "symbol": "MES",
                },
                "commissionReport": {
                    "execId": "EXEC-CONFLICT",
                    "commission": 0.5,
                    "realizedPNL": 0.25,
                },
            },
        },
    )

    await service.handle_trade_update(update)

    refreshed_conflict = await repository.get_by_id(conflict.id)
    refreshed_target = await repository.get_by_id(target.id)
    assert refreshed_conflict is not None
    assert refreshed_conflict.ib_perm_id in (None, "")
    assert refreshed_target is not None
    assert refreshed_target.ib_perm_id == perm_id

    await service.shutdown()
    await engine.dispose()


async def test_record_order_fill_returns_aware_timestamp(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    order = await repository.create(
        OrderRecord(
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
        )
    )
    assert order.id is not None

    now = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id=order.ib_order_id,
        filled=1.0,
        remaining=0.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "EXEC-AWARE",
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 25000.0,
                    "symbol": "MNQ",
                },
                "commissionReport": {
                    "execId": "EXEC-AWARE",
                    "commission": 0.4,
                    "realizedPNL": 0.25,
                },
            },
        },
    )

    recorded, timestamp, tracked = await service._record_order_fill(order, update)
    assert recorded is True
    assert timestamp is not None
    assert timestamp.tzinfo is not None
    assert tracked is True

    await service.shutdown()
    await engine.dispose()


async def test_record_order_fill_handles_index_alias_without_child_for_first_fill(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    order = await repository.create(
        OrderRecord(
            symbol="ES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-7000",
        )
    )
    assert order.id is not None

    now = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id="IB-7000",
        filled=1.0,
        remaining=0.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "EXEC-ALIAS",
                    "permId": "PERM-ALIAS",
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 6866.25,
                    "symbol": "MES",
                },
                "commissionReport": {
                    "execId": "EXEC-ALIAS",
                    "commission": 0.4,
                    "realizedPNL": 0.25,
                    "currency": "USD",
                },
            },
        },
    )

    recorded, timestamp, tracked = await service._record_order_fill(order, update)
    assert recorded is True
    assert timestamp is not None
    assert tracked is True

    fills = await repository.list_fills_for_order(order.id)
    assert len(fills) == 1

    all_orders = await repository.list(OrderQuery(symbol="ES"))
    child_orders = [record for record in all_orders if record.parent_order_id]
    assert child_orders == []

    await service.shutdown()
    await engine.dispose()


async def test_child_order_created_after_subsequent_fill(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    order = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=2,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-MULTI",
        )
    )
    assert order.id is not None

    now = datetime.now(timezone.utc)
    first_update = TradeUpdate(
        ib_order_id="IB-MULTI",
        filled=1.0,
        remaining=1.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "EXEC-FIRST",
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4800.0,
                    "symbol": "MES",
                }
            }
        },
    )

    recorded, _, _ = await service._record_order_fill(order, first_update)
    assert recorded is True

    all_after_first = await repository.list(OrderQuery(symbol="MES"))
    child_orders = [record for record in all_after_first if record.parent_order_id]
    assert child_orders == []

    order = await repository.get_by_id(order.id)
    assert order is not None

    second_update = TradeUpdate(
        ib_order_id="IB-MULTI",
        filled=2.0,
        remaining=0.0,
        event_time=now + timedelta(seconds=1),
        message={
            "fill": {
                "execution": {
                    "execId": "EXEC-SECOND",
                    "time": (now + timedelta(seconds=1)).strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4798.0,
                    "symbol": "MES",
                }
            }
        },
    )

    recorded_second, _, _ = await service._record_order_fill(order, second_update)
    assert recorded_second is True

    all_orders = await repository.list(OrderQuery(symbol="MES"))
    children = [record for record in all_orders if record.parent_order_id]
    assert len(children) == 1
    assert children[0].parent_order_id == str(order.id)

    await service.shutdown()
    await engine.dispose()


async def test_commission_always_positive(orders_settings_factory, monkeypatch):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    monkeypatch.setattr(service, "_ensure_flush_task", lambda: None)

    order = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-COMM-NEG",
        )
    )
    assert order.id is not None

    update = TradeUpdate(
        ib_order_id="IB-COMM-NEG",
        commission=-2.5,
        realized_pnl=0.0,
        filled=1.0,
        remaining=0.0,
        status="Filled",
    )

    await service.handle_trade_update(update)
    await service._flush_order_updates()

    refreshed = await repository.get_by_id(order.id)
    assert refreshed is not None
    assert refreshed.commission == pytest.approx(2.5)

    await service.shutdown()
    await engine.dispose()


async def test_filled_status_not_downgraded_by_pending_update(orders_settings_factory, monkeypatch):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    monkeypatch.setattr(service, "_ensure_flush_task", lambda: None)

    order = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            filled_quantity=1.0,
            remaining_quantity=0.0,
            ib_order_id="IB-FILLED",
        )
    )
    assert order.id is not None

    update = TradeUpdate(
        ib_order_id="IB-FILLED",
        status="PreSubmitted",
        filled=1.0,
        remaining=0.0,
    )

    result = await service.handle_trade_update(update)
    assert result is not None
    await service._flush_order_updates()

    refreshed = await repository.get_by_id(order.id)
    assert refreshed is not None
    assert refreshed.status is OrderStatus.FILLED
    assert refreshed.filled_quantity == pytest.approx(1.0)

    await service.shutdown()
    await engine.dispose()


async def test_symbol_mismatch_releases_exec_cache(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    order = await repository.create(
        OrderRecord(
            symbol="NQ",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-MISMATCH",
        )
    )
    assert order.id is not None

    exec_id = "EXEC-MISMATCH"
    service._exec_match_cache[exec_id] = order.id

    now = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id="IB-MISMATCH",
        filled=1.0,
        remaining=0.0,
        event_time=now,
        message={
            "contract": {"symbol": "ES"},
            "fill": {
                "execution": {
                    "execId": exec_id,
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4800.0,
                    "symbol": "ES",
                }
            },
        },
    )

    recorded, _, _ = await service._record_order_fill(order, update)
    assert recorded is False
    assert exec_id not in service._exec_match_cache

    await service.shutdown()
    await engine.dispose()


async def test_symbol_mismatch_resolves_via_context(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    es_order = await repository.create(
        OrderRecord(
            symbol="ES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            account="DU1",
        )
    )
    assert es_order.id is not None

    nq_order = await repository.create(
        OrderRecord(
            symbol="NQ",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            account="DU1",
            ib_order_id="IB-MIXED",
        )
    )
    assert nq_order.id is not None

    now = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id="IB-MIXED",
        filled=1.0,
        remaining=0.0,
        last_fill_price=4750.0,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "contract": {"symbol": "ES"},
            "fill": {
                "execution": {
                    "execId": "EXEC-CONTEXT",
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4750.0,
                    "symbol": "ES",
                    "side": "BUY",
                    "acctNumber": "DU1",
                },
                "commissionReport": {
                    "execId": "EXEC-CONTEXT",
                    "commission": 0.5,
                    "realizedPNL": 1.25,
                    "currency": "USD",
                },
            },
        },
    )

    recorded, _, _ = await service._record_order_fill(nq_order, update)
    assert recorded is True
    fills_es = await repository.list_fills_for_order(es_order.id)
    assert len(fills_es) == 1
    fills_nq = await repository.list_fills_for_order(nq_order.id)
    assert fills_nq == []

    await service.shutdown()
    await engine.dispose()


async def test_refresh_metrics_marks_inactive_when_no_fills(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    order = await repository.create(
        OrderRecord(
            symbol="ES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            filled_quantity=0.0,
            remaining_quantity=0.0,
        )
    )
    assert order.id is not None

    await service._refresh_order_metrics(order.id)
    refreshed = await repository.get_by_id(order.id)
    assert refreshed is not None
    assert refreshed.status is OrderStatus.INACTIVE

    await service.shutdown()
    await engine.dispose()


async def test_sync_with_broker_backfills_missing_commission(orders_settings_factory):
    engine, repository = await _create_repository()
    settings = orders_settings_factory()

    executed_at = (datetime.now(timezone.utc) - timedelta(days=2)).replace(microsecond=0)
    order = OrderRecord(
        symbol="AAPL",
        action=OrderSide.BUY.value,
        side=OrderSide.BUY,
        quantity=10.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        executed_at=executed_at,
        filled_quantity=10.0,
        remaining_quantity=0.0,
        commission=0.0,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
        fill_price=6900.0,
        avg_fill_price=6900.0,
        account="DU777",
        ib_order_id="7001",
        client_order_id="client-7001",
    )
    stored = await repository.create(order)
    assert stored.id is not None

    trade_update = TradeUpdate(
        ib_order_id=stored.ib_order_id,
        status="Filled",
        filled=10.0,
        remaining=0.0,
        commission=3.25,
        realized_pnl=5.75,
        event_time=datetime.now(timezone.utc),
        client_order_id=stored.client_order_id,
    )

    class BackfillIBClient:
        def __init__(self, update: TradeUpdate) -> None:
            self.update = update
            self.since_args: list[datetime | str | None] = []
            self.trade_update_handler = None

        def set_trade_update_handler(self, handler):
            self.trade_update_handler = handler

        async def request_open_orders(self):
            return []

        async def request_executions(self, since=None):
            self.since_args.append(since)
            return [self.update]

        async def disconnect(self):  # pragma: no cover - cleanup helper
            return None

    ib_client = BackfillIBClient(trade_update)
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=lambda: ib_client,
        publisher=None,
        flush_interval=0.05,
    )

    updates = await service.sync_with_broker()
    assert trade_update.metrics_only is True

    assert ib_client.since_args
    since_arg = ib_client.since_args[0]
    assert isinstance(since_arg, datetime)
    assert since_arg.tzinfo is timezone.utc
    expected_since = executed_at - timedelta(minutes=5)
    assert since_arg == expected_since

    assert updates
    await service._flush_order_updates()
    refreshed = await repository.get_by_id(stored.id)
    assert refreshed is not None
    assert refreshed.commission == pytest.approx(3.25)
    assert refreshed.realized_pnl == pytest.approx(5.75)
    assert refreshed.fill_price == pytest.approx(6900.0)

    await service.shutdown()
    await engine.dispose()


async def test_metrics_only_updates_only_fill_missing_metrics(orders_settings_factory, monkeypatch):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    monkeypatch.setattr(service, "_ensure_flush_task", lambda: None)

    stored = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1.0,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            fill_price=6900.0,
            avg_fill_price=6900.0,
            ib_order_id="IB-9900",
        )
    )

    now = datetime.now(timezone.utc)
    first_update = TradeUpdate(
        ib_order_id="IB-9900",
        commission=1.25,
        realized_pnl=4.5,
        avg_fill_price=2500.0,
        metrics_only=True,
        event_time=now,
    )

    await service.handle_trade_update(first_update)
    await service._flush_order_updates()

    refreshed = await repository.get_by_id(stored.id)
    assert refreshed is not None
    assert refreshed.commission == pytest.approx(1.25)
    assert refreshed.realized_pnl == pytest.approx(4.5)
    assert refreshed.fill_price == pytest.approx(6900.0)

    second_update = TradeUpdate(
        ib_order_id="IB-9900",
        commission=9.99,
        realized_pnl=7.77,
        metrics_only=True,
        event_time=now + timedelta(seconds=1),
    )

    await service.handle_trade_update(second_update)
    await service._flush_order_updates()

    refreshed_again = await repository.get_by_id(stored.id)
    assert refreshed_again is not None
    assert refreshed_again.commission == pytest.approx(1.25)
    assert refreshed_again.realized_pnl == pytest.approx(4.5)
    assert refreshed_again.fill_price == pytest.approx(6900.0)

    await service.shutdown()
    await engine.dispose()


async def test_zero_metrics_do_not_overwrite_nulls(orders_settings_factory, monkeypatch):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    monkeypatch.setattr(service, "_ensure_flush_task", lambda: None)

    stored = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1.0,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-ZERO",
        )
    )

    now = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id="IB-ZERO",
        commission=0.0,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
        event_time=now,
    )

    await service.handle_trade_update(update)
    await service._flush_order_updates()

    refreshed = await repository.get_by_id(stored.id)
    assert refreshed is not None
    assert refreshed.commission is None
    assert refreshed.realized_pnl is None
    assert refreshed.unrealized_pnl is None
    assert refreshed.pnl is None

    await service.shutdown()
    await engine.dispose()


async def test_fill_aggregation_skips_zero_metrics(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    order = await repository.create(
        OrderRecord(
            symbol="MES",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            ib_order_id="IB-AGG-ZERO",
        )
    )
    assert order.id is not None

    now = datetime.now(timezone.utc)
    update = TradeUpdate(
        ib_order_id="IB-AGG-ZERO",
        filled=1.0,
        remaining=0.0,
        event_time=now,
        message={
            "fill": {
                "execution": {
                    "execId": "EXEC-AGG-ZERO",
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4800.0,
                    "symbol": "MES",
                },
                "commissionReport": {
                    "execId": "EXEC-AGG-ZERO",
                    "commission": 0.0,
                    "realizedPNL": 0.0,
                    "currency": "USD",
                },
            },
        },
    )

    recorded, _, _ = await service._record_order_fill(order, update)
    assert recorded is True

    refreshed = await repository.get_by_id(order.id)
    assert refreshed is not None
    assert refreshed.commission is None
    assert refreshed.realized_pnl is None
    assert refreshed.pnl is None

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_matches_order_by_context_when_identifiers_conflict(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    execution_time = (datetime.now(timezone.utc) - timedelta(minutes=10)).replace(microsecond=0)
    order = OrderRecord(
        symbol="ES",
        action=OrderSide.SELL.value,
        side=OrderSide.SELL,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        executed_at=execution_time,
        order_timestamp=execution_time - timedelta(seconds=30),
        filled_quantity=1.0,
        remaining_quantity=0.0,
        account="DU123",
        commission=None,
        realized_pnl=None,
    )
    stored = await repository.create(order)
    assert stored.id is not None

    other = OrderRecord(
        symbol="ES",
        action=OrderSide.SELL.value,
        side=OrderSide.SELL,
        quantity=2.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        executed_at=execution_time + timedelta(hours=1),
        order_timestamp=execution_time + timedelta(minutes=5),
        filled_quantity=2.0,
        remaining_quantity=0.0,
        account="DU123",
        commission=None,
        realized_pnl=None,
    )
    await repository.create(other)

    trade_message = {
        "source": "test",
        "contract": {"symbol": "ES", "localSymbol": "ESH5", "tradingClass": "ES"},
        "order": {"action": "SELL", "totalQuantity": 1, "account": "DU123"},
        "status": {
            "filled": 1.0,
            "remaining": 0.0,
            "avgFillPrice": 4865.25,
            "lastFillPrice": 4865.25,
        },
        "fill": {
            "execution": {
                "side": "SELL",
                "shares": 1,
                "avgPrice": 4865.25,
                "price": 4865.25,
                "acctNumber": "DU123",
            }
        },
    }

    trade_update = TradeUpdate(
        ib_order_id="unmatched-ib-id",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        avg_fill_price=4865.25,
        commission=2.5,
        realized_pnl=5.75,
        event_time=execution_time,
        message=trade_message,
    )

    matched = await service.handle_trade_update(trade_update)
    assert matched is not None
    assert matched.id == stored.id

    await service._flush_order_updates()
    refreshed = await repository.get_by_id(stored.id)
    assert refreshed is not None
    assert refreshed.commission == pytest.approx(2.5)
    assert refreshed.realized_pnl == pytest.approx(5.75)

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_falls_back_to_symbol_agnostic_match(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    execution_time = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(microsecond=0)
    order = OrderRecord(
        symbol="ESU5",
        action=OrderSide.BUY.value,
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        executed_at=execution_time,
        filled_quantity=1.0,
        remaining_quantity=0.0,
        account="DU555",
        commission=None,
        realized_pnl=None,
    )
    stored = await repository.create(order)
    assert stored.id is not None

    # IB contract data references a different contract month, ensuring symbol filters miss.
    trade_message = {
        "source": "test",
        "contract": {"symbol": "ESZ5", "localSymbol": "ESZ5", "tradingClass": "ES"},
        "order": {"action": "BUY", "totalQuantity": 1, "account": "DU555"},
        "status": {
            "filled": 1.0,
            "remaining": 0.0,
            "avgFillPrice": 4860.25,
            "lastFillPrice": 4860.25,
        },
    }

    trade_update = TradeUpdate(
        ib_order_id="unmatched-ib-id-2",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        avg_fill_price=4860.25,
        commission=3.5,
        realized_pnl=4.2,
        event_time=execution_time,
        message=trade_message,
    )

    matched = await service.handle_trade_update(trade_update)
    assert matched is not None
    assert matched.id == stored.id

    await service._flush_order_updates()
    refreshed = await repository.get_by_id(stored.id)
    assert refreshed is not None
    assert refreshed.commission == pytest.approx(3.5)
    assert refreshed.realized_pnl == pytest.approx(4.2)

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_partial_quantity_matches_large_order(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )

    order = OrderRecord(
        symbol="MNQ",
        action=OrderSide.BUY.value,
        side=OrderSide.BUY,
        quantity=10.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        executed_at=datetime.now(timezone.utc) - timedelta(minutes=30),
        filled_quantity=10.0,
        remaining_quantity=0.0,
        account="DU9956252",
    )
    stored = await repository.create(order)
    assert stored.id is not None

    trade_message = {
        "source": "test",
        "contract": {"symbol": "MNQ", "localSymbol": "MNQZ5", "tradingClass": "MNQ"},
        "order": {"action": "BUY", "totalQuantity": 1, "account": "DU9956252"},
        "status": {
            "filled": 1.0,
            "remaining": 9.0,
            "avgFillPrice": 25600.0,
            "lastFillPrice": 25600.0,
            "permId": "partial-perm",
        },
        "execution": {"execId": "exec-partial", "permId": "partial-perm"},
    }

    trade_update = TradeUpdate(
        ib_order_id=0,
        status="Filled",
        filled=1.0,
        remaining=9.0,
        avg_fill_price=25600.0,
        last_fill_quantity=1.0,
        commission=0.62,
        realized_pnl=15.0,
        event_time=datetime.now(timezone.utc) - timedelta(minutes=25),
        message=trade_message,
    )

    matched = await service.handle_trade_update(trade_update)
    assert matched is not None
    assert matched.id == stored.id

    await service._flush_order_updates()
    refreshed = await repository.get_by_id(stored.id)
    assert refreshed is not None
    assert refreshed.commission == pytest.approx(0.62)
    assert refreshed.realized_pnl == pytest.approx(15.0)

    await service.shutdown()
    await engine.dispose()


async def test_commission_report_zero_does_not_override_existing_value(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
    )

    submission = OrderSubmission(
        symbol="GC",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="commission-zero-guard",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-commission-zero",
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=7777,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "NYMEX"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
    )

    assert final_order.ib_order_id == "7777"

    initial_update = TradeUpdate(
        ib_order_id=7777,
        commission=2.5,
        event_time=now,
        client_order_id="commission-zero-guard",
        message={"commissionReport": {"commission": 2.5}},
    )

    after_initial = await service.handle_trade_update(initial_update)
    assert after_initial is not None
    assert after_initial.commission == pytest.approx(2.5)

    zero_update = TradeUpdate(
        ib_order_id=7777,
        commission=0.0,
        event_time=now + timedelta(seconds=1),
        client_order_id="commission-zero-guard",
        message={"commissionReport": {"commission": 0.0}},
    )

    after_zero = await service.handle_trade_update(zero_update)
    assert after_zero is not None
    assert after_zero.commission == pytest.approx(2.5)

    stored_after_zero = await repository.get_by_id(after_zero.id)
    assert stored_after_zero is not None
    assert stored_after_zero.commission == pytest.approx(2.5)

    await service.shutdown()
    await engine.dispose()


async def test_out_of_order_event_time_does_not_block_commission_updates(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    submission = OrderSubmission(
        symbol="GC",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.MARKET,
        client_order_id="out-of-order-test",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-out-of-order",
        sec_type="FUT",
        exchange="COMEX",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=7777,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "COMEX"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="COMEX",
        tif="DAY",
    )

    assert final_order.ib_order_id == "7777"

    later_time = now + timedelta(minutes=5)
    earlier_time = now - timedelta(minutes=5)

    status_update = TradeUpdate(
        ib_order_id=7777,
        status="Submitted",
        event_time=later_time,
        client_order_id="out-of-order-test",
    )

    result_after_status = await service.handle_trade_update(status_update)
    assert result_after_status is not None

    commission_update = TradeUpdate(
        ib_order_id=7777,
        commission=2.5,
        realized_pnl=1.0,
        unrealized_pnl=0.5,
        event_time=earlier_time,
        client_order_id="out-of-order-test",
    )

    updated_order = await service.handle_trade_update(commission_update)
    assert updated_order is not None

    await asyncio.sleep(service._flush_interval * 2)

    assert updated_order.commission == pytest.approx(2.5)
    assert updated_order.realized_pnl == pytest.approx(1.0)
    assert updated_order.unrealized_pnl == pytest.approx(0.5)
    assert updated_order.pnl == pytest.approx(1.5)

    stored = await repository.get_by_id(updated_order.id)
    assert stored is not None
    assert stored.commission == pytest.approx(2.5)
    assert stored.realized_pnl == pytest.approx(1.0)
    assert stored.unrealized_pnl == pytest.approx(0.5)
    assert stored.pnl == pytest.approx(1.5)

    await service.shutdown()
    await engine.dispose()


async def test_zero_commission_update_does_not_override_existing_value(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    submission = OrderSubmission(
        symbol="CL",
        side=OrderSide.BUY,
        quantity=2,
        order_type=OrderType.MARKET,
        client_order_id="commission-test",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-commission",
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=5555,
        status="Submitted",
        filled=0.0,
        remaining=2.0,
        avg_fill_price=None,
        contract={"exchange": "NYMEX"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
    )

    assert final_order.ib_order_id == "5555"

    commission_update = TradeUpdate(
        ib_order_id=5555,
        commission=3.25,
        realized_pnl=4.5,
        unrealized_pnl=1.75,
        event_time=now,
        client_order_id="commission-test",
        message={
            "source": "commissionReportEvent",
            "commissionReport": {"commission": 3.25},
        },
    )

    updated = await service.handle_trade_update(commission_update)
    assert updated is not None
    assert updated.commission == pytest.approx(3.25)

    stale_zero_update = TradeUpdate(
        ib_order_id=5555,
        status="Filled",
        commission=0.0,
        event_time=now + timedelta(seconds=1),
        client_order_id="commission-test",
        message={
            "source": "orderStatusEvent",
            "commissionReport": {},
        },
    )

    refreshed = await service.handle_trade_update(stale_zero_update)
    assert refreshed is not None

    await asyncio.sleep(service._flush_interval * 2)

    assert refreshed.commission == pytest.approx(3.25)

    stored = await repository.get_by_id(refreshed.id)
    assert stored is not None
    assert stored.commission == pytest.approx(3.25)

    await service.shutdown()
    await engine.dispose()


async def test_zero_pnl_update_without_details_is_ignored(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    submission = OrderSubmission(
        symbol="CL",
        side=OrderSide.BUY,
        quantity=2,
        order_type=OrderType.MARKET,
        client_order_id="pnl-test",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-pnl",
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
        now=now,
    )

    order_result = OrderResult(
        order_id=7777,
        status="Submitted",
        filled=0.0,
        remaining=2.0,
        avg_fill_price=None,
        contract={"exchange": "NYMEX"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="NYMEX",
        tif="DAY",
    )

    assert final_order.ib_order_id == "7777"

    rich_update = TradeUpdate(
        ib_order_id=7777,
        status="Filled",
        filled=2.0,
        remaining=0.0,
        commission=4.75,
        realized_pnl=3250.0,
        unrealized_pnl=0.0,
        event_time=now + timedelta(milliseconds=10),
        client_order_id="pnl-test",
        message={
            "source": "commissionReportEvent",
            "commissionReport": {
                "commission": 4.75,
                "realizedPNL": 3250.0,
                "unrealizedPNL": 0.0,
            },
        },
    )

    enriched = await service.handle_trade_update(rich_update)
    assert enriched is not None
    assert enriched.realized_pnl == pytest.approx(3250.0)
    assert enriched.commission == pytest.approx(4.75)

    zero_update = TradeUpdate(
        ib_order_id=7777,
        status="Submitted",
        realized_pnl=0.0,
        unrealized_pnl=0.0,
        commission=0.0,
        event_time=now + timedelta(milliseconds=20),
        client_order_id="pnl-test",
        message={
            "source": "orderStatusEvent",
            "commissionReport": {},
        },
    )

    retained = await service.handle_trade_update(zero_update)
    assert retained is not None

    await asyncio.sleep(service._flush_interval * 2)

    assert retained.realized_pnl == pytest.approx(3250.0)
    assert retained.commission == pytest.approx(4.75)

    stored = await repository.get_by_id(retained.id)
    assert stored is not None
    assert stored.realized_pnl == pytest.approx(3250.0)
    assert stored.commission == pytest.approx(4.75)

    await service.shutdown()
    await engine.dispose()


async def test_trade_updates_buffer_with_only_ib_identifier(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    submission = OrderSubmission(
        symbol="MSFT",
        side=OrderSide.SELL,
        quantity=4,
        order_type=OrderType.MARKET,
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-ib-only",
        sec_type="STK",
        exchange="SMART",
        tif="DAY",
        now=now,
    )

    early_update = TradeUpdate(
        ib_order_id=4321,
        status="Filled",
        filled=4.0,
        remaining=0.0,
        commission=2.0,
        realized_pnl=6.5,
        event_time=now,
    )

    result = await service.handle_trade_update(early_update)
    assert result is None

    cache_key = str(early_update.ib_order_id)
    async with service._pending_updates_lock:
        assert cache_key in service._pending_updates
        assert early_update in service._pending_updates[cache_key]

    order_result = OrderResult(
        order_id=4321,
        status="Submitted",
        filled=0.0,
        remaining=4.0,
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

    assert final_order.ib_order_id == "4321"
    assert final_order.filled_quantity == pytest.approx(4.0)
    assert final_order.remaining_quantity == pytest.approx(0.0)
    assert final_order.commission == pytest.approx(2.0)
    assert final_order.pnl == pytest.approx(6.5)

    async with service._pending_updates_lock:
        assert cache_key not in service._pending_updates

    await service.shutdown()
    await engine.dispose()


async def test_ib_order_id_reassignment_releases_stale_record(orders_settings_factory):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    stale_order = OrderRecord(
        symbol="ES",
        action=OrderSide.BUY.value,
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
        ib_order_id="7890",
        client_order_id="stale-client",
        filled_quantity=1.0,
        remaining_quantity=0.0,
        commission=1.23,
        pnl=5.67,
        realized_pnl=5.67,
    )
    stale_order = await repository.create(stale_order)
    assert stale_order.id is not None

    submission = OrderSubmission(
        symbol="ES",
        side=OrderSide.BUY,
        quantity=1.0,
        order_type=OrderType.MARKET,
        client_order_id="live-client",
    )
    now = datetime.now(timezone.utc)

    pending_order = await service._create_pending_record(
        submission,
        command_id="cmd-reassign",
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
        now=now,
    )

    early_update = TradeUpdate(
        ib_order_id=7890,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        commission=4.2,
        realized_pnl=7.8,
        last_fill_quantity=1.0,
        event_time=now,
        message={
            "source": "commissionReportEvent",
            "fill": {
                "execution": {
                    "execId": "exec-reassign-1",
                    "time": now.strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4300.0,
                },
                "commissionReport": {
                    "execId": "exec-reassign-1",
                    "commission": 4.2,
                    "realizedPNL": 7.8,
                },
            },
        },
    )

    applied_stale = await service.handle_trade_update(early_update)
    assert applied_stale is not None
    assert applied_stale.id == stale_order.id

    order_result = OrderResult(
        order_id=7890,
        status="Submitted",
        filled=0.0,
        remaining=1.0,
        avg_fill_price=None,
        contract={"exchange": "CME"},
    )

    final_order = await service._finalise_submission(
        pending_order,
        submission,
        order_result,
        sec_type="FUT",
        exchange="CME",
        tif="DAY",
    )

    assert final_order.ib_order_id == "7890"
    assert final_order.id is not None
    assert final_order.commission is None
    assert final_order.realized_pnl is None
    assert final_order.pnl is None
    assert final_order.filled_quantity == pytest.approx(1.0)
    assert final_order.remaining_quantity == pytest.approx(0.0)

    reloaded_stale = await repository.get_by_id(stale_order.id)
    assert reloaded_stale is not None
    assert reloaded_stale.ib_order_id is None
    # Reassignment should not erase historical trade metrics from filled orders.
    assert reloaded_stale.commission == pytest.approx(4.2)
    assert reloaded_stale.realized_pnl == pytest.approx(7.8)

    trade_update = TradeUpdate(
        ib_order_id=7890,
        commission=5.5,
        realized_pnl=8.75,
        unrealized_pnl=1.1,
        status="Filled",
        filled=1.0,
        remaining=0.0,
        last_fill_quantity=1.0,
        event_time=now + timedelta(seconds=1),
        client_order_id="live-client",
        message={
            "source": "commissionReportEvent",
            "fill": {
                "execution": {
                    "execId": "exec-reassign-2",
                    "time": (now + timedelta(seconds=1)).strftime("%Y%m%d %H:%M:%S"),
                    "shares": 1.0,
                    "price": 4350.0,
                },
                "commissionReport": {
                    "execId": "exec-reassign-2",
                    "commission": 5.5,
                    "realizedPNL": 8.75,
                    "unrealizedPNL": 1.1,
                },
            },
        },
    )

    updated_order = await service.handle_trade_update(trade_update)
    assert updated_order is not None
    assert updated_order.id == final_order.id
    assert updated_order.commission == pytest.approx(5.5)
    assert updated_order.realized_pnl == pytest.approx(8.75)
    assert updated_order.unrealized_pnl == pytest.approx(1.1)

    await asyncio.sleep(service._flush_interval * 2)

    stored_final = await repository.get_by_id(updated_order.id)
    assert stored_final is not None
    assert stored_final.commission == pytest.approx(5.5)
    assert stored_final.realized_pnl == pytest.approx(8.75)
    assert stored_final.unrealized_pnl == pytest.approx(1.1)

    await service.shutdown()
    await engine.dispose()


async def test_rejected_order_updates_persist_rejection_reason_and_pnl(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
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
    assert result is not None
    assert result.rejection_reason == "insufficient margin"
    assert result.commission == pytest.approx(4.5)
    assert result.pnl == pytest.approx(-10.5)

    await asyncio.sleep(service._flush_interval * 2)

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

    await asyncio.sleep(service._flush_interval * 2)

    stored = await repository.get_by_id(final_order.id or -1)
    assert stored is not None
    assert stored.rejection_reason == "insufficient margin"
    assert stored.realized_pnl == pytest.approx(-12.25)
    assert stored.unrealized_pnl == pytest.approx(1.75)
    assert stored.pnl == pytest.approx(-10.5)

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_infers_filled_status_from_quantities(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    order = await repository.create(
        OrderRecord(
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=2.0,
            status=OrderStatus.SUBMITTED,
            filled_quantity=1.0,
            remaining_quantity=1.0,
            ib_order_id="2001",
            order_type=OrderType.MARKET,
        )
    )

    event_time = datetime(2024, 1, 1, tzinfo=timezone.utc)
    update = TradeUpdate(
        ib_order_id="2001",
        filled=2.0,
        remaining=0.0,
        event_time=event_time,
    )

    updated = await service._apply_trade_update(order, update)

    await asyncio.sleep(service._flush_interval * 2)

    assert updated.status is OrderStatus.FILLED
    assert updated.remaining_quantity == pytest.approx(0.0)
    assert updated.filled_quantity == pytest.approx(2.0)

    stored = await repository.get_by_id(order.id or -1)
    assert stored is not None
    assert stored.status is OrderStatus.FILLED
    assert stored.remaining_quantity == pytest.approx(0.0)
    assert stored.filled_quantity == pytest.approx(2.0)
    assert stored.executed_at == event_time.replace(tzinfo=None)

    status_channel = service._channel(settings.redis_status_channel)
    status_messages = [
        message
        for channel, message in publisher.messages
        if channel == status_channel
    ]
    assert status_messages
    status_payload = status_messages[-1]
    assert status_payload["status"] == OrderStatus.FILLED.value
    assert status_payload["status_changed"] is True

    fill_channel = service._channel(settings.redis_fill_channel)
    fill_messages = [
        message
        for channel, message in publisher.messages
        if channel == fill_channel
    ]
    assert fill_messages
    fill_payload = fill_messages[-1]
    assert fill_payload["fill_delta"] == pytest.approx(1.0)
    assert fill_payload["status"] == OrderStatus.FILLED.value

    await service.shutdown()
    await engine.dispose()


async def test_trade_update_does_not_override_explicit_terminal_state(
    orders_settings_factory,
):
    engine, repository = await _create_repository()
    publisher = DummyPublisher()
    settings = orders_settings_factory()
    service = OrderExecutionService(
        repository,
        settings,
        ib_client_factory=None,
        publisher=publisher,  # type: ignore[arg-type]
        flush_interval=0.05,
    )


    order = await repository.create(
        OrderRecord(
            symbol="MSFT",
            side=OrderSide.SELL,
            quantity=1.0,
            status=OrderStatus.SUBMITTED,
            filled_quantity=0.0,
            remaining_quantity=1.0,
            ib_order_id="2002",
            order_type=OrderType.LIMIT,
        )
    )

    event_time = datetime(2024, 2, 2, tzinfo=timezone.utc)
    update = TradeUpdate(
        ib_order_id="2002",
        status="Cancelled",
        filled=1.0,
        remaining=0.0,
        event_time=event_time,
    )

    updated = await service._apply_trade_update(order, update)

    await asyncio.sleep(service._flush_interval * 2)

    assert updated.status is OrderStatus.CANCELLED
    assert updated.remaining_quantity == pytest.approx(0.0)
    assert updated.filled_quantity == pytest.approx(1.0)
    assert updated.executed_at is None

    stored = await repository.get_by_id(order.id or -1)
    assert stored is not None
    assert stored.status is OrderStatus.CANCELLED
    assert stored.remaining_quantity == pytest.approx(0.0)
    assert stored.filled_quantity == pytest.approx(1.0)
    assert stored.executed_at is None

    status_channel = service._channel(settings.redis_status_channel)
    status_messages = [
        message
        for channel, message in publisher.messages
        if channel == status_channel
    ]
    assert status_messages
    status_payload = status_messages[-1]
    assert status_payload["status"] == OrderStatus.CANCELLED.value
    assert status_payload["status_changed"] is True

    fill_channel = service._channel(settings.redis_fill_channel)
    fill_messages = [
        message
        for channel, message in publisher.messages
        if channel == fill_channel
    ]
    assert fill_messages
    fill_payload = fill_messages[-1]
    assert fill_payload["fill_delta"] == pytest.approx(1.0)
    assert fill_payload["status"] == OrderStatus.CANCELLED.value

    await service.shutdown()
    await engine.dispose()


def test_normalize_symbol_for_match_strips_contract_month():
    assert OrderExecutionService._normalize_symbol_for_match("YMZ") == "YM"
    assert OrderExecutionService._normalize_symbol_for_match("YMZ5") == "YM"
    assert OrderExecutionService._normalize_symbol_for_match("MESM4") == "ES"
    assert OrderExecutionService._normalize_symbol_for_match("ES") == "ES"
