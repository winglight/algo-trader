from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import PositionItem
from algo_trader_broker_sdk.errors import BrokerOrderError
from ati_shared_sdk.common.options.errors import OptionDomainError

from src.broker_runner.position_limits import verify_quantity
from src.orders import stock_position_close
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSide, OrderSource, OrderStatus, OrderType, PositionEffect
from src.orders.routes.orders import OrderSubmissionPayload
from src.orders.service import OrderExecutionError, OrderExecutionService
from src.server.routes.orders import _build_order_from_position, _normalise_submission_payload
from tests.broker_runner.test_position_quantity_limits import fixture


NOW = datetime(2026, 12, 8, 7, 8, tzinfo=timezone.utc)


class Clock(datetime):
    instant = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.instant


def calendar(opened, closed):
    return [{"symbol": "AAPL", "sessionOpen": opened.isoformat(), "sessionClose": closed.isoformat()}]


def scenario(monkeypatch):
    monkeypatch.setattr(stock_position_close, "datetime", Clock)
    position = PositionItem("DU_TEST", 123, "AAPL", "STK", "NASDAQ", "USD", 1, 100)
    wire = _normalise_submission_payload(_build_order_from_position(
        position, requested_symbol="AAPL", double_quantity=False, source_tag="close-position",
    ))
    submission = OrderSubmissionPayload.model_validate(wire).to_submission()
    previous = OrderRecord(
        id=1, adapter_id="ibkr_paper", account="DU_TEST", adapter_order_id="70", adapter_order_ref="999",
        client_order_id="old-close", symbol="AAPL", sec_type="STK", contract_fingerprint="conid:123",
        order_type=OrderType.MARKET, order_source=OrderSource.MANUAL, position_effect=PositionEffect.CLOSE,
        side=OrderSide.SELL, quantity=1, filled_quantity=0, status=OrderStatus.CANCELLED,
        raw_payload={"source": "close-position"},
    )
    message = {
        "source": "orderStatusEvent",
        "order": {"account": "DU_TEST", "action": "SELL", "orderType": "MKT",
                  "outsideRth": False, "orderRef": "old-close"},
        "contract": {"secType": "STK", "symbol": "AAPL", "conId": 123},
    }
    working = [SimpleNamespace(adapter_id="ibkr_paper", adapter_order_id="70", adapter_order_ref="999",
                               client_order_id="old-close", status="PreSubmitted", filled=0, remaining=1, message=message)]
    completed = [SimpleNamespace(adapter_id="ibkr_paper", adapter_order_id="70", adapter_order_ref="999",
                                 client_order_id="old-close", status="Cancelled", filled=0, message=message)]
    control, adapter, _, target, _ = fixture("AAPL")
    adapter.adapter_id = "ibkr_paper"
    adapter.get_positions.return_value = [position]
    adapter.request_open_orders_for_quantity_limit = AsyncMock(side_effect=lambda: list(working))

    async def cancel(_):
        working.clear()

    async def send(request):
        try:
            await verify_quantity(control, adapter, request, target)
        except OptionDomainError as exc:
            raise BrokerOrderError(str(exc), code=exc.code) from exc
        return "native-ack"

    broker = SimpleNamespace(
        request_session_calendar=AsyncMock(return_value=calendar(
            NOW - timedelta(hours=5), NOW + timedelta(hours=17))),
        request_contract_details=AsyncMock(return_value=[{"contract": {"conId": 123}, "minTick": .01}]),
        request_market_snapshot=AsyncMock(return_value={
            "contract": {"conId": 123}, "dataFeed": "IBKR_LIVE", "dataQuality": "CURRENT",
            "timestamp": NOW.isoformat(), "bid": "102.35", "ask": "102.41",
        }),
        request_open_orders=AsyncMock(side_effect=lambda: list(working)),
        request_completed_orders=AsyncMock(return_value=completed),
        retained_trade_callbacks_for_client=AsyncMock(side_effect=lambda *_: list(working or completed)),
        cancel_order=AsyncMock(side_effect=cancel),
        place_stock_order=AsyncMock(side_effect=send),
    )
    repo = SimpleNamespace(list_close_admission_orders=AsyncMock(return_value=[previous]),
                           update_fields=AsyncMock(return_value=previous), get_by_id=AsyncMock(return_value=None))
    service = OrderExecutionService(repo, OrdersServiceSettings())
    service._ensure_ib_client = AsyncMock(return_value=broker)
    service._guarded_runner_client = broker
    service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
    service._load_open_position = AsyncMock(return_value=position)
    service._maybe_publish_status = AsyncMock()
    service._maybe_schedule_market_timeout = lambda *_: None
    service._mark_submission_failed = AsyncMock()

    async def persist(payload, *_):
        return replace(previous, id=2, order_type=payload.order_type,
                       limit_price=payload.limit_price, status=OrderStatus.SUBMITTED)

    service._create_pending_record = AsyncMock(side_effect=persist)
    service._finalise_submission = AsyncMock(return_value="native-ack")
    return service, submission, broker, working, completed, adapter


