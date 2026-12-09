"""Attribute Account lifecycle evidence to exact Orders lots, without asset trades."""

from datetime import timezone
from decimal import localcontext
import logging

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.lifecycle_allocation import (
    LifecycleAllocationRequest, LifecycleAllocationReceipt, LifecycleLotAttribution,
    LifecycleAllocationQuery, LifecycleAllocationPage, LifecycleLotChoice, LifecycleLotIdentity,
)
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.schedule import ny_date
from ati_shared_sdk.common.change_workers import run_change_worker

from .options_store import lock_account, row

LOG = logging.getLogger(__name__)
RETIREMENTS = {'EXERCISE', 'ASSIGNMENT', 'EXPIRATION'}


def activity_key(event):
    return digest([event.source, event.activity_id])


def retained(state):
    from .options_ownership import payload
    receipt_wire, proof_wire = payload(state["receipt"]), payload(state["account_evidence"])
    require(digest(receipt_wire) == state["receipt_hash"] and digest(proof_wire) == state["evidence_hash"],
            "LIFECYCLE_AUTHORITY_CONFLICT", "Lifecycle ownership requires intact retained evidence.")
    receipt = LifecycleAllocationReceipt.model_validate(receipt_wire)
    proof = AccountEvidenceSnapshot.model_validate(proof_wire)
    require((state["account_key"], state["command_id"], state["request_hash"], state["activity_key"], state["revision"], state["financial_sequence"]) ==
            (account_key(receipt.request.context), receipt.request.command_id, receipt.request_hash,
             activity_key(receipt.event), receipt.event.revision, receipt.financial_sequence)
            and proof.observation.execution_target == receipt.request.context
            and proof.checkpoint == receipt.account_checkpoint
            and any(event == receipt.event for event in proof.observation.lifecycle_events),
            "LIFECYCLE_AUTHORITY_CONFLICT", "Allocation differs from the independent Account observation.")
    return receipt


async def latest(session, target, *, research_round=None):
    from .options_ownership import rows
    scope = {'key': account_key(target)}
    condition = ''
    if research_round is not None:
        scope.update(round=research_round.round_id, basket=research_round.basket_id)
        condition = """ AND EXISTS (SELECT 1 FROM JSON_TABLE(a.receipt,'$.attributions[*]' COLUMNS (
            basket_id VARCHAR(128) PATH '$.basket_id',round_id VARCHAR(128) PATH '$.round_id')) scope
            WHERE BINARY scope.basket_id=:basket AND BINARY scope.round_id=:round)"""
    states = await rows(session, """SELECT a.* FROM option_lifecycle_allocation a
        WHERE a.account_key=:key AND NOT EXISTS (SELECT 1 FROM option_lifecycle_allocation newer
        WHERE newer.account_key=a.account_key AND newer.activity_key=a.activity_key AND newer.revision>a.revision)"""
        + condition + ' ORDER BY a.activity_key LIMIT 10001', scope)
    require(len(states) <= 10000, "OWNERSHIP_EVIDENCE_LIMIT", "Lifecycle ownership snapshot exceeds its bound.")
    return [retained(state) for state in states]


async def apply_lifecycle_projection(session, target, projection, *, exclude_activity=None, research_round=None):
    delivery_review = False
    for receipt in await latest(session, target, research_round=research_round):
        if activity_key(receipt.event) == exclude_activity:
            continue
        for item in receipt.attributions:
            if research_round is not None and (item.basket_id,item.round_id) != (research_round.basket_id,research_round.round_id):
                continue
            lot = projection.lots.get(item.lot_id)
            require(lot is not None and (lot.basket_id, lot.round_id, lot.leg_id, lot.contract_id) ==
                    (item.basket_id, item.round_id, item.leg_id, item.contract_id)
                    and lot.direction * item.signed_option_contracts_delta < 0,
                    "LIFECYCLE_AUTHORITY_CONFLICT", "Lifecycle allocation changed its original owned lot.")
            lot.closed_contracts += abs(item.signed_option_contracts_delta)
            # Retain subsequent fill/bust corrections even if the earlier
            # allocation now exceeds the holding. Never clip or erase them.
            if lot.open_contracts - lot.closed_contracts < lot.reserved_contracts:
                projection.reasons.add("LIFECYCLE_EXPOSURE_REVIEW_REQUIRED")
            if max(lot.closed_contracts, abs(lot.signed_remaining)) > 2**53 - 1:
                projection.reasons.add("OWNERSHIP_QUANTITY_RANGE")
        projection.allocated_lifecycle_refs.add(receipt.event.revision_ref)
        if receipt.review_required:
            delivery_review = True
    if delivery_review:
        from .delivery_close import delivery_balances
        balances = await delivery_balances(session, target, research_round=research_round)
        if any(lot.signed_remaining_shares or lot.reserved_close_shares for lot in balances):
            projection.reasons.add("DELIVERED_ASSET_REVIEW_REQUIRED")


