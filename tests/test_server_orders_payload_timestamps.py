from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.server.orders import OrderRecordPayload
from src.server.routes import orders
from src.server.routes.orders import (
    _build_order_from_position,
    _normalise_submission_payload,
)


def test_order_payload_normalizes_executed_at_like_other_timestamps() -> None:
    payload = {
        "id": 1,
        "adapter_id": "fixture-adapter",
        "symbol": "MNQ",
        "status": "Filled",
        "created_at": "2026-02-12 00:27:32",
        "updated_at": "2026-02-12 04:14:49",
        "executed_at": "2026-02-12 00:27:33",
    }

    record = OrderRecordPayload.model_validate(payload)
    serialised = record.model_dump(mode="json")

    assert serialised["created_at"] == "2026-02-12T00:27:32"
    assert serialised["updated_at"] == "2026-02-12T04:14:49"
    assert serialised["executed_at"] == "2026-02-12T00:27:33"


def test_submission_payload_defaults_order_source_to_manual() -> None:
    payload = {
        "symbol": "mnq",
        "side": "buy",
        "quantity": 1,
        "order_type": "mkt",
    }
    normalized = _normalise_submission_payload(payload)
    assert normalized["order_source"] == "manual"


def test_submission_payload_maps_dashboard_source_to_manual() -> None:
    payload = {
        "symbol": "mnq",
        "side": "buy",
        "quantity": 1,
        "order_type": "mkt",
        "source": "dashboard",
    }
    normalized = _normalise_submission_payload(payload)
    assert normalized["order_source"] == "manual"


def test_build_close_position_payload_marks_reduce_only_flags() -> None:
    position = SimpleNamespace(
        symbol="MES",
        position=2.0,
        sec_type="FUT",
        account="DU123",
        currency="USD",
        exchange="CME",
    )
    payload = _build_order_from_position(
        position,
        requested_symbol="MES",
        double_quantity=False,
        source_tag="close-position",
    )
    assert payload["close_position"] is True
    assert payload["reduce_only"] is True
    assert payload["position_effect"] == "CLOSE"


def test_manual_stock_close_keeps_close_semantics_through_orders_and_runner() -> None:
    import asyncio
    from unittest.mock import AsyncMock
    from src.orders.config import OrdersServiceSettings
    from src.orders.models import PositionEffect
    from src.orders.routes.orders import OrderSubmissionPayload
    from src.orders.service import OrderExecutionService

    position = SimpleNamespace(symbol='QQQ', position=-40, sec_type='STK', account=None,
        currency='USD', exchange='SMART', contract_id=320227571)
    wire = _normalise_submission_payload(_build_order_from_position(position,
        requested_symbol='QQQ', double_quantity=False, source_tag='close-position'))
    submission = OrderSubmissionPayload.model_validate(wire).to_submission()
    assert submission.reduce_only and submission.position_effect is PositionEffect.CLOSE
    broker = SimpleNamespace(place_stock_order=AsyncMock(return_value='native-ack'))
    service = OrderExecutionService(SimpleNamespace(), OrdersServiceSettings())
    service._ensure_ib_client = AsyncMock(return_value=broker)
    result = asyncio.run(service._submit_to_ib(submission=submission, sec_type='STK',
        exchange='SMART', currency='USD', tif='DAY'))
    assert result == 'native-ack'
    request = broker.place_stock_order.await_args.args[0]
    assert request.position_effect == 'CLOSE'
    assert request.side == 'BUY' and request.quantity == 40


