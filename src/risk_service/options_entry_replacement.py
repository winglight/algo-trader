"""Reassess a terminal opening and atomically revise its protected reservation."""

from contextlib import asynccontextmanager
from copy import copy

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, decimal_string, decimal_value, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_authorization import ProtectionEntryAuthorization
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.exposure import AccountExposureClaim
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery, ProtectionReplacementRequest
from ati_shared_sdk.common.options.reprice import OptionEntryReplacementRequest, opening_terms

from .exposure_repository import AccountScope
from .exposure_service import ExposureService


async def previous_result(repository, session, request):
    stored = await repository.exposure._row(session, """SELECT * FROM option_entry_replacement
        WHERE account_key=:key AND command_id=:id""", {"key": account_key(request.context), "id": request.command_id})
    if stored is None:
        return None
    result = strict_json_loads(stored["receipt"])
    require(stored["request_hash"] == digest(request.model_dump(mode="json")),
            "IDEMPOTENCY_CONFLICT", "This command already prepared another opening replacement.")
    require(stored["receipt_hash"] == digest(result), "ENTRY_REPLACEMENT_INVALID", "The retained replacement receipt changed.")
    return result


async def replace_entry(service, request):
    request = OptionEntryReplacementRequest.model_validate(request.model_dump(mode="json"))
    guardian, repository, target = service.guardian, service.repository, request.context
    async with repository.sessions() as session:
        prior_result = await previous_result(repository, session, request)
    if prior_result is not None:
        return prior_result
    guardian.require_new_entry()
    details = await repository.get(request.protection_session_id, target)
    prior_authority = details.entry_authorization
    require(prior_authority is not None and prior_authority.risk_evidence is not None
            and prior_authority.command.order_group.order_group_id == request.previous_group_id,
            "ENTRY_REPLACEMENT_INVALID", "Only the current retained opening can be replaced.")
    details = await guardian.heartbeat(details)
    state = details.session
    query = ProtectionOrdersQuery(context=target, protection_session_id=state.protection_session_id,
        basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
    proof = await guardian._orders().reconcile_replacement(ProtectionReplacementRequest(query=query,
        guardian_instance_id=guardian.instance_id, guardian_epoch=state.guardian_epoch,
        order_group_id=request.previous_group_id, purpose="OPEN_REPLACE"))
    details = await guardian.observe(details)
    details = await guardian.evaluate(details)
    require(details.active_close_intent_id is None and not details.residual_exit
            and details.session.status in {"PREPARED", "ARMED"},
            "ENTRY_REPLACEMENT_BLOCKED", "Current protection or an exit trigger prevents further opening.")
    terms = opening_terms(details.spec, proof,
        prior_fee_bound_cash=prior_authority.risk_evidence.metrics.total_fee_bound_cash)
    internal = OptionEntryRequest(context=target, command_id=request.command_id, round_id=state.round_id,
        order_group_id="open-" + digest([account_key(target), request.command_id]),
        intent_id=proof.previous_group.intent_id, spec=details.spec, replacement=terms,
        model_policy=prior_authority.risk_evidence.request.model_policy)
    evidence = await service.evidence(internal)
    expires = utc_string(min(utc_datetime(evidence.expires_at), utc_datetime(details.session.lease_expires_at)))
    wire = prior_authority.command.model_dump(mode="json")
    wire["order_group"].update(order_group_id=internal.order_group_id, command_id=request.command_id,
        groups=terms.remaining_groups, signed_limit=terms.signed_limit, guardian_epoch=state.guardian_epoch, status="PENDING")
    wire.update(quote_snapshot_hash=evidence.market.snapshot_hash, expires_at=expires)
    wire["payload_hash"] = content_hash("OptionOrderGroupCommand", wire)
    command = OptionOrderGroupCommand.model_validate(wire)
    metrics = evidence.metrics
    from ati_shared_sdk.common.options.premium_income import cash_secured_put_collateral
    collateral = cash_secured_put_collateral(details.spec.legs, details.spec.groups)
    claim = AccountExposureClaim(execution_target=target, owner_domain="OPTIONS", owner_id=state.round_id,
        command_id=request.command_id, opening_or_reducing="OPENING", required_cash=metrics.required_cash,
        required_buying_power=metrics.required_buying_power, incremental_max_loss_cash=metrics.incremental_max_loss_cash,
        contract_deltas=[dict(instrument_id=leg.contract.contract_id, asset_class="US_OPTION",
            signed_quantity=str(terms.remaining_groups * leg.ratio)) for leg in details.spec.legs],
        estimation_source="option-entry-bounds-v1", estimation_as_of=evidence.evaluated_at,
        broker_snapshot_id=evidence.account.observation.snapshot_id, expires_at=expires,
        cash_collateral=decimal_string(collateral) if collateral else None)
    authority = ProtectionEntryAuthorization(command=command, claim_hash=digest(claim.model_dump(mode="json")),
        market=evidence.market, risk_evidence=evidence)
    scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
    key = account_key(target)
    async with repository.sessions() as session:
        budget = await repository.exposure._lock(session, key)
        prior_result = await previous_result(repository, session, request)
        if prior_result is not None:
            return prior_result
        original_command = await repository.exposure._row(session,
            "SELECT command_id FROM option_protection_command WHERE account_key=:key AND command_id=:id",
            {"key": key, "id": request.command_id})
        require(original_command is None, "IDEMPOTENCY_CONFLICT", "The replacement command ID belongs to an earlier protection operation.")
        current = await repository._read(session, state.protection_session_id, target)
        await repository._writer(session, current, guardian.instance_id, state.guardian_epoch)
        now = await repository._now(session)
        require(current.entry_authorization == prior_authority and current.active_close_intent_id is None
                and not current.residual_exit and current.session.status in {"PREPARED", "ARMED"}
                and current.orders_evidence is not None
                and current.orders_evidence.financial_sequence == proof.orders.financial_sequence
                and current.orders_evidence.raw_sequence == proof.orders.raw_sequence
                and 0 <= (now - utc_datetime(proof.checked_at)).total_seconds() <= 5,
                "ENTRY_REPLACEMENT_CHANGED", "Opening authority, protection or reconciliation changed during reassessment.")
        authority.check(current.spec, now)
        @asynccontextmanager
        async def bound_session():
            yield session
        exposure = copy(repository.exposure)
        exposure.sessions = bound_session
        # Reassessment collects a new independent Account checkpoint. Install
        # that exact proof under the same lock before checking replacement
        # capacity; the older periodic collector checkpoint cannot match it.
        await exposure.refresh_account(evidence.account)
        budget = await exposure._lock(session, key)
        await exposure.verify_account_evidence(evidence.account)
        old = await exposure.get(scope, current.reservation_id)
        require(old is not None and old["owner_domain"] == "OPTIONS" and old["owner_id"] == state.round_id
                and old["claim_hash"] == prior_authority.claim_hash and old["order_payload_hash"] == prior_authority.command.payload_hash
                and old["status"] in {"HELD", "COMMITTED", "REFLECTED"}
                and old["bound_order_group_id"] in {None, request.previous_group_id},
                "ENTRY_CLAIM_INVALID", "The original reservation is no longer available for this successor.")
        totals = await exposure._row(session, """SELECT COALESCE(SUM(remaining_bp_cash),0) AS bp,
            COALESCE(SUM(remaining_cash),0) AS cash, COALESCE(SUM(held_risk_cash),0) AS risk
            FROM account_exposure_claims WHERE account_key=:key AND reservation_id<>:id AND owner_domain='OPTIONS'
            AND status IN ('HELD','COMMITTED','REFLECTED')""", {"key": key, "id": current.reservation_id})
        exposure._capacity(budget, totals, *(decimal_value(value) for value in
            (metrics.required_buying_power, metrics.required_cash, metrics.incremental_max_loss_cash)), options_only=True)
        # Preserve the entire old claim/binding in the immutable receipt journal.
        # The new COMMITTED claim covers the whole possible round, including
        # existing fills, while its contract delta contains only the remainder.
        await session.execute("""UPDATE account_exposure_claims SET command_id=:command,request_hash=:request_hash,
            order_payload_hash=:payload_hash,source_claim=:claim,claim_hash=:claim_hash,
            status='COMMITTED',held_bp_cash=:bp,held_cash=:cash,held_risk_cash=:risk,
            remaining_bp_cash=:bp,remaining_cash=:cash,bound_order_group_id=:group_id,
            account_checkpoint=:checkpoint,expires_at=NULL,resource_version=resource_version+1
            WHERE account_key=:key AND reservation_id=:id""", dict(key=key, id=current.reservation_id,
                command=request.command_id, request_hash=digest(request.model_dump(mode="json")),
                payload_hash=command.payload_hash, claim=canonical_bytes(claim.model_dump(mode="json")).decode(),
                claim_hash=authority.claim_hash, bp=metrics.required_buying_power, cash=metrics.required_cash,
                risk=metrics.incremental_max_loss_cash, group_id=command.order_group.order_group_id,
                checkpoint=evidence.account.checkpoint))
        updated = await repository._save(session, repository._change(current,
            entry_authorization=authority.model_dump(mode="json"), replacement_receipt=proof.model_dump(mode="json"),
            account_evidence=evidence.account.model_dump(mode="json"),
            session={"account_checkpoint": evidence.account.checkpoint}), "ENTRY_REPLACEMENT_PREPARED")
        reservation = await exposure.get(scope, current.reservation_id)
        result = dict(request_hash=digest(request.model_dump(mode="json")),
            reservation=ExposureService.wire(reservation, target), protection=updated.model_dump(mode="json"))
        await session.execute("""INSERT INTO option_entry_replacement
            (account_key,command_id,previous_group_id,request_hash,previous_reservation,receipt,receipt_hash,created_at)
            VALUES (:key,:id,:previous,:hash,:old,:receipt,:receipt_hash,UTC_TIMESTAMP(6))""",
            dict(key=key, id=request.command_id, previous=request.previous_group_id,
                hash=result["request_hash"], old=canonical_bytes(old).decode(), receipt=canonical_bytes(result).decode(),
                receipt_hash=digest(result)))
        await exposure._event(session, key, current.reservation_id, "RESERVATION_REPRICED",
            {"previous": old, "current": reservation, "reconciliation_hash": proof.receipt_hash})
        return result