def attribute(event, choice, lot, state):
    from .options_ownership import payload
    spec = OptionExecutionSpec.model_validate(payload(state["frozen_spec"]))
    require(content_hash("OptionExecutionSpec", spec.model_dump(mode="json")) == state["plan_hash"],
            "GROUP_AUTHORITY_CONFLICT", "Lifecycle allocation needs the original frozen economics.")
    leg = next((item for item in spec.legs if item.leg_id == lot.leg_id), None)
    require(leg is not None and leg.contract.contract_id == lot.contract_id == event.contract_id
            and leg.contract.underlying == event.underlying and leg.contract.currency == event.currency,
            "LIFECYCLE_ALLOCATION_INVALID", "The broker event must identify this exact owned contract.")
    contract = leg.contract
    require((contract.multiplier, contract.exercise_style, contract.settlement, contract.deliverable_id) ==
            (100, "AMERICAN", "PHYSICAL", "STANDARD_100_SHARES"),
            "LIFECYCLE_ALLOCATION_UNSUPPORTED", "P0 attribution requires standard physical option economics.")
    require(lot.reserved_contracts == 0 and lot.direction * lot.signed_remaining >= choice.contracts,
            "LIFECYCLE_LOT_UNAVAILABLE", "Allocation requires unreserved remaining contracts in the original direction.")
    require(event.signed_option_contracts_delta * lot.direction < 0
            and (event.kind != "EXERCISE" or lot.direction == 1)
            and (event.kind != "ASSIGNMENT" or lot.direction == -1),
            "LIFECYCLE_ALLOCATION_INVALID", "Exercise/assignment must retire the corresponding long/short lot.")
    delta = -lot.direction * choice.contracts
    shares = 0 if event.kind == "EXPIRATION" else -delta * contract.multiplier * (1 if contract.right == "C" else -1)
    with localcontext() as ctx:
        ctx.prec = 160
        cash = decimal_string(-shares * decimal_value(contract.strike))
    return LifecycleLotAttribution(lot_id=lot.lot_id, basket_id=lot.basket_id, round_id=lot.round_id,
        leg_id=lot.leg_id, contract_id=lot.contract_id, signed_option_contracts_delta=delta,
        delivered_shares=shares, cash_delta=cash)


def automatic_choices(event, previous, projection, fills, observation):
    """Only apply broker activity with a unique, inventory-backed lot allocation."""
    from .options_ownership import payload

    if not observation.positions_complete or observation.unresolved_positions:
        return None
    observed_at = utc_datetime(observation.as_of)
    if event.effective_at and utc_datetime(event.effective_at) > observed_at or (
            event.effective_date and event.effective_date > ny_date(observed_at)):
        return None
    lots = [lot for lot in projection.lots.values() if lot.contract_id == event.contract_id and lot.signed_remaining]
    delta = event.signed_option_contracts_delta
    native = sum(position.signed_contracts for position in observation.positions
                 if position.contract.contract_id == event.contract_id)
    if sum(lot.signed_remaining for lot in lots) + delta != native or any(lot.reserved_contracts for lot in lots):
        return None
    if previous is not None:
        if delta == 0:
            return []
        if delta == previous.event.signed_option_contracts_delta and previous.attributions:
            return [LifecycleLotChoice(lot_id=lot.lot_id, contracts=abs(lot.signed_option_contracts_delta))
                    for lot in previous.attributions]
        return None
    if not delta or not lots or native * delta > 0 or any(lot.signed_remaining * delta >= 0 for lot in lots):
        return None
    for lot in lots:
        opened_at = payload(fills[lot.fill_id]['payload'])['effective_at']
        if (utc_datetime(opened_at) > utc_datetime(event.effective_at) if event.effective_at
                else ny_date(utc_datetime(opened_at)) > event.effective_date):
            return None
    if len(lots) > 1 and sum(abs(lot.signed_remaining) for lot in lots) != abs(delta):
        return None
    return [LifecycleLotChoice(lot_id=lot.lot_id, contracts=min(abs(lot.signed_remaining), abs(delta)))
            for lot in sorted(lots, key=lambda lot: lot.lot_id)]


