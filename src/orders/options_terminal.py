"""Terminal reconciliation using original broker facts and independent Account."""

from contextlib import asynccontextmanager
from copy import copy
from datetime import timezone
from hashlib import sha256
import logging

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.order_events import BROKER_FACT, native_order_reference
from ati_shared_sdk.common.options.protection import (
    ProtectionOrdersEvidence, ProtectionTerminalRequest, ProtectionTerminalReceipt, require_terminal_flat,
    require_terminal_orders, ProtectionReplacementRequest, ProtectionReplacementReceipt, confirmed_orders_round,
)

from .options_leases import OptionWriterLeaseRepository
from .options_allocation_reconciliation import effective_consumption
from .options_ownership import group_event, payload, rows, project_ownership
from .options_store import lock_account, row
from .options_unsent import check_no_native_effect, check_unsent_cancellation

LOGGER = logging.getLogger(__name__)


def require_open_reprice(request, instruction):
    if request.purpose == 'OPEN_REPLACE' and instruction is None:
        raise OptionDomainError('REPLACEMENT_NOT_READY',
            'Opening replacement waits for its retained price instruction.',status=409)


def same_reconciliation_projection(before, after, *, round_only=False):
    """Applied duplicate broker frames may advance raw sequence, not authority.

    Keep every financial, group, allocation and ownership field (including
    versions and source references). Only snapshot clocks and their hashes are
    observational. The caller must separately verify current source completeness
    and independent Account evidence under the account lock.
    """
    if after.raw_sequence < before.raw_sequence:
        return False
    def projection(value):
        wire = value.model_dump(mode='json')
        for key in ('raw_sequence', 'checkpoint'):
            wire.pop(key, None)
        for key in ('as_of', 'checkpoint'):
            wire['ownership'].pop(key, None)
        if round_only:
            wire.pop('ownership')
            wire.pop('financial_sequence')
        return wire
    return projection(before) == projection(after)


def check_replacement_evidence(orders, account, *, now, stage):
    try:
        require_terminal_orders(orders, account, now=now)
    except OptionDomainError as exc:
        if account is None:
            raise
        LOGGER.warning('Option replacement evidence rejected: stage=%s code=%s funds_age_ms=%s ownership_age_ms=%s position_age_ms=%s',
            stage, exc.code, int((now-utc_datetime(account.observation.as_of)).total_seconds()*1000),
            int((now-utc_datetime(account.ownership.as_of)).total_seconds()*1000),
            max((int((now-utc_datetime(item.broker_as_of)).total_seconds()*1000)
                 for item in account.observation.positions), default=0))
        raise


async def terminal_groups(session, orders, account):
    return await native_terminal_groups(session, orders.query.context, [item.order_group for item in orders.groups], account)


