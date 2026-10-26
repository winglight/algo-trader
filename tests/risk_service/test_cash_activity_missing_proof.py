"""Missing auxiliary cash history must never become positive release evidence."""

import asyncio
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk.cash_control import CashOrderState
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import CashExecutionEvidence, reconcile_account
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
from tests.account.test_options_repository_mariadb import copy, evidence


NOW = utc_datetime("2026-10-26T14:00:00Z")
TARGET = ExecutionTarget(broker="ALPACA", environment="PAPER", account_id="fixture-account",
                         profile_id="fixture-profile", expected_generation=1)
MISSING_DETAIL = "CASH_EXECUTION_ORDER_DETAIL_UNAVAILABLE"


def reflection(order_id, side):
    original = StockDispatchCommand(intent=ExposureSendIntent(context=TARGET, order_id=order_id,
        command_id=f"send-{order_id}", reservation_id=f"reservation-{order_id}", reservation_version=1,
        order_payload_hash=digest(f"order-{order_id}"), claim_hash=digest(f"claim-{order_id}"),
        account_checkpoint=digest("before"), expires_at=utc_string(NOW + timedelta(seconds=30))),
        stock=StockDispatchPayload(symbol="SPY", side=side, quantity="1", order_type="LMT",
            limit_price="20", client_order_id=f"client-{order_id}",
            position_effect="OPEN" if side == "BUY" else "CLOSE"))
    command = StockControlCommand(context=TARGET, command_id=f"read-{order_id}", original=original,
        instrument_id="ALPACA:spy", broker_order_id=f"native-{order_id}",
        expires_at=utc_string(NOW + timedelta(seconds=30)))
    state = CashOrderState(query=command.native_query(),
        broker_order_id=command.broker_order_id, status="FILLED", filled_quantity="1",
        raw_hash=digest(f"native-{order_id}"), observed_at=utc_string(NOW))
    native = StockControlEvidence(command=command, native=asdict(state), recorded_at=utc_string(NOW))
    fills = [StockExecutionEvidence(fill_id=order_id, broker_execution_id=f"execution-{order_id}",
                                    quantity="1", price="20", currency="USD")]
    return StockReflectionEvidence(query=StockTerminalQuery(context=TARGET, order_id=order_id,
        reservation_id=original.intent.reservation_id,
        evidence_ref=digest(dict(native=native.model_dump(mode="json"),
                                 fills=[item.model_dump(mode="json") for item in fills]))),
        native_evidence=native, order_payload_hash=original.intent.order_payload_hash,
        fills=fills, checked_at=utc_string(NOW))


def booked(proof):
    state, fill = proof.native_evidence.state, proof.fills[0]
    return CashExecutionEvidence(source="broker-activities", activity_id=f"activity-{fill.fill_id}",
        execution_id=fill.broker_execution_id, broker_order_id=state.broker_order_id,
        instrument_id=state.query.instrument_id, symbol=state.query.symbol, side=state.query.side,
        quantity=fill.quantity, price=fill.price, currency=fill.currency, effective_at=state.observed_at,
        activity_ref=digest(f"activity-{fill.fill_id}"), order_ref=state.raw_hash)


def account_snapshot(executions):
    observation, ownership, capabilities = evidence(TARGET, NOW)
    # This is a complete current account checkpoint with bounded history and an
    # explicit advisory. Neither completeness nor terminal orders prove a fill.
    observation = copy(observation, cash_executions=executions, executions_complete=False,
        quality_reasons=[MISSING_DETAIL], advisory_quality_reasons=[MISSING_DETAIL])
    reconciled = reconcile_account(observation, ownership)
    snapshot = AccountEvidenceSnapshot(**{**reconciled.model_dump(mode="json"),
        "capabilities": capabilities, "account_sequence": 1, "recorded_at": utc_string(NOW),
        "checkpoint": digest(dict(evidence=reconciled.checkpoint,
            capabilities=capabilities.model_dump(mode="json"), account_sequence=1,
            blocking_reasons=reconciled.blocking_reasons))})
    assert snapshot.complete and snapshot.observation.positions
    assert not snapshot.observation.executions_complete
    return snapshot


def service_for(entry, snapshot, *, status):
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
        remaining_bp_cash="22" if status == "COMMITTED" else "0", bound_order_group_id=None,
        bound_legacy_order_id=str(entry.query.order_id), account_checkpoint=digest("before"),
        created_at=utc_string(NOW), expires_at=None, resource_version=2,
        order_payload_hash=entry.order_payload_hash, source_claim=claim.model_dump(mode="json"))
    repository = SimpleNamespace(clock=lambda: NOW, command_receipt=AsyncMock(return_value=None),
        get=AsyncMock(return_value=row), public_command=AsyncMock(), refresh_account=AsyncMock(),
        mark_reflected=AsyncMock(), release=AsyncMock())
    account = SimpleNamespace(snapshot=AsyncMock(return_value=snapshot))
    service = ExposureService(repository, account=account, certified_sources={})
    service.terminal_orders = SimpleNamespace(exposure_reflection=AsyncMock(return_value=entry),
                                              cash_flat=AsyncMock())
    return service, repository, row