@pytest.mark.asyncio
async def test_premarket_close_replaces_the_native_order_even_if_ledger_says_cancelled(monkeypatch):
    service, submission, broker, _, _, _ = scenario(monkeypatch)

    assert await service.submit_order(submission) == "native-ack"

    broker.cancel_order.assert_awaited_once_with("70")
    broker.request_open_orders.assert_not_awaited()
    broker.request_completed_orders.assert_not_awaited()
    request = broker.place_stock_order.await_args.args[0]
    assert (request.account, request.contract_id, request.position_effect) == ("DU_TEST", 123, "CLOSE")
    assert (request.order_type, request.limit_price, request.outside_rth, request.tif) == ("LMT", 102.35, True, "DAY")
    pending = service._finalise_submission.await_args.args[0]
    assert pending.order_type is OrderType.LIMIT
    assert pending.limit_price == 102.35


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["closed", "stale", "delayed", "wrong-contract"])
async def test_unavailable_extended_close_never_cancels_or_dispatches(monkeypatch, failure):
    service, submission, broker, _, _, _ = scenario(monkeypatch)
    if failure == "closed":
        broker.request_session_calendar.return_value = calendar(
            NOW + timedelta(minutes=1), NOW + timedelta(hours=12))
    elif failure == "stale":
        broker.request_market_snapshot.return_value["timestamp"] = (NOW - timedelta(seconds=6)).isoformat()
    elif failure == "delayed":
        broker.request_market_snapshot.return_value["dataQuality"] = "DELAYED"
    else:
        broker.request_market_snapshot.return_value["contract"]["conId"] = 456

    with pytest.raises(OrderExecutionError, match="IBKR"):
        await service.submit_order(submission)

    broker.cancel_order.assert_not_awaited()
    broker.place_stock_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_regular_session_keeps_the_market_close(monkeypatch):
    service, submission, broker, working, _, _ = scenario(monkeypatch)
    monkeypatch.setattr(Clock, "instant", NOW + timedelta(hours=8))
    working.clear()

    assert await service.submit_order(submission) == "native-ack"
    assert broker.place_stock_order.await_args.args[0].order_type == "MKT"
    broker.request_market_snapshot.assert_not_awaited()
    broker.cancel_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_previous_fill_during_cancel_stops_replacement(monkeypatch):
    service, submission, broker, _, completed, _ = scenario(monkeypatch)
    completed[0].status = "Filled"
    completed[0].filled = 1

    assert await service.submit_order(submission) != "native-ack"

    broker.cancel_order.assert_awaited_once()
    broker.place_stock_order.assert_not_awaited()
    failure = service._mark_submission_failed.await_args.args[1]
    assert "cancelled without a fill" in str(failure)


@pytest.mark.asyncio
async def test_unowned_native_order_is_never_cancelled(monkeypatch):
    service, submission, broker, working, _, _ = scenario(monkeypatch)
    working[0].message["order"]["orderRef"] = "outside-order"

    assert await service.submit_order(submission) != "native-ack"

    broker.cancel_order.assert_not_awaited()
    failure = service._mark_submission_failed.await_args.args[1]
    assert isinstance(failure, OrderExecutionError)
    assert "awaiting its native result" in str(failure)


@pytest.mark.asyncio
async def test_a_different_native_position_cannot_cover_the_exact_close(monkeypatch):
    service, submission, broker, working, _, adapter = scenario(monkeypatch)
    working.clear()
    adapter.get_positions.return_value = [
        PositionItem("DU_TEST", 456, "AAPL", "STK", "NASDAQ", "USD", 1, 100),
    ]

    assert await service.submit_order(submission) != "native-ack"

    failure = service._mark_submission_failed.await_args.args[1]
    assert isinstance(failure, BrokerOrderError)
    assert failure.code == "POSITION_REDUCTION_UNCONFIRMED"
