"""Risk entry claim and live dispatch checks over the shared budget ledger."""

from contextlib import asynccontextmanager
from copy import copy
from datetime import timedelta

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.entry_authorization import option_reservation_id
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchApproval

from .exposure_repository import AccountScope
from .exposure_service import ExposureService


def original_opening_ready(details, command):
    state = details.session
    if state.status == 'PREPARED':
        return True
    # Orders marks this exact attempt SENDING before Runner requests its
    # final authority. Guardian may observe that transition first. Only that
    # attempt's own temporary unresolved marker is allowed here; the fresh
    # independent account, quote, claim and native send CAS still apply below.
    orders = details.orders_evidence
    own = command.order_group.order_group_id
    return (state.status == 'RECOVERING' and orders is not None
        and set(details.health_reasons) <= {'ORDER_STATE_UNRESOLVED', 'MARKET_EVALUATION_REQUIRED', 'EXIT_EXECUTION_REQUIRED'}
        and orders.ownership.unresolved_order_refs == [own]
        and orders.ownership.quality_reasons == ['ORDER_STATE_UNRESOLVED']
        and not orders.opening_fills and not orders.lots
        and len(orders.groups) == 1 and orders.groups[0].order_group.order_group_id == own
        and orders.groups[0].order_group.status == 'SENDING')


def check_account_scope(spec, account):
    # Preserve account scope integrity without predicting broker acceptance.
    require(account is not None and account.capabilities.execution_target == spec.execution_target,
            "EXECUTION_TARGET_CHANGED", "Account evidence belongs to another execution target.")


def validate_preparation(estimate, spec, lease, authority, account, now):
    authority.check(spec, now)
    group, claim = authority.command.order_group, estimate.source_claim
    lease_limit = utc_datetime(lease.expires_at)
    if authority.risk_evidence is not None:
        from .options_entry_service import fixed_quote_entry, opening_command_expiry
        evidence = authority.risk_evidence
        if fixed_quote_entry(evidence.request):
            # The writer is renewable and checked independently at claim/send.
            # Keep a new fixed-LMT command within its original native policy,
            # calendar and 30-second handoff, rather than its first heartbeat.
            lease_limit = opening_command_expiry(evidence.request, evidence, lease)
    require(claim is not None and authority.claim_hash == digest(claim.model_dump(mode="json"))
            and claim.owner_domain == "OPTIONS" and claim.owner_id == group.round_id
            and estimate.order_payload_hash == authority.command.payload_hash
            and group.reservation_id == option_reservation_id(spec.execution_target, estimate.command_id)
            and group.protection_session_id == lease.protection_session_id and group.guardian_epoch == lease.guardian_epoch
            and utc_datetime(lease.expires_at) > now
            and utc_datetime(authority.command.expires_at) <= min(utc_datetime(claim.expires_at), lease_limit),
            "ENTRY_COMMAND_MISMATCH", "Verified estimate, reservation, writer and opening command must agree.")
    expected = {leg.contract_id: group.groups * leg.ratio_qty * (1 if leg.side == "BUY" else -1) for leg in group.legs}
    require(len(claim.contract_deltas) == len(expected) and all(delta.asset_class == "US_OPTION"
            and decimal_value(delta.signed_quantity) == expected.get(delta.instrument_id) for delta in claim.contract_deltas),
            "EXPOSURE_ESTIMATE_INVALID", "Verified option exposure differs from the exact opening quantities.")
    require(account is not None and account.complete and account.observation.execution_target == spec.execution_target
            and account.checkpoint == estimate.account_checkpoint and account.observation.snapshot_id == estimate.snapshot_id,
            "ACCOUNT_CHECKPOINT_CHANGED", "Preparation needs the independently collected account checkpoint.")
    account.require_fresh(now)
    check_account_scope(spec, account)
    from ati_shared_sdk.common.options.premium_income import cash_secured_put_collateral
    collateral = cash_secured_put_collateral(spec.legs, spec.groups)
    require(claim.cash_collateral == (decimal_string(collateral) if collateral else None)
            and (not collateral or authority.risk_evidence is not None),
            'CASH_COLLATERAL_REQUIRED', 'Preparation must retain the independently checked full-cash collateral.')
    if authority.risk_evidence is not None:
        evidence, metrics = authority.risk_evidence, authority.risk_evidence.metrics
        require(evidence.account == account and claim.estimation_source == "option-entry-bounds-v1"
                and (claim.required_cash, claim.required_buying_power, claim.incremental_max_loss_cash) ==
                (metrics.required_cash, metrics.required_buying_power, metrics.incremental_max_loss_cash),
                "EXPOSURE_ESTIMATE_INVALID", "Exposure claim differs from the independently calculated entry assessment.")