async def native_terminal_groups(session, target, groups, account):
    if not groups:
        return []
    identities = [group.order_group_id for group in groups]
    key = account_key(target)
    states = {}
    # A retry may have dozens of proved-unsent predecessors. Recheck their
    # original commands, cancellation proofs and absence of native facts in
    # one round trip per batch, under the existing account lock.
    for start in range(0, len(identities), 200):
        params = {f'id{i}': identity for i, identity in enumerate(identities[start:start + 200])}
        ids = ','.join(f':{name}' for name in params)
        batch = await rows(session, f"""SELECT g.group_id,g.admission_phase,g.status,g.request,g.payload_hash,g.dispatch_receipt,
            c.phase,c.command_payload,c.receipt_payload,c.receipt_hash,c.command_hash,c.command_id,c.request_hash,
            EXISTS(SELECT 1 FROM option_broker_order_link l WHERE l.group_id=g.group_id) AS native_count,
            EXISTS(SELECT 1 FROM option_order_status_fact f WHERE f.group_id=g.group_id) AS status_count,
            EXISTS(SELECT 1 FROM order_fills f JOIN option_order_leg l ON f.order_id=l.order_id
                WHERE l.group_id=g.group_id) AS fill_count
            FROM option_order_group g LEFT JOIN option_cancel_command c ON c.account_key=g.account_key
                AND c.group_id=g.group_id AND g.admission_phase='ABORTED'
            WHERE g.account_key=:key AND g.group_id IN ({ids})""", dict(params, key=key))
        states.update((state['group_id'], state) for state in batch)
    require(len(states) == len(identities), 'TERMINAL_ORDERS_UNRESOLVED', 'The original terminal groups must remain in Orders.')
    result = []
    for identity, state in sorted(states.items()):
        if state["admission_phase"] == "ABORTED":
            check_no_native_effect(state, state)
            proof = check_unsent_cancellation(state, state)
            result.append(dict(group_id=identity, status="CANCELED", effective_at=proof.canceled_at,
                unsent_cancellation=proof.model_dump(mode="json")))
            continue
        fact = await row(session, """SELECT s.*,r.raw_payload,r.raw_hash,r.normalized,r.normalized_hash,r.processing_state
            FROM option_order_status_fact s JOIN option_order_raw_inbox r ON r.receipt_id=s.receipt_id
            WHERE s.group_id=:id AND s.status IN ('FILLED','CANCELED','REJECTED','EXPIRED')
              AND s.effective_at<=COALESCE(:account_as_of,UTC_TIMESTAMP(6))
            ORDER BY s.effective_at DESC,s.receipt_id DESC LIMIT 1""",
            {"id": identity,
             "account_as_of": utc_datetime(account.observation.as_of).replace(tzinfo=None) if account is not None else None})
        # A late fill can make the local quantity projection FILLED while the
        # native parent remains CANCELED. Require actual native terminal proof
        # plus independently absent open orders, not identical display labels.
        require(fact is not None and fact["processing_state"] == "APPLIED", "BROKER_TERMINAL_REQUIRED",
                "Actual fills alone do not prove that the broker order is terminal.")
        wire = payload(fact["normalized"])
        require(sha256(bytes(fact["raw_payload"])).hexdigest() == fact["raw_hash"] and digest(wire) == fact["normalized_hash"],
                "RAW_AUTHORITY_CONFLICT", "Terminal order evidence must retain its original bytes.")
        decoded = BROKER_FACT.validate_python(wire)
        components = decoded.facts if decoded.kind == "BATCH" else [decoded]
        status = next((part for part in components if part.kind == "STATUS" and part.status == fact["status"]
            and utc_datetime(part.effective_at).replace(tzinfo=None) == fact["effective_at"]), None)
        require(status is not None and status.correlation.broker_order_id is not None,
                "BROKER_TERMINAL_REQUIRED", "A terminal parent must have an exact native order identity.")
        link = await row(session, """SELECT group_id FROM option_broker_order_link
            WHERE account_key=:key AND broker_order_session_key=:namespace AND broker_order_id=:native""",
            {"key": key, "namespace": status.correlation.broker_order_session_key,
             "native": status.correlation.broker_order_id})
        reference = native_order_reference(target, status.correlation.broker_order_session_key, status.correlation.broker_order_id)
        require(link is not None and link["group_id"] == identity
                and (account is None or reference not in account.observation.open_order_refs),
                "BROKER_ORDER_STILL_OPEN", "The linked native parent must be terminal.")
        result.append(dict(group_id=identity, status=fact["status"], effective_at=status.effective_at, raw_receipt_id=fact["receipt_id"]))
    return result


async def release_close_allocations(session, allocations):
    changed = False
    for item in allocations:
        if item["released"]:
            require(effective_consumption(item) == item["consumed_contracts"],
                    "EXECUTION_AFTER_ALLOCATION_RELEASE", "Consumed quantity changed after cancellation reconciliation.")
        else:
            await session.execute("""UPDATE option_close_allocation SET released=1,released_consumed_contracts=consumed_contracts
                WHERE group_id=:id AND lot_id=:lot""", {"id": item["group_id"], "lot": item["lot_id"]})
            changed = True
    return changed


def after_terminal_slots_released(orders, versions):
    if not versions:
        return orders
    wire = orders.model_dump(mode='json', exclude={'checkpoint'})
    for item in wire['groups']:
        identity = item['order_group']['order_group_id']
        if identity in versions:
            item.update(active_close=False, resource_version=versions[identity])
    return ProtectionOrdersEvidence.model_validate({**wire, 'checkpoint': digest(wire)})