@pytest.mark.asyncio
async def test_stock_early_flags_flow_through_orders_and_guarded_payload() -> None:
    from pydantic import ValidationError
    from ati_shared_sdk.common.options.guarded_dispatch import ExposureSendIntent
    from src.orders.config import OrdersServiceSettings
    from src.orders.routes.orders import OrderSubmissionPayload
    from src.orders.service import OrderExecutionService

    wire = _normalise_submission_payload({
        "symbol": "QQQ", "side": "buy", "quantity": 1, "order_type": "lmt", "limit_price": 100,
        "client_order_id": "early-check", "includeEarly": False, "conditionsIncludeEarly": True,
    })
    submission = OrderSubmissionPayload.model_validate(wire).to_submission()
    service = OrderExecutionService(SimpleNamespace(), OrdersServiceSettings())
    expected = {"includeEarly": False, "conditionsIncludeEarly": True}
    broker = SimpleNamespace(place_stock_order=AsyncMock(), place_guarded_stock_order=AsyncMock())
    service._ensure_ib_client = AsyncMock(return_value=broker)
    await service._submit_to_ib(submission=submission, sec_type="STK", exchange="SMART", currency="USD", tif="DAY")
    assert broker.place_stock_order.await_args.args[0].adapter_parameters == {
        "executionPurpose": "LEDGER_TRADING", **expected,
    }

    repository = SimpleNamespace(bind_native=AsyncMock())
    service._exposure_admission = SimpleNamespace(repository=repository)
    service._guarded_runner_client = broker
    intent = ExposureSendIntent.model_validate({
        "context": {"account_id": "DU123", "broker": "IBKR", "environment": "PAPER",
                    "profile_id": "fixture", "expected_generation": 1},
        "order_id": 1, "command_id": "early-check", "reservation_id": "reservation", "reservation_version": 1,
        "order_payload_hash": "a" * 64, "claim_hash": "b" * 64, "account_checkpoint": "c" * 64,
        "expires_at": "2026-12-07T08:00:00Z",
    })
    await service._submit_to_ib(submission=submission, sec_type="STK", exchange="SMART", currency="USD",
                                tif="DAY", admission_intent=intent)
    command = broker.place_guarded_stock_order.await_args.args[0]
    assert command.stock.to_broker(intent.context).adapter_parameters == expected
    repository.bind_native.assert_awaited_once_with(command)
    with pytest.raises(ValidationError):
        OrderSubmissionPayload.model_validate({**wire, "includeEarly": "false"})


def test_build_close_position_payload_preserves_contract_identity() -> None:
    position = SimpleNamespace(
        symbol="MNQ",
        position=-6.0,
        sec_type="FUT",
        account="DU123",
        currency="USD",
        exchange="CME",
        contract_id=793356225,
        local_symbol="MNQU6",
        trading_class="MNQ",
    )

    payload = _build_order_from_position(
        position,
        requested_symbol="MNQ",
        double_quantity=False,
        source_tag="close-position",
    )

    assert payload["side"] == "BUY"
    assert payload["local_symbol"] == "MNQU6"
    assert payload["trading_class"] == "MNQ"
    assert payload["contract_fingerprint"] == "conid:793356225"
    assert payload["raw_payload"]["contract_id"] == 793356225


@pytest.mark.asyncio
async def test_close_position_routes_same_contract_to_selected_account(monkeypatch) -> None:
    def position(account, quantity):
        return SimpleNamespace(symbol="MNQ", contract_id=42, local_symbol="MNQZ6",
                               account=account, position=quantity, sec_type="FUT",
                               currency="USD", exchange="CME")

    snapshot = SimpleNamespace(positions=[position("OTHER", 4), position("SELECTED", -2)])
    account_client = SimpleNamespace(fetch_positions=AsyncMock(return_value=snapshot))
    order_client = SimpleNamespace(submit_order=AsyncMock(return_value=OrderRecordPayload.model_validate(
        {"id": 42, "adapter_id": "fixture", "symbol": "MNQ", "status": "Submitted"}
    )))
    monkeypatch.setattr(orders, "_get_account_client", AsyncMock(return_value=account_client))
    monkeypatch.setattr(orders, "_get_orders_client", lambda _: order_client)
    request = SimpleNamespace()

    for account_id in (None, "MISSING"):
        with pytest.raises(HTTPException) as error:
            await orders.close_position(request, orders.ClosePositionRequest(
                symbol="MNQ", contract_id=42, local_symbol="MNQZ6", account_id=account_id,
            ))
        assert error.value.status_code == 400
    order_client.submit_order.assert_not_awaited()

    await orders.close_position(request, orders.ClosePositionRequest(
        symbol="MNQ", contract_id=42, local_symbol="MNQZ6", account_id="SELECTED",
    ))
    order_client.submit_order.assert_awaited_once()
    payload = order_client.submit_order.await_args.args[0]
    assert (payload["account"], payload["side"], payload["quantity"]) == ("SELECTED", "BUY", 2)
    assert payload["reduce_only"] is True
