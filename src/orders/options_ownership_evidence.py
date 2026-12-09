"""Consistent, bounded Orders evidence for Account; never repair data on reads."""

from asyncio import create_task, gather, timeout, to_thread
from datetime import timezone
from hashlib import sha256
import logging
from time import perf_counter
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence, OwnedLotEvidence, account_key
from ati_shared_sdk.common.options.allocation_reconciliation import ALLOCATION_CHANGED
from ati_shared_sdk.common.options.broker_journal import JournalPage, JournalQuery
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionExecutionSpec, OrderGroup
from ati_shared_sdk.common.options.order_events import client_order_reference, native_order_reference
from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence, ProtectionOrdersQuery

from .options_ownership import check_lot_identity, lot_values, ownership_projection, payload, rows
from .options_store import lock_account, row
from .options_account_fees import allocated_fee_refs
from .options_allocation_reconciliation import effective_consumption
from .options_retained_authority import retained_batches, retained_command_hash, retained_link_facts, retained_spec_hash


MAX_EVIDENCE_ROWS = 10000
RESEARCH_SOURCE_WAIT_SECONDS = .25
ACCOUNT_SOURCE_WAIT_SECONDS = .45
LOGGER = logging.getLogger(__name__)


async def _research_read_view(session, target):
    # Set only this transaction's isolation. A pooled connection may have a
    # different default. The first non-locking InnoDB read establishes its
    # repeatable read view and records the originating database statement time.
    await session.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    await session.execute("START TRANSACTION READ ONLY")
    account = await row(session, """SELECT UTC_TIMESTAMP(6) AS now, a.broker, a.environment, a.account_id
        FROM (SELECT 1) anchor LEFT JOIN option_order_account a ON a.account_key=:key""",
        {"key": account_key(target)})
    if account["broker"] is not None:
        require((account["broker"], account["environment"], account["account_id"]) ==
                (target.broker, target.environment, target.account_id),
                "EXECUTION_TARGET_CHANGED", "Stored financial account identity differs.")
    return account["now"].replace(tzinfo=timezone.utc)


async def pending_option_groups(session, target, groups, pending):
    pending_facts = [payload(item['normalized']) for item in pending if item['normalized'] is not None]
    if not pending_facts:
        return set()
    clients = {client_order_reference(group.execution_target, group.order_group_id): group.order_group_id
        for group in groups.values()}
    links = await rows(session, """SELECT broker_order_id,broker_order_session_key,group_id
        FROM option_broker_order_link WHERE account_key=:key""", {"key": account_key(target)})
    native = {(item['broker_order_session_key'], item['broker_order_id']): item['group_id'] for item in links}
    unresolved = set()
    for value in pending_facts:
        for part in value['facts'] if value['kind'] == 'BATCH' else [value]:
            identity = part.get('correlation')
            if identity is not None:
                unresolved.add(clients.get(identity['client_order_ref']))
                unresolved.add(native.get((identity['broker_order_session_key'], identity['broker_order_id'])))
    unresolved.discard(None)
    return unresolved


async def round_pending_events(session, key, round_id):
    return await rows(session, """SELECT DISTINCT r.receipt_id,g.group_id
        FROM option_order_raw_inbox r
        JOIN JSON_TABLE(r.normalized,'$' COLUMNS (
            client_ref VARCHAR(48) PATH '$.correlation.client_order_ref',
            native_id VARCHAR(128) PATH '$.correlation.broker_order_id',
            native_session VARCHAR(128) PATH '$.correlation.broker_order_session_key',
            NESTED PATH '$.facts[*]' COLUMNS (
                batch_client_ref VARCHAR(48) PATH '$.correlation.client_order_ref',
                batch_native_id VARCHAR(128) PATH '$.correlation.broker_order_id',
                batch_native_session VARCHAR(128) PATH '$.correlation.broker_order_session_key'))) f
        JOIN option_order_group g ON g.account_key=r.account_key AND g.round_id=:round
        WHERE r.account_key=:key AND r.processing_state<>'APPLIED' AND (
            EXISTS (SELECT 1 FROM option_order_client_ref c WHERE c.group_id=g.group_id
                AND c.client_order_ref=BINARY COALESCE(f.batch_client_ref,f.client_ref))
            OR EXISTS (SELECT 1 FROM option_broker_order_link l WHERE l.group_id=g.group_id
                AND l.broker_order_id=BINARY COALESCE(f.batch_native_id,f.native_id)
                AND l.broker_order_session_key=BINARY COALESCE(f.batch_native_session,f.native_session)))
        ORDER BY r.receipt_id,g.group_id LIMIT :limit""",
        dict(key=key, round=round_id, limit=MAX_EVIDENCE_ROWS+1))