def assert_no_mutation(repository, row, original):
    assert row == original
    repository.public_command.assert_not_awaited()
    repository.refresh_account.assert_not_awaited()
    repository.mark_reflected.assert_not_awaited()
    repository.release.assert_not_awaited()


@pytest.mark.parametrize("unrelated_booked", [False, True])
def test_missing_cash_activity_keeps_committed_buying_power_and_risk(unrelated_booked):
    async def scenario():
        entry = reflection(1, "BUY")
        snapshot = account_snapshot([booked(reflection(3, "BUY"))] if unrelated_booked else [])
        service, repository, row = service_for(entry, snapshot, status="COMMITTED")
        original = deepcopy(row)
        request = ExposureReflect(context=TARGET, command_id="reflect", expected_version=2,
                                  orders_evidence_ref=entry.query.evidence_ref)
        with pytest.raises(OptionDomainError, match="ACCOUNT_EXECUTIONS_UNREFLECTED"):
            await service.reflect(entry.query.reservation_id, request)
        service.account.snapshot.assert_awaited_once_with(TARGET, refresh=True)
        assert_no_mutation(repository, row, original)
        assert row["status"] == "COMMITTED" and row["remaining_bp_cash"] == row["held_risk_cash"] == "22"
    asyncio.run(scenario())


def test_unrelated_missing_detail_does_not_block_independently_booked_reflection():
    async def scenario():
        entry = reflection(1, "BUY")
        snapshot = account_snapshot([booked(entry)])
        service, repository, row = service_for(entry, snapshot, status="COMMITTED")
        reflected = {**row, "status": "REFLECTED", "remaining_bp_cash": "0", "resource_version": 3}
        repository.mark_reflected.return_value = reflected
        async def execute(scope, command_id, operation, body, action):
            return await action(repository)
        repository.public_command.side_effect = execute
        result = await service.reflect(entry.query.reservation_id,
            ExposureReflect(context=TARGET, command_id="reflect", expected_version=2,
                            orders_evidence_ref=entry.query.evidence_ref))
        assert result["status"] == "REFLECTED" and result["held_risk_cash"] == "22"
        repository.mark_reflected.assert_awaited_once()
        repository.refresh_account.assert_awaited_once_with(snapshot)
        repository.release.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize("missing_side", ["BUY", "SELL", "BOTH"])
def test_owned_cash_flat_rejects_missing_buy_or_sell_activity(missing_side):
    async def scenario():
        entry, closing = reflection(1, "BUY"), reflection(2, "SELL")
        allocation = CashReductionAllocation(context=TARGET, order_id=closing.query.order_id,
            order_payload_hash=closing.order_payload_hash, instrument_id="ALPACA:spy", symbol="SPY",
            owner_domain="LEGACY", owner_id="strategy", lots=[CashCloseLot(entry_order_id=1,
                fill_id=1, quantity="1", entry_reflection_ref=entry.query.evidence_ref)])
        flat = CashFlatEvidence(query=CashFlatQuery(context=TARGET, entry_order_id=1), entry=entry,
            settlements=[CashCloseSettlement(allocation=allocation, closing=closing)], checked_at=utc_string(NOW))
        # Both terminal execution proofs are valid against the full account
        # history; the only changed evidence below is the missing Account leg.
        complete = account_snapshot([booked(entry), booked(closing)])
        for proof in (entry, closing):
            proof.require_account_executions(complete.observation)
        executions = [booked(proof) for proof in (entry, closing)
                      if missing_side not in {proof.native_evidence.state.query.side, "BOTH"}]
        service, repository, row = service_for(entry, account_snapshot(executions), status="REFLECTED")
        service.terminal_orders.cash_flat.return_value = flat
        original = deepcopy(row)
        request = ExposureRelease(context=TARGET, command_id="release-flat", expected_version=2,
                                  reason="OWNED_CASH_FLAT", orders_evidence_ref=flat.evidence_ref)
        with pytest.raises(OptionDomainError, match="ACCOUNT_EXECUTIONS_UNREFLECTED"):
            await service.release(entry.query.reservation_id, request)
        service.account.snapshot.assert_awaited_once_with(TARGET, refresh=True)
        assert_no_mutation(repository, row, original)
        assert row["status"] == "REFLECTED" and row["held_risk_cash"] == "22"
    asyncio.run(scenario())