async def entry_authority(repository, command, account, *, expected_version=None, orders=None):
    group, target = command.order_group, command.order_group.execution_target
    require(group.action == "OPEN", "ENTRY_COMMAND_MISMATCH", "Entry authority accepts only openings.")
    scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
    async with repository.sessions() as session:
        budget = await repository.exposure._lock(session, account_key(target))
        details = await repository._read(session, group.protection_session_id, target)
        from .paper_option_phase import require_entry_phase
        require_entry_phase(budget,details.spec)
        state, authority = details.session, details.entry_authorization
        terms = authority.risk_evidence.request.replacement if authority and authority.risk_evidence else None
        if terms is not None:
            from ati_shared_sdk.common.options.reprice import opening_remaining
            proof = details.replacement_receipt
            own_send = orders is not None and any(item.order_group.order_group_id == group.order_group_id
                and item.order_group.status == "SENDING" and not item.progress_reasons for item in orders.groups)
            ready = orders is not None and (orders.ownership.complete or (own_send
                and orders.ownership.unresolved_order_refs == [group.order_group_id]
                and orders.ownership.quality_reasons == ["ORDER_STATE_UNRESOLVED"]))
            require(proof is not None and proof.receipt_hash == terms.reconciliation_hash and orders is not None
                    and orders.financial_sequence == proof.orders.financial_sequence and ready
                    and opening_remaining(details.spec, orders) == group.groups,
                    "REPLACEMENT_EVIDENCE_CHANGED", "Opening quantities changed after replacement assessment.")
        try:
            require(authority is not None and authority.command == command and details.reservation_id == group.reservation_id
                    and ((terms is None and original_opening_ready(details, command) and not any(leg.signed_contracts for leg in state.actual_legs))
                         or (terms is not None and state.status in {"PREPARED", "ARMED"} and not details.residual_exit))
                    and details.active_close_intent_id is None and state.active_close_group_id is None,
                    "PROTECTION_NOT_READY", "Opening requires its prepared, unchanged and flat Guardian session.")
        except OptionDomainError as exc:
            from .options_entry_diagnostics import log_source_timing
            log_source_timing(account, details, command, phase='CLAIM' if expected_version is not None else 'SEND',
                stage='CURRENT_PROTECTION_REFUSED', code=exc.code)
            raise
        await repository._writer(session, details, state.guardian_owner, group.guardian_epoch)
        now = await repository._now(session)
        authority.check(details.spec, now)
        check_account_scope(details.spec, account)
        @asynccontextmanager
        async def bound_session():
            yield session
        exposure = copy(repository.exposure)
        exposure.sessions = bound_session
        await exposure.refresh_account(account)
        budget = await exposure._lock(session, account_key(target))
        await exposure.verify_account_evidence(account)
        await exposure._check_pending_limits(session, budget, options_only=True)
        stored = await exposure.get(scope, group.reservation_id)
        require(stored is not None and stored["owner_domain"] == "OPTIONS" and stored["owner_id"] == group.round_id
                and stored["claim_hash"] == authority.claim_hash and stored["order_payload_hash"] == command.payload_hash,
                "ENTRY_CLAIM_INVALID", "Reservation no longer matches the prepared command and account.")
        if expected_version is not None:
            stored = await exposure.claim(scope, group.reservation_id, expected_version=expected_version,
                order_id=group.order_group_id, order_payload_hash=command.payload_hash,
                profile_id=target.profile_id, generation=target.expected_generation, protection_ready=True)
            return ExposureService.wire(stored, target)
        require(stored["status"] == "COMMITTED" and stored["bound_order_group_id"] == group.order_group_id,
                "ENTRY_CLAIM_REQUIRED", "Orders must commit the exact reservation before dispatch.")
        expiry = min(utc_datetime(command.expires_at), utc_datetime(state.lease_expires_at),
            utc_datetime(account.observation.as_of) + timedelta(seconds=5), utc_datetime(account.ownership.as_of) + timedelta(seconds=5),
            utc_datetime(account.capabilities.valid_until))
        approval = OptionDispatchApproval(command_hash=command.payload_hash, guardian_instance_id=state.guardian_owner,
            spec=details.spec, market=authority.market, checked_at=utc_string(now), valid_until=utc_string(expiry))
        approval.check(command, now)
        return approval
