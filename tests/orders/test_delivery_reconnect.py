from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.delivery_close import DeliveryCloseAllocation, DeliveryCloseRequest
from ati_shared_sdk.common.options.delivery_lots import OwnedDeliveryLot
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import Reservation
from ati_shared_sdk.common.options.stock_control import StockControlEvidence
from src.orders import delivery_close, stock_reflection
from src.orders.options_lease_service import RunnerOptionContextGuard
from src.orders.routes.exposure_dispatch import router
from tests.risk_service.test_cash_callback_risk import NOW, TARGET, reflection, service_for


RECONNECTED = TARGET.model_copy(update={"expected_generation": 2})


def reflected_reservation(proof):
    service, _, retained = service_for(proof, status="REFLECTED")
    return Reservation.model_validate(service.wire(retained, TARGET))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "account", "reservation"])
async def test_retained_delivery_settlement_keeps_original_financial_authority(monkeypatch, change):
    proof = reflection(2, "SELL")
    receipt = reflected_reservation(proof)
    lot = OwnedDeliveryLot(lot_id=digest("lot"), delivery_event_id=digest("delivery"),
        event_ref=digest("event"), revision=1, source_option_lot_id="option-lot", basket_id="basket",
        round_id="round", leg_id="leg", contract_id="contract", underlying="SPY", currency="USD",
        source="IB_ACCOUNT", signed_delivered_shares=100, cash_delta="-2000", effective_at=utc_string(NOW),
        effective_date=None, allocated_at=utc_string(NOW), financial_sequence=1)
    request = DeliveryCloseRequest(context=TARGET, command_id="exit-delivery", basket_id=lot.basket_id,
        round_id=lot.round_id, lot_id=lot.lot_id, event_ref=lot.event_ref, quantity=1, limit_price="20")
    allocation = DeliveryCloseAllocation(request=request, lot=lot, order_id=proof.query.order_id,
        order_payload_hash=proof.order_payload_hash, instrument_id="ALPACA:spy", symbol="SPY", owner_id="delivery:round")
    stored = dict(account_key=account_key(TARGET), command_id=request.command_id, request_ref=request.request_ref,
        lot_id=lot.lot_id, request_payload=canonical_bytes(request.model_dump(mode="json")),
        allocation_payload=canonical_bytes(allocation.model_dump(mode="json")), order_id=allocation.order_id,
        reduction_ref=allocation.reduction_ref, consumed_quantity=1, terminal_ref=proof.query.evidence_ref)
    target = RECONNECTED if change != "account" else RECONNECTED.model_copy(update={"account_id": "other"})
    if change == "reservation":
        receipt = receipt.model_copy(update={"execution_target": RECONNECTED})
    wire = receipt.model_dump(mode="json")
    read = AsyncMock(return_value=dict(receipt=canonical_bytes(wire), receipt_hash=digest(wire)))
    monkeypatch.setattr(delivery_close, "row", read)
    monkeypatch.setattr(stock_reflection.CashReflectionRepository, "_proof", AsyncMock(return_value=proof))

    if change is None:
        await delivery_close.verify_delivery_settlement(object(), target, stored)
        assert read.await_args.args[-1] == {"key": account_key(TARGET), "order": allocation.order_id}
    else:
        with pytest.raises(OptionDomainError, match="DELIVERY_CLOSE_INVALID"):
            await delivery_close.verify_delivery_settlement(object(), target, stored)
        if change == "account":
            read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_callback_after_reconnect_can_resume_the_exact_prepared_reflection(monkeypatch, conflict):
    proof = reflection(2, "SELL")
    command = proof.native_evidence.command.model_copy(update={"context": RECONNECTED})
    state = replace(proof.native_evidence.state, query=command.native_query(),
                    broker_order_id="different-order" if conflict else proof.native_evidence.state.broker_order_id)
    native = StockControlEvidence(command=command, native=asdict(state), recorded_at=utc_string(NOW))
    transaction = AsyncMock()
    repository = stock_reflection.CashReflectionRepository(SimpleNamespace(sessions=lambda: transaction))
    monkeypatch.setattr(stock_reflection, "lock_account", AsyncMock())
    monkeypatch.setattr(stock_reflection, "row", AsyncMock(return_value={"evidence": "retained"}))
    monkeypatch.setattr(repository, "_original", AsyncMock())
    monkeypatch.setattr(repository, "_proof", AsyncMock(return_value=proof))

    if conflict:
        with pytest.raises(OptionDomainError, match="EXPOSURE_TERMINAL_INVALID"):
            await repository.prepare_reflection(native)
    else:
        assert await repository.prepare_reflection(native) == proof.query
    transaction.__aenter__.return_value.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("different_account", [False, True])
async def test_reflection_endpoint_guards_active_connection_without_rewriting_proof(monkeypatch, different_account):
    proof = reflection(2, "SELL")
    active = RECONNECTED.model_copy(update={"account_id": "foreign"}) if different_account else RECONNECTED
    runner = SimpleNamespace(current_option_context=AsyncMock(return_value=active), guard_option_context=AsyncMock())
    read = AsyncMock(return_value=proof)
    monkeypatch.setattr(stock_reflection.CashReflectionRepository, "reflection", read)
    app = FastAPI()
    app.include_router(router)
    app.state.options_service_auth = Mock()
    app.state.exposure_dispatch_repository = SimpleNamespace(sessions=None)
    app.state.exposure_dispatch_guard = RunnerOptionContextGuard(runner)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
        path = "/internal/exposure/v1/orders/reflection-evidence"
        body = proof.query.model_dump(mode="json")
        if different_account:
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await client.post(path, json=body)
            read.assert_not_awaited()
        else:
            response = await client.post(path, json=body)
            assert response.status_code == 200
            assert response.json()["query"] == body
            read.assert_awaited_once_with(proof.query)
            assert [call.args[0].expected_generation for call in runner.guard_option_context.await_args_list] == [2, 2]