async def research_group_history(session, query):
    """Use original native end times and durable local unsent receipts."""
    records = await rows(session, """SELECT g.group_id,g.created_at,
        (SELECT MAX(f.effective_at) FROM option_order_status_fact f
          JOIN option_order_raw_inbox r ON r.receipt_id=f.receipt_id AND r.processing_state='APPLIED'
          WHERE f.group_id=g.group_id AND f.status IN ('FILLED','CANCELED','REJECTED','EXPIRED')) AS terminal_at,
        JSON_VALUE(c.receipt_payload,'$.canceled_at') AS canceled_at,
        JSON_VALUE(c.receipt_payload,'$.request.reason') AS unsent_reason,
        JSON_QUERY(o.payload,'$.entry_preflight') AS entry_preflight
        FROM option_order_group g
        LEFT JOIN option_cancel_command c ON c.account_key=g.account_key AND c.group_id=g.group_id
          AND g.admission_phase='ABORTED' AND g.status='CANCELED' AND c.phase='ACKNOWLEDGED'
          AND c.receipt_hash=c.command_hash AND JSON_VALUE(c.receipt_payload,'$.kind')='NOT_SENT'
          AND JSON_VALUE(c.receipt_payload,'$.original.order_group.order_group_id')=g.group_id
          AND JSON_VALUE(c.receipt_payload,'$.original.payload_hash')=g.payload_hash
        LEFT JOIN option_order_outbox o ON o.group_id=g.group_id AND o.account_key=g.account_key
          AND o.resource_version=CAST(JSON_VALUE(c.accepted_receipt,'$.resource_version') AS UNSIGNED)
          AND o.event_kind='CANCELED_NOT_SENT' AND JSON_VALUE(o.payload,'$.proof_hash')=c.receipt_hash
        WHERE g.account_key=:key AND g.round_id=:round AND g.basket_id=:basket
          AND g.session_id=:scope AND g.plan_hash=:plan ORDER BY g.group_id""",
        dict(key=account_key(query.context), round=query.round_id, basket=query.basket_id,
             scope=query.protection_session_id, plan=query.plan_hash))
    history = []
    for record in records:
        terminal = record['terminal_at']
        canceled_at = record['canceled_at']
        terminal_at = canceled_at or (utc_string(terminal.replace(tzinfo=timezone.utc)) if terminal is not None else None)
        item = dict(group_id=record['group_id'],
            created_at=utc_string(record['created_at'].replace(tzinfo=timezone.utc)), terminal_at=terminal_at,
            unsent_reason=record['unsent_reason'] if canceled_at else None)
        if record['entry_preflight'] is not None:
            item['entry_preflight'] = payload(record['entry_preflight'])
        history.append(item)
    return history


def _verify_group_authority(states, groups):
    for state in states:
        group = groups[state['group_id']]
        require(retained_command_hash(state['request']) == state['payload_hash'] and
                retained_spec_hash(state['frozen_spec']) == state['plan_hash'] == group.plan_hash and
                (state['group_id'], state['basket_id'], state['round_id'], state['action'], state['session_id']) ==
                (group.order_group_id, group.basket_id, group.round_id, group.action, group.protection_session_id),
                'GROUP_AUTHORITY_CONFLICT', 'Owned group identity differs from its immutable command or plan.')