class OptionLifecycleAllocationService:
    def __init__(self, ownership, account):
        self.ownership, self.account = ownership, account

    async def delivery_lots(self, query):
        from ati_shared_sdk.common.options.delivery_lots import DeliveryLotQuery,DeliveryLotPage
        from .delivery_close import delivery_balances
        query=DeliveryLotQuery.model_validate(query.model_dump(mode='json'))
        require(self.ownership is not None and self.ownership.guard is not None,
            'LIFECYCLE_ALLOCATION_UNAVAILABLE','Delivery queries require scoped Orders ownership.')
        # This view reads retained attribution only. Reconnecting the native
        # adapter must not hide the old account's scoped delivery history.
        # Allocation, stock exits and their independent proofs remain guarded.
        async with self.ownership.repository.sessions() as session:
            await lock_account(session,query.context)
            lots=[item for item in await delivery_balances(session,query.context)
                if (item.basket_id,item.round_id)==(query.basket_id,query.round_id)]
            checkpoint=digest([query.basket_id,query.round_id,[item.model_dump(mode='json') for item in lots]])
            if query.expected_checkpoint is not None and query.expected_checkpoint!=checkpoint:
                raise OptionDomainError('DELIVERY_PAGE_CHANGED','Delivery attribution changed; refresh the first page.',status=409)
            if query.after_lot_id is not None:
                require(any(item.lot_id==query.after_lot_id for item in lots),'QUERY_CURSOR_INVALID','Delivery cursor is outside this round.')
            following=[item for item in lots if query.after_lot_id is None or item.lot_id>query.after_lot_id]
            items=following[:query.limit]
            now=(await row(session,'SELECT UTC_TIMESTAMP(6) AS now',{}))['now'].replace(tzinfo=timezone.utc)
        return DeliveryLotPage(query=query,items=items,checkpoint=checkpoint,
            next_lot_id=items[-1].lot_id if items else query.after_lot_id,has_more=len(following)>query.limit,observed_at=utc_string(now))

    async def query(self, request):
        from .options_ownership import rows
        request = LifecycleAllocationQuery.model_validate(request.model_dump(mode="json"))
        require(self.ownership is not None and self.ownership.guard is not None,
                "LIFECYCLE_ALLOCATION_UNAVAILABLE", "Lifecycle queries require scoped Orders ownership.")
        # Like research_snapshot, this archive never refreshes native evidence
        # or dispatches an order. lock_account and retained() validate identity
        # and original evidence hashes within the requested account scope.
        async with self.ownership.repository.sessions() as session:
            await lock_account(session, request.context)
            states = await rows(session, """SELECT * FROM option_lifecycle_allocation
                WHERE account_key=:key AND financial_sequence>:after
                ORDER BY financial_sequence LIMIT :limit""",
                {"key": account_key(request.context), "after": request.after_sequence, "limit": request.limit + 1})
            receipts = [retained(state) for state in states[:request.limit]]
            reversals=[item for item in receipts if not item.attributions and item.request.previous_event_ref]
            affected={}
            if reversals:
                activities=sorted({activity_key(item.event) for item in reversals})
                parameters={"key":account_key(request.context),**{f"activity_{i}":value for i,value in enumerate(activities)}}
                placeholders=','.join(f":activity_{i}" for i in range(len(activities)))
                history=await rows(session,f"""SELECT * FROM option_lifecycle_allocation
                    WHERE account_key=:key AND activity_key IN ({placeholders})
                    ORDER BY financial_sequence LIMIT 10001""",parameters)
                require(len(history)<=10000,"OWNERSHIP_EVIDENCE_LIMIT","Lifecycle lineage exceeds its bound.")
                previous={}
                for state in history:
                    item=retained(state)
                    require(item.event.revision_ref not in previous,"LIFECYCLE_AUTHORITY_CONFLICT","Lifecycle revision has duplicate authority.")
                    previous[item.event.revision_ref]=item
                for receipt in reversals:
                    ancestor=receipt
                    while not ancestor.attributions and ancestor.request.previous_event_ref:
                        parent=previous.get(ancestor.request.previous_event_ref)
                        require(parent is not None and activity_key(parent.event)==activity_key(receipt.event)
                            and parent.event.revision<ancestor.event.revision,
                            "LIFECYCLE_AUTHORITY_CONFLICT","Lifecycle reversal requires intact earlier attribution.")
                        ancestor=parent
                    affected[receipt.event.revision_ref]=[LifecycleLotIdentity(**{key:getattr(item,key)
                        for key in ('lot_id','basket_id','round_id','leg_id','contract_id')}) for item in ancestor.attributions]
        return LifecycleAllocationPage(query=request, receipts=receipts, has_more=len(states) > request.limit,
            next_sequence=receipts[-1].financial_sequence if receipts else request.after_sequence,affected_lots=affected)

    async def review(self, query):
        from .options_ownership import ownership_projection
        from ati_shared_sdk.common.options.lifecycle_review import LifecycleReviewQuery, LifecycleReviewEvidence, LifecycleReviewLot
        query = LifecycleReviewQuery.model_validate(query.model_dump(mode="json"))
        require(self.ownership is not None and self.ownership.guard is not None and self.account is not None,
            "LIFECYCLE_ALLOCATION_UNAVAILABLE", "Review requires scoped Orders and independent Account evidence.")
        await self.ownership.guard.guard(query.context)
        proof = await self.account.snapshot(query.context, refresh=True)
        proof.require_fresh()
        matches = [event for event in proof.observation.lifecycle_events if event.revision_ref == query.event_ref]
        require(len(matches) == 1, "LIFECYCLE_REVISION_STALE", "Select the current native lifecycle revision.")
        event = matches[0]
        require(event.kind in {"EXERCISE","ASSIGNMENT","EXPIRATION"},
            "LIFECYCLE_ALLOCATION_UNSUPPORTED", "Only explicit option retirement events can be attributed.")
        await self.ownership.guard.guard(query.context)
        async with self.ownership.repository.sessions() as session:
            await lock_account(session, query.context)
            state = await row(session, """SELECT * FROM option_lifecycle_allocation
                WHERE account_key=:key AND activity_key=:activity ORDER BY revision DESC LIMIT 1""",
                dict(key=account_key(query.context),activity=activity_key(event)))
            previous = retained(state) if state else None
            _,_,_,projection,_,_ = await ownership_projection(session,query.context,exclude_lifecycle_activity=activity_key(event))
            candidates=[]
            for lot in projection.lots.values():
                if lot.contract_id != event.contract_id:
                    continue
                available = max(0,lot.direction*lot.signed_remaining) if not lot.reserved_contracts and event.signed_option_contracts_delta*lot.direction<0 else 0
                candidates.append(LifecycleReviewLot(lot_id=lot.lot_id,basket_id=lot.basket_id,round_id=lot.round_id,
                    leg_id=lot.leg_id,contract_id=lot.contract_id,signed_remaining_contracts=lot.signed_remaining,
                    reserved_close_contracts=lot.reserved_contracts,available_contracts=available))
            require(len(candidates)<=1000,"OWNERSHIP_EVIDENCE_LIMIT","Lifecycle review exceeds its lot bound.")
            now=(await row(session,"SELECT UTC_TIMESTAMP(6) AS now",{}))["now"].replace(tzinfo=timezone.utc)
        await self.ownership.guard.guard(query.context)
        return LifecycleReviewEvidence(query=query,event=event,previous=previous,lots=sorted(candidates,key=lambda item:item.lot_id),
            account_checkpoint=proof.checkpoint,account_as_of=proof.observation.as_of,observed_at=utc_string(now))

    async def _command(self, session, request):
        state = await row(session, "SELECT * FROM option_lifecycle_allocation WHERE account_key=:key AND command_id=:id",
            {"key": account_key(request.context), "id": request.command_id})
        if state is None:
            return None
        receipt = retained(state)
        require(receipt.request == request, "IDEMPOTENCY_CONFLICT", "Lifecycle command ID already has another request.")
        return receipt

    async def allocate(self, request):
        request = LifecycleAllocationRequest.model_validate(request.model_dump(mode="json"))
        require(self.ownership is not None and self.ownership.guard is not None and self.account is not None,
                "LIFECYCLE_ALLOCATION_UNAVAILABLE", "Allocation needs independent Account and scoped Orders ownership.")
        target = request.context
        await self.ownership.guard.guard(target)
        sessions = self.ownership.repository.sessions
        async with sessions() as session:
            await lock_account(session, target)
            previous_command = await self._command(session, request)
            if previous_command is not None:
                return previous_command
        # Account reads Orders ownership over HTTP. Never hold an Orders lock
        # while obtaining that independent observation.
        proof = AccountEvidenceSnapshot.model_validate(
            (await self.account.snapshot(target, refresh=True)).model_dump(mode="json"))
        proof.require_fresh()
        require(proof.observation.execution_target == target, "EXECUTION_TARGET_CHANGED", "Account returned another scope.")
        matches = [event for event in proof.observation.lifecycle_events if event.revision_ref == request.event_ref]
        require(len(matches) == 1, "LIFECYCLE_REVISION_STALE", "Select a current broker lifecycle revision.")
        event = matches[0]
        require(event.kind in RETIREMENTS,
                "LIFECYCLE_ALLOCATION_UNSUPPORTED", "Only option retirement events are supported in P0.")
        return await self._apply(target, proof, event, request=request)

    async def run(self, signals):
        await run_change_worker(signals, self.apply_source, topics={'options.account', 'orders.options.facts'},
                                registry_services={'account', 'broker-runner'}, logger=LOG)

    async def apply_source(self, keys):
        target = await self.ownership.runner.current_option_context()
        if keys is not None and account_key(target) not in keys:
            return
        try:
            proof = await self.account.snapshot(target)
            proof.require_fresh()
        except OptionDomainError as error:
            if error.code in {'ACCOUNT_SNAPSHOT_STALE', 'ACCOUNT_SNAPSHOT_NOT_OBSERVED', 'ACCOUNT_CAPABILITIES_EXPIRED'}:
                return
            raise
        owned = {lot.contract_id for lot in proof.ownership.lots if lot.signed_remaining_contracts}
        events = sorted(proof.observation.lifecycle_events, key=lambda e: (e.effective_date or ny_date(utc_datetime(e.effective_at)), e.activity_id))
        for event in events:
            if (event.kind in RETIREMENTS and event.revision_ref in proof.unallocated_lifecycle
                    and (event.contract_id in owned or event.correction_of_revision is not None)):
                try:
                    await self._apply(target, proof, event)
                except OptionDomainError as error:
                    LOG.info('Broker option retirement not projected: %s', error.code)

    async def _apply(self, target, proof, event, *, request=None):
        from .options_ownership import group_event, ownership_projection, project_ownership
        require(proof.observation.execution_target == target, 'EXECUTION_TARGET_CHANGED', 'Account returned another scope.')
        await self.ownership.guard.guard(target)
        automatic = request is None
        async with self.ownership.repository.sessions() as session:
            account = await lock_account(session, target)
            if request is not None:
                previous_command = await self._command(session, request)
                if previous_command is not None:
                    return previous_command
            state = await row(session, """SELECT * FROM option_lifecycle_allocation
                WHERE account_key=:key AND activity_key=:activity ORDER BY revision DESC LIMIT 1""",
                dict(key=account_key(target), activity=activity_key(event)))
            previous = retained(state) if state else None
            if automatic and previous is not None and event.revision <= previous.event.revision:
                return None
            if not automatic:
                require(request.previous_event_ref == (previous.event.revision_ref if previous else None),
                        "LIFECYCLE_REVISION_CONFLICT", "The previously allocated revision changed.")
            # The current Account revision replaces the last actually allocated
            # projection. Intermediate, unallocated reports have no lot effect.
            require(previous is None or
                    (previous is not None and event.revision > previous.event.revision
                     and event.correction_of_revision is not None
                     and event.correction_of_revision >= previous.event.revision
                     and (event.contract_id, event.kind, event.underlying, event.currency) ==
                         (previous.event.contract_id, previous.event.kind, previous.event.underlying, previous.event.currency)),
                    "LIFECYCLE_REVISION_CONFLICT", "Allocation needs the explicit current correction lineage.")
            _, states, _, projection, fills, _ = await ownership_projection(session, target,
                exclude_lifecycle_activity=activity_key(event))
            if automatic:
                choices = automatic_choices(event, previous, projection, fills, proof.observation)
                if choices is None:
                    return None
                request = LifecycleAllocationRequest(context=target, command_id='broker_retirement_'+event.revision_ref,
                    event_ref=event.revision_ref, previous_event_ref=previous.event.revision_ref if previous else None,
                    allocations=choices)
            if event.signed_option_contracts_delta == 0:
                require(previous is not None and not request.allocations and event.delivered_shares == 0
                        and decimal_value(event.cash_delta) == 0,
                        "LIFECYCLE_ALLOCATION_INVALID", "A zero revision must explicitly cancel an existing allocated economic event.")
            else:
                require(bool(request.allocations), "LIFECYCLE_ALLOCATION_INVALID", "Nonzero lifecycle allocation requires owned lots.")
            state_by_id = {state["group_id"]: state for state in states}
            attributions = []
            for choice in request.allocations:
                lot = projection.lots.get(choice.lot_id)
                require(lot is not None, "LIFECYCLE_LOT_UNAVAILABLE", "Select an existing owned lot in this account.")
                attributions.append(attribute(event, choice, lot, state_by_id[lot.order_group_id]))
            now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            proof.require_fresh(now)
            receipt = LifecycleAllocationReceipt(request=request, request_hash=digest(request.model_dump(mode="json")),
                event=event, account_checkpoint=proof.checkpoint, attributions=attributions,
                financial_sequence=account["account_sequence"] + 1, disposition="REVIEW_ONLY",
                review_required=event.delivered_shares != 0 or decimal_value(event.cash_delta) != 0, allocated_at=utc_string(now))
            wire, evidence = receipt.model_dump(mode="json"), proof.model_dump(mode="json")
            await session.execute("""INSERT INTO option_lifecycle_allocation
                (account_key,command_id,request_hash,activity_key,revision,financial_sequence,receipt,receipt_hash,account_evidence,evidence_hash,created_at)
                VALUES (:key,:id,:request_hash,:activity,:revision,:sequence,:receipt,:hash,:evidence,:evidence_hash,UTC_TIMESTAMP(6))""",
                {"key": account_key(target), "id": request.command_id, "request_hash": receipt.request_hash,
                 "activity": activity_key(event), "revision": event.revision,
                 "sequence": receipt.financial_sequence,
                 "receipt": canonical_bytes(wire).decode(), "hash": digest(wire),
                 "evidence": canonical_bytes(evidence).decode(), "evidence_hash": digest(evidence)})
            await session.execute("UPDATE option_order_account SET account_sequence=:sequence,updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key",
                {"key": account_key(target), "sequence": receipt.financial_sequence})
            await project_ownership(session, target)
            groups = {projection.lots[item.lot_id].order_group_id for item in attributions}
            if previous:
                groups.update(projection.lots[item.lot_id].order_group_id for item in previous.attributions)
            for identity in sorted(groups):
                state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id", {"id": identity})
                # Even a corrected event with unchanged option quantity has
                # new delivery/cash evidence and needs its own group version.
                state["resource_version"] += 1
                require(state["resource_version"] <= 2**53 - 1, "SEQUENCE_EXHAUSTED", "Group event version exhausted.")
                await session.execute("UPDATE option_order_group SET resource_version=:version WHERE group_id=:id",
                    {"id": identity, "version": state["resource_version"]})
                await group_event(session, state, "LIFECYCLE_ALLOCATED", wire)
            return receipt