class OptionTerminalService:
    def __init__(self, ownership, *, account):
        self.ownership, self.account = ownership, account

    async def reconcile_allocations(self, request):
        from .options_allocation_reconciliation import reconcile
        return await reconcile(self, request)

    async def _capture(self, query):
        current = await self.ownership.protection_snapshot(query)
        if confirmed_orders_round(current):
            return current, None
        require(self.account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Reserved rounds need an independent Account client.")
        account = await self.account.snapshot(query.context, refresh=True)
        if query.context.broker == 'IBKR' and 'ORDER_EVENTS_UNRESOLVED' in current.ownership.quality_reasons:
            from .options_external_close import apply_pending_external_closes
            head = await self.ownership._observed_head(query.context, collect=False)
            # Use this exact independent capture while it is fresh, including
            # for a recovered connection. The passive journal worker may be
            # using another generation's cache or finish replay after expiry.
            applied = await apply_pending_external_closes(self.ownership.repository.sessions,
                None, query.context, head, snapshot=account)
            current = await self.ownership.protection_snapshot(query)
            if applied or (current.ownership.complete and not account.complete):
                account = await self.account.snapshot(query.context, refresh=True)
        return current, account

    async def replacement(self, request):
        request = ProtectionReplacementRequest.model_validate(request.model_dump(mode="json"))
        query, ownership = request.query, self.ownership
        # Capture the independent native Account after the baseline Orders
        # read. Account's native download can itself append duplicate broker
        # frames. Compare the complete projection, not raw-frame count alone.
        current, account = await self._capture(query)
        source, key = ownership.repository, account_key(query.context)
        async with source.sessions() as session:
            await lock_account(session, query.context)
            await OptionWriterLeaseRepository(source.sessions).assert_writer(session, query.context, query.protection_session_id,
                request.guardian_epoch, owner=request.guardian_instance_id)
            @asynccontextmanager
            async def bound_session():
                yield session
            repository = copy(source)
            repository.sessions = bound_session
            orders = await repository.snapshot(query.context, observed_runner_head=await repository._cursor(session, key), protection_query=query)
            now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            # The pre-capture baseline only detects intervening financial
            # changes. Admission uses the complete, fresh locked snapshot,
            # not the baseline's necessarily earlier observation clock.
            check_replacement_evidence(orders, account, now=now, stage='locked')
            require(same_reconciliation_projection(current, orders, round_only=account is None),
                    "REPLACEMENT_EVIDENCE_CHANGED", "Orders changed during independent reconciliation.")
            prior = next((item for item in orders.groups if item.order_group.order_group_id == request.order_group_id), None)
            flatten = request.purpose == "FLATTEN"
            partial = request.purpose == 'PARTIAL_CLOSE'
            opening = request.purpose == "OPEN_REPLACE"
            require(prior is not None and (flatten or not opening and prior.order_group.action=="REDUCE_RESIDUAL" or prior.order_group.action == ("OPEN" if opening else "CLOSE"))
                    and (prior.active_close or partial and not any(item.active_close for item in orders.groups)
                        or ((flatten or opening) and prior.order_group.action == "OPEN" and not any(item.active_close for item in orders.groups)))
                    and prior.order_group.status in ({'FILLED'} if partial else {"FILLED", "CANCELED", "REJECTED", "EXPIRED"} if flatten else {"CANCELED", "REJECTED", "EXPIRED"}),
                    "REPLACEMENT_NOT_READY", "The terminal predecessor must retain its original session scope and slot.")
            terminal = await terminal_groups(session, orders, account)
            allocations = await rows(session, "SELECT * FROM option_close_allocation WHERE group_id=:id ORDER BY lot_id", {"id": request.order_group_id})
            retained = [dict(lot_id=item["lot_id"], leg_id=item["leg_id"], contracts=int(item["contracts"]),
                consumed_contracts=int(item["consumed_contracts"])) for item in allocations]
            # Keep the quantity already consumed at release. A later correction
            # is still projected, but cannot silently reuse this replacement proof.
            if await release_close_allocations(session, allocations):
                await project_ownership(session, query.context)
                orders = await repository.snapshot(query.context, observed_runner_head=await repository._cursor(session, key), protection_query=query)
            # A replay with all allocations already released has changed no
            # financial input under this same account lock. Reuse its verified
            # locked snapshot instead of projecting the entire account again.
            now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            # Projection and allocation reconciliation can outlive the account
            # evidence. Fail as a retryable domain error before constructing the
            # receipt, so this transaction rolls back and the worker refreshes
            # the independent observations on its next cycle.
            check_replacement_evidence(orders, account, now=now, stage='released')
            wire = dict(request=request.model_dump(mode="json"), orders=orders.model_dump(mode="json"),
                account=account.model_dump(mode="json") if account is not None else None,
                terminal_groups=terminal, allocations=retained, checked_at=utc_string(now))
            reprice = await row(session, "SELECT request_payload,request_hash,command_id FROM option_reprice_request WHERE account_key=:key AND group_id=:id AND phase='PENDING'",
                {"key": key, "id": request.order_group_id})
            require_open_reprice(request,reprice)
            if reprice is not None and request.purpose in {"REPLACE", "OPEN_REPLACE"}:
                instruction = payload(reprice["request_payload"])
                require(reprice["request_hash"] == digest([request.order_group_id, "options" if opening else "risk", instruction])
                        and instruction["command_id"] == reprice["command_id"],
                        "REPRICE_EVIDENCE_INVALID", "The retained manual price instruction changed.")
                wire["reprice_request"] = instruction
            receipt = ProtectionReplacementReceipt.model_validate({**wire, "receipt_hash": digest(wire)})
            await session.execute("""INSERT INTO option_close_reconciliation (receipt_hash,account_key,group_id,payload,created_at)
                VALUES (:hash,:key,:group,:payload,UTC_TIMESTAMP(6))""", {"hash": receipt.receipt_hash, "key": key,
                 "group": request.order_group_id, "payload": canonical_bytes(receipt.model_dump(mode="json")).decode()})
            state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id", {"id": request.order_group_id})
            state["resource_version"] += 1
            await session.execute("UPDATE option_order_group SET resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id",
                {"id": request.order_group_id, "version": state["resource_version"]})
            if partial:
                # The receipt proves fully consumed close allocations and
                # complete remaining groups against independent Account facts.
                # Only this finished close slot is released; no position,
                # reservation, fill or remaining protection is deleted.
                await session.execute('UPDATE option_order_group SET active_close_key=NULL WHERE group_id=:id',
                    {'id':request.order_group_id})
                state['active_close_key']=None
            await group_event(session, state, "CLOSE_RECONCILED", {"receipt_hash": receipt.receipt_hash})
        await ownership.guard.guard(query.context)
        return receipt

    async def reconcile(self, request):
        request = ProtectionTerminalRequest.model_validate(request.model_dump(mode="json"))
        query, ownership = request.query, self.ownership
        # All remote reads precede the financial lock. The locked snapshot below
        # rechecks the observed Runner head and the complete ownership inventory.
        before, account = await self._capture(query)
        current = await ownership.protection_snapshot(query) if account is not None else before
        require(current.financial_sequence >= before.financial_sequence, "TERMINAL_EVIDENCE_STALE", "Orders evidence moved backwards.")
        source = ownership.repository
        async with source.sessions() as session:
            await lock_account(session, query.context)
            await OptionWriterLeaseRepository(source.sessions).assert_writer(session, query.context, query.protection_session_id,
                request.guardian_epoch, owner=request.guardian_instance_id)
            @asynccontextmanager
            async def bound_session():
                yield session
            repository = copy(source)
            repository.sessions = bound_session
            orders = await repository.snapshot(query.context, observed_runner_head=await repository._cursor(session, account_key(query.context)),
                protection_query=query)
            require(same_reconciliation_projection(current, orders, round_only=account is None),
                    "TERMINAL_EVIDENCE_CHANGED", "Orders changed while independent evidence was collected.")
            now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            unaccepted = request.unaccepted_command is not None
            require_terminal_flat(current, account, now=now, allow_unaccepted=unaccepted)
            require_terminal_flat(orders, account, now=now, allow_unaccepted=unaccepted)
            terminal = await terminal_groups(session, orders, account)
            from .options_recovery import finish
            await finish(session, query.context, query.protection_session_id)
            # Completed allocations remain attached to their real fills. Only
            # the session's active close slot is released; no execution is erased.
            states = await rows(session, "SELECT * FROM option_order_group WHERE account_key=:key AND session_id=:id",
                {"key": account_key(query.context), "id": query.protection_session_id})
            await session.execute("""UPDATE option_reprice_request r JOIN option_order_group g ON g.group_id=r.group_id
                SET r.phase='SUPERSEDED' WHERE g.account_key=:key AND g.session_id=:id AND r.phase='PENDING'""",
                {"key": account_key(query.context), "id": query.protection_session_id})
            released = [state for state in states if state['active_close_key'] is not None]
            for state in released:
                require(state["resource_version"] < 2**53 - 1, "SEQUENCE_EXHAUSTED", "Group version exhausted.")
                state["resource_version"] += 1
                await session.execute("""UPDATE option_order_group SET active_close_key=NULL,resource_version=:version,
                    updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id""", {"id": state["group_id"], "version": state["resource_version"]})
            # None of the slot updates change native or financial facts. Bind
            # the exact post-release slot versions in the already locked proof.
            orders = after_terminal_slots_released(orders, {state['group_id']: state['resource_version'] for state in released})
            now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            require_terminal_flat(orders, account, now=now, allow_unaccepted=unaccepted)
            wire = dict(request=request.model_dump(mode="json"), orders=orders.model_dump(mode="json"),
                account=account.model_dump(mode="json") if account is not None else None,
                terminal_groups=terminal, checked_at=utc_string(now))
            receipt = ProtectionTerminalReceipt.model_validate({**wire, "receipt_hash": digest(wire)})
            for state in released:
                await group_event(session, state, "TERMINAL_RECONCILED", {"receipt_hash": receipt.receipt_hash})
            await session.execute("""INSERT INTO option_terminal_reconciliation (receipt_hash,account_key,session_id,payload,created_at)
                VALUES (:hash,:key,:session,:payload,UTC_TIMESTAMP(6))""",
                {"hash": receipt.receipt_hash, "key": account_key(query.context), "session": query.protection_session_id,
                 "payload": canonical_bytes(receipt.model_dump(mode="json")).decode()})
        await ownership.guard.guard(query.context)
        return receipt