class OptionOwnershipRepository:
    def __init__(self, session_factory):
        self.sessions = session_factory

    @staticmethod
    async def _cursor(session, key):
        cursor = await row(session, "SELECT consumed_sequence FROM option_broker_feed_cursor WHERE account_key=:key", {"key": key})
        return cursor["consumed_sequence"] if cursor else 0

    async def delivery_cursor(self, target):
        async with self.sessions() as session:
            # This monotonic delivery position only bounds the next immutable
            # Runner page; it is not ownership or admission authority. Do not
            # queue this observation behind full financial projection writers.
            # The final snapshot still verifies its cursor under the existing
            # account lock against the independently observed Runner head.
            return await self._cursor(session, account_key(target))

    @staticmethod
    async def _bounds(session, key):
        # Read all evidence or explicitly fail. No truncated snapshot can claim
        # completeness. Historical evidence also has a bounded work budget.
        tables = ("option_order_group", "option_execution_identity", "option_owned_lot", "option_broker_order_link", "option_lifecycle_allocation")
        counts = await rows(session, ' UNION ALL '.join(
            f'SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key' for table in tables), {'key': key})
        for count in counts:
            require(count["n"] <= MAX_EVIDENCE_ROWS, "OWNERSHIP_EVIDENCE_LIMIT", "Account ownership requires a larger snapshot workflow.")

    @staticmethod
    async def _verified_native_links(session, key, groups, group_id=None, research_round=None):
        scope = {'key': key, 'group_id': group_id}
        where = ' AND l.group_id=:group_id' if group_id is not None else ''
        if research_round is not None:
            scope['round'] = research_round.round_id
            where += ''' AND EXISTS (SELECT 1 FROM option_order_group g
                WHERE g.group_id=l.group_id AND g.account_key=:key AND g.round_id=:round)'''
        limit = 1001 if group_id is not None else MAX_EVIDENCE_ROWS+1
        links = await rows(session, """SELECT l.*,r.account_key AS raw_account,r.raw_payload,r.raw_hash,
            r.normalized,r.normalized_hash,r.processing_state FROM option_broker_order_link l
            JOIN option_order_raw_inbox r ON r.receipt_id=l.evidence_receipt_id
            WHERE l.account_key=:key"""+where+' ORDER BY l.link_key LIMIT :limit', {**scope, 'limit':limit})
        require(len(links)<limit,'ORDER_IDENTITY_LIMIT','Native linkage exceeds its bounded view.')
        verified = []
        for batch in retained_batches(links):
            verified.extend(await to_thread(OptionOwnershipRepository._verify_links, batch, key, groups))
        return verified

    @staticmethod
    def _verify_links(links, key, groups):
        result = []
        for link in links:
            group = groups.get(link["group_id"])
            require(group is not None and link["raw_account"] == key and link["processing_state"] == "APPLIED" and
                    link["link_key"] == digest([key, link["broker_order_session_key"], link["broker_order_id"]]) and
                    link["client_order_ref"] == client_order_reference(group.execution_target, group.order_group_id),
                    "BROKER_CORRELATION_CONFLICT", "Native ownership link differs from the retained group authority.")
            require(sha256(bytes(link["raw_payload"])).hexdigest() == link["raw_hash"],
                    "RAW_AUTHORITY_CONFLICT", "Native order ownership requires intact original evidence.")
            proven = False
            for component in retained_link_facts(link['normalized'], link['normalized_hash']):
                correlation = component.correlation
                leg = (next((item.leg_id for item in group.legs if item.contract_id == component.contract_id), None)
                       if component.kind == "LEG_LINK" else component.leg_id)
                if (correlation.client_order_ref, correlation.broker_order_id, correlation.broker_order_session_key, leg) == (
                        link["client_order_ref"], link["broker_order_id"], link["broker_order_session_key"], link["leg_id"]):
                    proven = True
            require(proven, "BROKER_CORRELATION_CONFLICT", "Native order link has no exact retained linkage fact.")
            require(link['leg_id'] is None or any(leg.leg_id == link['leg_id'] for leg in group.legs),
                'BROKER_CORRELATION_CONFLICT','Native leg differs from the original group.')
            result.append(dict(broker_order_id=link['broker_order_id'],
                broker_session_ref=digest(['broker-order-session',key,link['broker_order_session_key']]),
                broker_order_ref=native_order_reference(group.execution_target,link['broker_order_session_key'],link['broker_order_id']),
                leg_id=link['leg_id'],receipt_id=link['evidence_receipt_id']))
        return result

    @classmethod
    async def _native_refs(cls, session, key, groups, *, research_round=None):
        return sorted(item['broker_order_ref'] for item in await cls._verified_native_links(
            session,key,groups,research_round=research_round))

    async def order_identity(self, query):
        from ati_shared_sdk.common.options.order_identity import OrderIdentityEvidence
        key=account_key(query.context)
        async with self.sessions() as session:
            account=await row(session,'SELECT account_key FROM option_order_account WHERE account_key=:key FOR UPDATE',dict(key=key))
            state=await row(session,'SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id',
                dict(key=key,id=query.order_group_id)) if account else None
            if state is None:
                raise OptionDomainError('ORDER_GROUP_NOT_FOUND','The original group was not found in this account.',status=404)
            request,frozen=payload(state['request']),payload(state['frozen_spec'])
            group=OrderGroup.model_validate(dict(request['order_group'],status=state['status']))
            OptionExecutionSpec.model_validate(frozen)
            require(content_hash('OptionOrderGroupCommand',request) == state['payload_hash'] == request['payload_hash'] and
                content_hash('OptionExecutionSpec',frozen) == state['plan_hash'] == group.plan_hash and
                (group.order_group_id,group.basket_id,group.round_id,group.plan_hash,group.protection_session_id,group.execution_target) ==
                (query.order_group_id,query.basket_id,query.round_id,query.plan_hash,query.protection_session_id,query.context),
                'ORDER_IDENTITY_SCOPE_CHANGED','Group differs from its original immutable command or query.')
            reference=await row(session,'SELECT client_order_ref FROM option_order_client_ref WHERE account_key=:key AND group_id=:id',
                dict(key=key,id=query.order_group_id))
            links=await self._verified_native_links(session,key,{group.order_group_id:group},group.order_group_id)
            now=(await row(session,'SELECT UTC_TIMESTAMP(6) AS now',{}))['now'].replace(tzinfo=timezone.utc)
            body=dict(query=query.model_dump(mode='json'),client_order_ref=reference['client_order_ref'] if reference else None,
                links=links,as_of=utc_string(now))
            return OrderIdentityEvidence(**body,checkpoint=digest(body))

    async def snapshot(self, target, *, observed_runner_head, protection_query=None, research=False,
                       include_group_history=False, research_head_task=None, account_read=False):
        try:
            return await self._snapshot(target, observed_runner_head=observed_runner_head, protection_query=protection_query,
                                        research=research, include_group_history=include_group_history,
                                        research_head_task=research_head_task, account_read=account_read)
        except ValidationError as exc:
            raise OptionDomainError("OWNERSHIP_AUTHORITY_CONFLICT", "Stored ownership evidence is malformed.", status=409) from exc

    async def _snapshot(self, target, *, observed_runner_head, protection_query=None, research=False,
                        include_group_history=False, research_head_task=None, account_read=False):
        started = perf_counter()
        target = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        require(observed_runner_head is None or type(observed_runner_head) is int and 0 <= observed_runner_head <= 2**53 - 1,
                "JOURNAL_CURSOR_INVALID", "A server-observed Runner head is required.")
        require(not account_read or protection_query is None and not research,
                'OWNERSHIP_REQUEST_INVALID', 'Account observations cannot request a protection session.')
        require(research_head_task is None or (observed_runner_head is None and
                (account_read or research and protection_query is not None)),
                'JOURNAL_CURSOR_INVALID', 'Only read-only snapshots may overlap an independent Runner head read.')
        key = account_key(target)
        async with self.sessions() as session:
            read_as_of = None
            research_round = (ProtectionOrdersQuery.model_validate(protection_query.model_dump(mode='json'))
                              if research and protection_query is not None else None)
            if research_round is not None:
                # Reports verify the requested round. Account and Risk retain
                # the full ownership authority through their existing paths.
                require(research_round.context == target, 'EXECUTION_TARGET_CHANGED', 'Research query differs from observed context.')
                read_as_of = await _research_read_view(session, target)
            elif account_read:
                read_as_of = await _research_read_view(session, target)
                await self._bounds(session, key)
            else:
                await lock_account(session, target)
                await self._bounds(session, key)
            scope = protection_query.protection_session_id if protection_query else None
            round_id = protection_query.round_id if protection_query else None
            params = dict(key=key, scope=scope, round=round_id, limit=MAX_EVIDENCE_ROWS + 1)
            condition = ' AND (round_id=:round OR session_id=:scope)' if research_round is not None else ''
            states = await rows(session, """SELECT group_id,basket_id,round_id,session_id,action,status,request,
                payload_hash,frozen_spec,plan_hash,progress_reasons,resource_version,active_close_key,admission_phase,
                IF(session_id=:scope OR round_id=:round,dispatch_receipt,NULL) AS dispatch_receipt,
                IF(session_id=:scope OR round_id=:round,dispatch_receipt_hash,NULL) AS dispatch_receipt_hash
                FROM option_order_group WHERE account_key=:key""" + condition + ' LIMIT :limit', params)
            require(len(states) <= MAX_EVIDENCE_ROWS, 'OWNERSHIP_EVIDENCE_LIMIT', 'Order groups exceed their snapshot budget.')
            if research_round is not None:
                require(all((state['basket_id'],state['round_id'],state['plan_hash'],state['session_id']) ==
                        (research_round.basket_id,round_id,research_round.plan_hash,scope) for state in states),
                        'PROTECTION_SCOPE_CONFLICT', 'Protection session differs from the retained Orders plan.')
            account, states, groups, projection, facts, allocations = await ownership_projection(
                session, target, states=states, research_round=research_round)
            if account is None and read_as_of is not None:
                # The first mutation initializes the database defaults. An
                # empty historical read need not create a financial account.
                require(not states and not facts and not allocations, "OWNERSHIP_AUTHORITY_CONFLICT",
                        "Financial records have no owning account.")
                account = dict(account_sequence=0, raw_sequence=0, ownership_sequence=0, ownership_reasons=None)
            for batch in retained_batches(states):
                await to_thread(_verify_group_authority, batch, groups)
            lot_condition = ' AND basket_id=:basket AND round_id=:round' if research_round is not None else ''
            stored = {item["lot_id"]: item for item in await rows(session,
                "SELECT * FROM option_owned_lot WHERE account_key=:key" + lot_condition,
                {**params, 'basket':research_round.basket_id if research_round is not None else None})}
            require(set(stored) == set(projection.lots), "OWNERSHIP_AUTHORITY_CONFLICT", "Owned lot inventory differs from unique executions.")
            lots = []
            for identity, lot in sorted(projection.lots.items()):
                current = stored[identity]
                check_lot_identity(current, key, lot, facts[lot.fill_id])
                require(all(current[name] == value for name, value in lot_values(lot).items()),
                        "OWNERSHIP_AUTHORITY_CONFLICT", "Owned quantity differs from exact executions and allocations.")
                # Keep zero and negative corrected remainders. Expiry and a
                # close reservation cannot erase an actual holding.
                lots.append(OwnedLotEvidence(lot_id=identity, basket_id=lot.basket_id, round_id=lot.round_id,
                    contract_id=lot.contract_id, signed_remaining_contracts=lot.signed_remaining, source_ref=current["source_ref"]))
            for allocation in allocations:
                require(allocation["consumed_contracts"] == projection.consumed.get((allocation["group_id"], allocation["lot_id"]), 0),
                        "ALLOCATION_AUTHORITY_CONFLICT", "Consumed close allocation differs from executions.")
            require(account["ownership_sequence"] == account["account_sequence"] and (research_round is not None or
                    set(payload(account["ownership_reasons"]) or []) == projection.reasons),
                    "OWNERSHIP_AUTHORITY_CONFLICT", "Stored ownership checkpoint differs from its financial authority.")
            projected = perf_counter()
            owned = await self._native_refs(session, key, groups, research_round=research_round)
            linked = perf_counter()
            pending = (await round_pending_events(session, key, round_id) if research_round is not None else
                await rows(session, """SELECT receipt_id,IF(:scoped,normalized,NULL) AS normalized FROM option_order_raw_inbox
                WHERE account_key=:key AND processing_state<>'APPLIED' ORDER BY receipt_id LIMIT :limit""",
                {"key": key, "scoped": protection_query is not None, "limit": MAX_EVIDENCE_ROWS + 1}))
            unresolved = {item["receipt_id"] for item in pending}
            reasons = set(projection.reasons)
            recovery = await row(session, "SELECT recovery_id FROM option_protection_recovery WHERE account_key=:key AND phase='PENDING' LIMIT 1", {"key": key})
            if recovery is not None:
                reasons.add("TERMINAL_EXPOSURE_RECOVERY_REQUIRED")
            if pending: reasons.add("ORDER_EVENTS_UNRESOLVED")
            for state in states:
                progress = payload(state["progress_reasons"]) or []
                if progress or state["status"] in {"SENDING", "SUBMISSION_UNKNOWN", "CANCEL_PENDING"}:
                    unresolved.add(state["group_id"])
                    reasons.update(progress)
                    if state["status"] in {"SENDING", "SUBMISSION_UNKNOWN", "CANCEL_PENDING"}:
                        reasons.add("ORDER_STATE_UNRESOLVED")
            require(len(unresolved) <= MAX_EVIDENCE_ROWS, "OWNERSHIP_EVIDENCE_LIMIT", "Unresolved evidence exceeds the snapshot budget.")
            consumed = await self._cursor(session, key)
            if research_head_task is not None:
                # A concurrent head can advance past this read view. That
                # contributes lag and cannot certify newer financial facts.
                observed_runner_head = await research_head_task
            if observed_runner_head is None:
                reasons.add("BROKER_JOURNAL_UNAVAILABLE")
            elif consumed < observed_runner_head:
                reasons.add("BROKER_JOURNAL_LAG")
            # Financial reads hold the account lock through assembly. Research
            # readers can coexist with a later commit and must date their facts
            # at the original read view.
            now = read_as_of or (await row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now'].replace(tzinfo=timezone.utc)
            wire = dict(execution_target=target.model_dump(mode="json"), as_of=utc_string(now), complete=not reasons,
                lots=[lot.model_dump(mode="json") for lot in lots], allocated_lifecycle_refs=sorted(projection.allocated_lifecycle_refs),
                unresolved_order_refs=sorted(unresolved), owned_order_refs=owned, quality_reasons=sorted(reasons))
            fee_started = perf_counter()
            fee_refs = await allocated_fee_refs(session, key, research_round=research_round)
            if fee_refs:
                wire["allocated_fee_refs"] = fee_refs
            # Account persists this entire evidence object with its checkpoint.
            # Delivery progress proves neither source completeness nor lifecycle allocation.
            checkpoint = await to_thread(digest, {"evidence": wire, "financial_sequence": account["account_sequence"],
                "raw_sequence": account["raw_sequence"], "consumed_sequence": consumed, "runner_head": observed_runner_head})
            ownership = OrdersOwnershipEvidence(checkpoint=checkpoint, **wire)
            elapsed = perf_counter() - started
            if account_read and elapsed >= .5:
                LOGGER.info('Account ownership read total_ms=%.1f projection_ms=%.1f links_ms=%.1f fees_ms=%.1f',
                    elapsed*1000, (projected-started)*1000, (linked-projected)*1000,
                    (perf_counter()-fee_started)*1000)
            if protection_query is None:
                return ownership
            query = ProtectionOrdersQuery.model_validate(protection_query.model_dump(mode="json"))
            require(query.context == target, "EXECUTION_TARGET_CHANGED", "Protection query differs from observed context.")
            selected = []
            pending_groups = ({item['group_id'] for item in pending} if research_round is not None else
                              await pending_option_groups(session, target, groups, pending))
            corrections = {item['group_id'] for item in allocations if item['released']
                and effective_consumption(item) != item['consumed_contracts']}
            reprices = {}
            reprice_scope = ''' AND EXISTS (SELECT 1 FROM option_order_group g WHERE g.group_id=r.group_id
                AND g.account_key=:key AND g.round_id=:round)''' if research_round is not None else ''
            for reprice in await rows(session, """SELECT r.group_id,r.request_payload FROM option_reprice_request r
                    WHERE r.account_key=:key AND r.phase='PENDING'""" + reprice_scope, params):
                reprices.setdefault(reprice['group_id'], reprice)
            for state in states:
                group = groups[state["group_id"]]
                if group.protection_session_id != query.protection_session_id and group.round_id != query.round_id:
                    continue
                require((group.basket_id, group.round_id, group.plan_hash, group.protection_session_id) ==
                        (query.basket_id, query.round_id, query.plan_hash, query.protection_session_id),
                        "PROTECTION_SCOPE_CONFLICT", "Protection session differs from the retained Orders plan.")
                reprice = reprices.get(state['group_id'])
                rejection = None
                if state.get('dispatch_receipt'):
                    from ati_shared_sdk.common.options.option_dispatch import OptionDispatchReceipt
                    receipt = payload(state['dispatch_receipt'])
                    require(digest(receipt) == state['dispatch_receipt_hash'],
                        'DISPATCH_RECEIPT_INVALID', 'Stored native receipt changed.')
                    native = OptionDispatchReceipt.model_validate(receipt)
                    if native.native['status'] in {'CANCELED', 'REJECTED'}:
                        rejection = native.native.get('rejection_reason')
                selected.append(dict(order_group={**group.model_dump(mode="json"), "status": state["status"]},
                    resource_version=state["resource_version"], active_close=state["active_close_key"] is not None,
                    progress_reasons=sorted(set(payload(state["progress_reasons"]) or [])
                        | ({ALLOCATION_CHANGED} if group.order_group_id in corrections else set())
                        | ({'ORDER_EVENTS_UNRESOLVED'} if group.order_group_id in pending_groups else set())),
                    **({"reprice_request": payload(reprice["request_payload"])} if reprice else {}),
                    **({'rejection_reason': rejection} if rejection else {}),
                    **({"dispatch_attempted": True} if state["admission_phase"] == "AUTHORIZED" else {})))
            selected_lots = [dict(lot_id=lot.lot_id, leg_id=lot.leg_id, contract_id=lot.contract_id,
                signed_remaining_contracts=lot.signed_remaining, reserved_close_contracts=lot.reserved_contracts)
                for lot in projection.lots.values() if (lot.basket_id, lot.round_id) == (query.basket_id, query.round_id)]
            evidence = dict(query=query.model_dump(mode="json"), ownership=ownership.model_dump(mode="json"),
                financial_sequence=account["account_sequence"], raw_sequence=account["raw_sequence"],
                groups=sorted(selected, key=lambda item: item["order_group"]["order_group_id"]),
                lots=sorted(selected_lots, key=lambda item: item["lot_id"]))
            selected_groups = {item["order_group"]["order_group_id"] for item in selected if item["order_group"]["action"] == "OPEN"}
            opening = [payload(fact["payload"]) for fact in facts.values() if fact["linked_group"] in selected_groups]
            if opening:
                evidence["opening_fills"] = sorted(opening, key=lambda item: item["fill_id"])
            fees = await rows(session, """SELECT f.payload,f.payload_hash FROM option_fee_revision f
                JOIN order_fills financial ON financial.id=f.order_fill_id
                JOIN option_order_leg l ON l.order_id=financial.order_id
                JOIN option_order_group g ON g.group_id=l.group_id
                WHERE f.account_key=:key AND g.round_id=:round AND g.basket_id=:basket
                  AND NOT EXISTS (SELECT 1 FROM option_fee_revision newer WHERE newer.account_key=f.account_key
                    AND newer.fill_id=f.fill_id AND newer.revision>f.revision)
                ORDER BY f.fill_id LIMIT 10001""", dict(key=key, round=query.round_id, basket=query.basket_id))
            require(len(fees) <= MAX_EVIDENCE_ROWS, "RESEARCH_EVIDENCE_LIMIT", "Research fees exceed the bounded snapshot.")
            fee_payloads = [payload(item["payload"]) for item in fees]
            require(all(digest(value) == item["payload_hash"] for item, value in zip(fees, fee_payloads)),
                    "RESEARCH_EVIDENCE_CHANGED", "Retained fee evidence changed.")
            opening_ids={fill['fill_id'] for fill in opening}
            opening_fees=[fee for fee in fee_payloads if fee['fill_id'] in opening_ids]
            if opening_fees:evidence['opening_fee_revisions']=opening_fees
            protection = await to_thread(lambda: ProtectionOrdersEvidence(checkpoint=digest(evidence), **evidence))
            if not research:
                return protection
            from ati_shared_sdk.common.options.research_evidence import ResearchRoundEvidence
            selected_groups = {item["order_group"]["order_group_id"] for item in selected}
            fills = [payload(fact["payload"]) for fact in facts.values() if fact["linked_group"] in selected_groups]
            body = dict(protection=protection.model_dump(mode="json"), fills=sorted(fills, key=lambda item: item["fill_id"]), fee_revisions=fee_payloads)
            from .options_round_financials import round_financial_facts
            body.update(await round_financial_facts(session, query))
            from .options_external_close import booked_closes
            external = [item.model_dump(mode='json') for item in await booked_closes(session, target, research_round=query)]
            if external:
                body['external_closes'] = external
            if include_group_history:
                group_history = await research_group_history(session, query)
                if group_history:
                    body['group_history'] = group_history
            return await to_thread(lambda: ResearchRoundEvidence(checkpoint=digest(body), **body))


class OptionOwnershipService:
    def __init__(self, repository, guard, runner, collector=None):
        self.repository, self.guard, self.runner = repository, guard, runner
        self.collector = collector

    async def protection_snapshot(self, query):
        query = ProtectionOrdersQuery.model_validate(query.model_dump(mode="json"))
        return await self.option_ownership(query.context, protection_query=query)

    async def account_snapshot(self, target):
        # The native subscriber owns catch-up. A read reports any gap against
        # the exact committed view and never waits for callback replay.
        async def observe():
            try:
                async with timeout(ACCOUNT_SOURCE_WAIT_SECONDS):
                    return await self._observed_head(target, collect=False)
            except TimeoutError:
                return None

        head = create_task(observe())
        try:
            return await self.repository.snapshot(target, observed_runner_head=None, research_head_task=head, account_read=True)
        finally:
            if not head.done():
                head.cancel()
            await gather(head, return_exceptions=True)

    async def research_snapshot(self, query, *, include_group_history=False):
        query = ProtectionOrdersQuery.model_validate(query.model_dump(mode="json"))
        # Reporting observes the retained native journal boundary, including
        # after reconnection. It neither collects callbacks nor needs the old
        # execution connection to remain active. Missing source coverage is
        # explicit; local orders, fills and ownership remain readable.
        async def observe():
            try:
                async with timeout(RESEARCH_SOURCE_WAIT_SECONDS):
                    return await self._observed_head(query.context, collect=False)
            except TimeoutError:
                return None

        head = create_task(observe())
        try:
            return await self.repository.snapshot(query.context, observed_runner_head=None, protection_query=query,
                research=True, include_group_history=include_group_history, research_head_task=head)
        finally:
            if not head.done():
                head.cancel()
            await gather(head, return_exceptions=True)

    async def order_identity(self, query):
        from ati_shared_sdk.common.options.order_identity import OrderIdentityQuery
        checked=OrderIdentityQuery.model_validate(query.model_dump(mode='json'))
        return await self.repository.order_identity(checked)

    async def option_ownership(self, target, *, protection_query=None, research=False):
        if (not research and self.collector is not None
                and callable(getattr(self.runner, 'option_journal_events', None))):
            # A current native head plus a fully verified locked projection
            # already proves coverage. Do not run duplicate ingestion/replay
            # transactions on every Account read when nothing is pending.
            # Lag, unresolved frames or unknown source still take catch-up.
            head = await self._observed_head(target, collect=False)
            if head is not None:
                consumed = await self.repository.delivery_cursor(target)
                # A known lag cannot produce complete ownership. Replaying a
                # whole locked financial projection before catch-up only ages
                # Account's independent balances; use the same bounded native
                # collector first and retain the final complete verification.
                if consumed >= head:
                    current = await self.repository.snapshot(target, observed_runner_head=head,
                        protection_query=protection_query, research=False)
                    # Protection reads carry the same full locked ownership
                    # proof, plus the original scoped groups/lots/fee checks.
                    # A query-specific view is not a reason to replay an
                    # already consumed, complete native boundary again.
                    ownership = current.ownership if protection_query is not None else current
                    scoped_groups = current.groups if protection_query is not None else ()
                    scoped_ids = {item.order_group.order_group_id for item in scoped_groups}
                    scoped_current = (bool(scoped_groups)
                        and not {'BROKER_JOURNAL_LAG', 'BROKER_JOURNAL_UNAVAILABLE'}.intersection(ownership.quality_reasons)
                        and not scoped_ids.intersection(ownership.unresolved_order_refs)
                        and not any(item.progress_reasons for item in scoped_groups))
                    # Pending callbacks for a different position do not need
                    # another full replay to read this already-current round.
                    # The global incomplete proof is kept intact for callers.
                    if ownership.complete or scoped_current:
                        return current
        head = await self._observed_head(target, collect=True)
        return await self.repository.snapshot(target, observed_runner_head=head,
            protection_query=protection_query, research=research)

    async def _observed_head(self, target, *, collect):
        # This observation is source coverage, not another service's ready
        # state or permission to read Orders' own durable ledger. Keep local
        # facts available if the peer is disconnected or rejects its scope.
        # Never substitute the consumed cursor for an unknown source head.
        try:
            if collect and self.collector is not None:
                # Avoid the Account -> Orders -> Account fee-read cycle.
                progress = await self.collector.collect(target, limit=100, collect_account_fees=False)
                for _ in range(4):
                    # No further source page can normalize an already delivered
                    # unresolved frame. The native interpreter owns that work;
                    # retain its incomplete proof without five identical passes.
                    if not progress['has_more']:
                        break
                    progress = await self.collector.collect(target, limit=100, collect_account_fees=False)
                return progress['observed_runner_head']
            require(self.runner is not None, 'BROKER_JOURNAL_UNAVAILABLE', 'Native journal source is unavailable.')
            cursor = await self.repository.delivery_cursor(target)
            query = JournalQuery(context=target, after_sequence=cursor, limit=1)
            page = await self.runner.option_journal_events(query)
            page = JournalPage.model_validate(page.model_dump(mode="json"))
            require(page.context == target and page.after_sequence == cursor and len(page.events) <= 1,
                "BROKER_OPTIONS_RESPONSE_INVALID", "Runner ownership observation changed scope or delivery cursor.")
            return page.head_sequence
        except Exception as exc:
            LOGGER.warning('Orders retained facts remain readable; native journal coverage is unavailable: %s',
                getattr(exc, 'code', type(exc).__name__))
            return None
