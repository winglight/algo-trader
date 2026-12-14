"""Cash settlement and release depend only on retained order and execution callbacks."""

import asyncio
from dataclasses import asdict
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk.cash_control import CashOrderState
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.cash_reduction import (
    CashCloseLot, CashCloseSettlement, CashFlatEvidence, CashFlatQuery, CashReductionAllocation,
)
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exposure import AccountExposureClaim, ExposureReflect, ExposureRelease
from ati_shared_sdk.common.options.guarded_dispatch import ExposureSendIntent, StockDispatchCommand, StockDispatchPayload
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.stock_control import (
    StockControlCommand, StockControlEvidence, StockExecutionEvidence,
    StockReflectionEvidence, StockTerminalQuery,
)
from src.risk_service.exposure_service import ExposureService


NOW = utc_datetime("2026-10-26T14:00:00Z")
TARGET = ExecutionTarget(broker="ALPACA", environment="PAPER", account_id="fixture-account",
                         profile_id="fixture-profile", expected_generation=1)


def reflection(order_id, side, observed_target=TARGET):
    original = StockDispatchCommand(intent=ExposureSendIntent(context=TARGET, order_id=order_id,
        command_id=f"send-{order_id}", reservation_id=f"reservation-{order_id}", reservation_version=1,
        order_payload_hash=digest(f"order-{order_id}"), claim_hash=digest(f"claim-{order_id}"),
        account_checkpoint=digest("before"), expires_at=utc_string(NOW + timedelta(seconds=30))),
        stock=StockDispatchPayload(symbol="SPY", side=side, quantity="1", order_type="LMT",
            limit_price="20", client_order_id=f"client-{order_id}",
            position_effect="OPEN" if side == "BUY" else "CLOSE"))
    command = StockControlCommand(context=observed_target, command_id=f"read-{order_id}", original=original,
        instrument_id="ALPACA:spy", broker_order_id=f"native-{order_id}",
        expires_at=utc_string(NOW + timedelta(seconds=30)))
    state = CashOrderState(query=command.native_query(),
        broker_order_id=command.broker_order_id, status="FILLED", filled_quantity="1",
        raw_hash=digest(f"native-{order_id}"), observed_at=utc_string(NOW))
    native = StockControlEvidence(command=command, native=asdict(state), recorded_at=utc_string(NOW))
    fills = [StockExecutionEvidence(fill_id=order_id, broker_execution_id=f"execution-{order_id}",
                                    quantity="1", price="20", currency="USD")]
    return StockReflectionEvidence(query=StockTerminalQuery(context=observed_target, order_id=order_id,
        reservation_id=original.intent.reservation_id,
        evidence_ref=digest(dict(native=native.model_dump(mode="json"),
                                 fills=[item.model_dump(mode="json") for item in fills]))),
        native_evidence=native, order_payload_hash=original.intent.order_payload_hash,
        fills=fills, checked_at=utc_string(NOW))


def service_for(entry, *, status):
    claim = AccountExposureClaim(execution_target=TARGET, owner_domain="LEGACY", owner_id="strategy",
        command_id="reserve-entry", opening_or_reducing="OPENING", required_cash="22",
        required_buying_power="22", incremental_max_loss_cash="22",
        contract_deltas=[dict(instrument_id="ALPACA:spy", asset_class="US_EQUITY", signed_quantity="1")],
        estimation_source="cash-limit-v1", estimation_as_of=utc_string(NOW),
        broker_snapshot_id="before", expires_at=utc_string(NOW + timedelta(seconds=30)))
    row = dict(profile_id=TARGET.profile_id, generation=TARGET.expected_generation,
        reservation_id=entry.query.reservation_id, owner_domain=claim.owner_domain, owner_id=claim.owner_id,
        command_id=claim.command_id, claim_hash=entry.native_evidence.command.original.intent.claim_hash,
        status=status, held_bp_cash="22", held_risk_cash="22",
        remaining_bp_cash="22", bound_order_group_id=None,
        bound_legacy_order_id=str(entry.query.order_id), account_checkpoint=digest("before"),
        created_at=utc_string(NOW), expires_at=None, resource_version=2,
        order_payload_hash=entry.order_payload_hash, source_claim=claim.model_dump(mode="json"))
    async def execute(scope, command_id, operation, body, action):
        return await action(repository)

    repository = SimpleNamespace(clock=lambda: NOW, command_receipt=AsyncMock(return_value=None),
        get=AsyncMock(return_value=row), public_command=AsyncMock(side_effect=execute),
        reflect_cash_from_callbacks=AsyncMock(), release=AsyncMock())
    account = SimpleNamespace(snapshot=AsyncMock(side_effect=AssertionError("Cash settlement queried Account")))
    service = ExposureService(repository, account=account, certified_sources={})
    service.terminal_orders = SimpleNamespace(exposure_reflection=AsyncMock(return_value=entry),
                                              cash_flat=AsyncMock())
    return service, repository, row


def test_cash_callback_settlement_preserves_original_hold_without_account_reads():
    async def scenario():
        entry = reflection(1, "BUY")
        service, repository, row = service_for(entry, status="COMMITTED")
        reflected = {**row, "status": "REFLECTED", "resource_version": 3}
        repository.reflect_cash_from_callbacks.return_value = reflected

        result = await service.reflect(entry.query.reservation_id,
            ExposureReflect(context=TARGET, command_id="reflect", expected_version=2,
                            orders_evidence_ref=entry.query.evidence_ref))

        assert result["status"] == "REFLECTED"
        assert result["remaining_bp_cash"] == result["held_risk_cash"] == "22"
        repository.reflect_cash_from_callbacks.assert_awaited_once_with(
            service.scope(TARGET), entry.query.reservation_id, expected_version=2, proof=entry)
        repository.release.assert_not_awaited()
        service.account.snapshot.assert_not_awaited()
    asyncio.run(scenario())


def test_missing_retained_entry_proof_leaves_reservation_untouched():
    async def scenario():
        entry = reflection(1, "BUY")
        service, repository, _ = service_for(entry, status="COMMITTED")
        service.terminal_orders.exposure_reflection.return_value = reflection(2, "BUY")
        with pytest.raises(OptionDomainError, match="EXPOSURE_TERMINAL_INVALID"):
            await service.reflect(entry.query.reservation_id,
                ExposureReflect(context=TARGET, command_id="reflect", expected_version=2,
                                orders_evidence_ref=entry.query.evidence_ref))
        repository.public_command.assert_not_awaited()
        repository.reflect_cash_from_callbacks.assert_not_awaited()
        repository.release.assert_not_awaited()
        service.account.snapshot.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize("close_status", ["COMMITTED", "REFLECTED"])
@pytest.mark.parametrize("generation", [1, 2])
def test_flat_release_requires_settled_owned_close_without_account_reads(close_status, generation):
    async def scenario():
        current = TARGET.model_copy(update={"expected_generation": generation})
        entry, closing = reflection(1, "BUY"), reflection(2, "SELL", current)
        allocation = CashReductionAllocation(context=TARGET, order_id=closing.query.order_id,
            order_payload_hash=closing.order_payload_hash, instrument_id="ALPACA:spy", symbol="SPY",
            owner_domain="LEGACY", owner_id="strategy", lots=[CashCloseLot(entry_order_id=1,
                fill_id=1, quantity="1", entry_reflection_ref=entry.query.evidence_ref)])
        flat = CashFlatEvidence(query=CashFlatQuery(context=current, entry_order_id=1), entry=entry,
            settlements=[CashCloseSettlement(allocation=allocation, closing=closing)], checked_at=utc_string(NOW))
        service, repository, row = service_for(entry, status="REFLECTED")
        service.terminal_orders.cash_flat.return_value = flat
        close_claim = row["source_claim"] | dict(opening_or_reducing="REDUCING",
            estimation_source="cash-owned-close-v1", incremental_max_loss_cash="0",
            contract_deltas=[dict(instrument_id="ALPACA:spy", asset_class="US_EQUITY", signed_quantity="-1")],
            reduction_ref=allocation.reduction_ref)
        close_row = row | dict(status=close_status, reservation_id=closing.query.reservation_id,
            reflection_evidence_ref=closing.query.evidence_ref, order_payload_hash=allocation.order_payload_hash,
            bound_legacy_order_id=str(closing.query.order_id), source_claim=close_claim)
        repository.get.side_effect = [row, close_row]
        repository.release.side_effect = [
            close_row | dict(status="RELEASED", remaining_bp_cash="0"),
            row | dict(status="RELEASED", remaining_bp_cash="0"),
        ]
        request = ExposureRelease(context=current, command_id="release-flat", expected_version=2,
                                  reason="OWNED_CASH_FLAT", orders_evidence_ref=flat.evidence_ref)
        if close_status == "COMMITTED":
            with pytest.raises(OptionDomainError, match="CASH_OWNERSHIP_INVALID"):
                await service.release(entry.query.reservation_id, request)
            repository.release.assert_not_awaited()
        else:
            result = await service.release(entry.query.reservation_id, request)
            assert result["status"] == "RELEASED" and result["remaining_bp_cash"] == "0"
            assert [call.args[1] for call in repository.release.await_args_list] == [
                closing.query.reservation_id, entry.query.reservation_id,
            ]
        service.account.snapshot.assert_not_awaited()
    asyncio.run(scenario())
