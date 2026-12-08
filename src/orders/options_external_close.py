"""Book uniquely attributable IBKR broker-side closes from retained executions."""

from collections import defaultdict
from datetime import timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path

from sqlalchemy.exc import ProgrammingError

from ati_shared_sdk.common.change_workers import notify_committed
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.execution_identity import option_execution_key
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.order_events import BROKER_FACT
from ati_shared_sdk.common.options.research_evidence import ExternalOptionClose

from .options_ownership import ownership_projection, payload, project_ownership, rows
from .options_store import lock_account, row
from .options_terminal import native_terminal_groups, release_close_allocations


TERMINAL = frozenset({'FILLED', 'CANCELED', 'REJECTED', 'EXPIRED'})
SOURCE = 'IB_OPTION_CALLBACK'
PENDING_LIMIT = 1000


async def ensure_schema(sessions):
    async with sessions() as session:
        try:
            await session.execute('SELECT 1 FROM option_external_close_execution LIMIT 0')
        except ProgrammingError as exc:
            if not exc.orig.args or exc.orig.args[0] != 1146:
                raise
            path = Path(__file__).with_name('migrations') / '20261118_141500_option_external_close.sql'
            await session.execute(path.read_text(encoding='utf-8'))


def external_execution(record):
    """Recognize standalone native fills with neither API nor managed identity."""
    if record['source'] != SOURCE or not record['normalized']:
        return None
    try:
        raw = payload(record['raw_payload'])
        wire = payload(record['normalized'])
        execution = raw['execution']
        contract = raw['contract']
        if (raw['kind'] != 'execDetails' or raw.get('parent') is not None
                or contract['secType'] != 'OPT' or execution['orderRef'] != ''
                or type(execution['permId']) is not int or execution['permId'] <= 0
                or type(contract['conId']) is not int or contract['conId'] <= 0
                or (execution['clientId'], execution['orderId']) != (0, 0)
                or execution['modelCode'] or execution['pendingPriceRevision']
                or execution['acctNumber'] != raw['native_account_ref']):
            return None
        normalized = BROKER_FACT.validate_python(wire)
        if normalized.kind != 'BATCH' or len(normalized.facts) != 1:
            return None
        fact = normalized.facts[0]
        correlation = fact.correlation
        if (fact.kind != 'EXECUTION' or fact.revision != 1 or fact.is_bust or fact.native_evidence is not None
                or not execution['execId'].endswith('.01') or execution['execId'] != fact.broker_execution_id
                or correlation.client_order_ref is not None or correlation.broker_order_session_key != 'IBKR_PERM_ID'
                or correlation.broker_order_id != f"{execution['permId']}:{contract['conId']}"
                or {'SLD': 'SELL', 'BOT': 'BUY'}.get(execution['side']) != fact.side
                or Decimal(str(execution['shares'])) != fact.contracts or Decimal(str(execution['price'])) != Decimal(fact.price)
                or utc_datetime(execution['time']) != utc_datetime(fact.effective_at)):
            return None
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OptionDomainError):
        return None
    require(sha256(record['raw_payload']).hexdigest() == record['raw_hash'] and digest(wire) == record['normalized_hash'],
            'RAW_AUTHORITY_CONFLICT', 'External close requires its intact original broker receipt.')
    return fact


def execution_key(target, fact):
    return option_execution_key(target, fact.broker_execution_id, fact.contract_id)


def stored_close(target, stored):
    proof = payload(stored['proof'])
    fact = external_execution(stored)
    require(fact is not None and stored['processing_state'] == 'APPLIED'
            and stored['execution_key'] == execution_key(target, fact)
            and stored['proof_hash'] == digest(proof)
            and (proof['lot_id'], proof['normalized_hash']) == (stored['lot_id'], stored['normalized_hash']),
            'EXTERNAL_CLOSE_AUTHORITY_CONFLICT', 'External close attribution differs from its retained broker evidence.')
    return ExternalOptionClose(lot_id=stored['lot_id'], leg_id=proof['leg_id'],
                               receipt_id=stored['receipt_id'], execution_key=stored['execution_key'], execution=fact)


async def booked_closes(session, target, *, research_round=None):
    if target.broker != 'IBKR':
        return []
    params = {'key': account_key(target)}
    condition = ''
    if research_round is not None:
        params.update(basket=research_round.basket_id, round=research_round.round_id)
        condition = """ AND EXISTS (SELECT 1 FROM option_owned_lot l WHERE l.lot_id=a.lot_id
            AND l.account_key=:key AND l.basket_id=:basket AND l.round_id=:round)"""
    records = await rows(session, """SELECT a.*,r.source,r.raw_payload,r.raw_hash,r.normalized,r.normalized_hash,r.processing_state
        FROM option_external_close_execution a JOIN option_order_raw_inbox r
          ON r.receipt_id=a.receipt_id AND r.account_key=a.account_key
        WHERE a.account_key=:key""" + condition + ' ORDER BY a.financial_sequence LIMIT 10001', params)
    require(len(records) <= 10000, 'OWNERSHIP_EVIDENCE_LIMIT', 'External close evidence exceeds its bounded snapshot.')
    return [stored_close(target, item) for item in records]


async def apply_external_close_projection(session, target, projection, *, research_round=None):
    for close in await booked_closes(session, target, research_round=research_round):
        fact, lot = close.execution, projection.lots.get(close.lot_id)
        require(lot is not None and (lot.leg_id, lot.contract_id) == (close.leg_id, fact.contract_id)
                and lot.direction == (1 if fact.side == 'SELL' else -1),
                'EXTERNAL_CLOSE_AUTHORITY_CONFLICT', 'External close changed its original opening lot.')
        lot.closed_contracts += fact.contracts
        if lot.open_contracts - lot.closed_contracts < lot.reserved_contracts:
            projection.reasons.add('EXTERNAL_CLOSE_EXPOSURE_REVIEW_REQUIRED')


async def already_booked(session, target, record, fact):
    if target.broker != 'IBKR' or external_execution(record) != fact:
        return None
    entry = await row(session, """SELECT a.*,r.normalized_hash FROM option_external_close_execution a
        JOIN option_order_raw_inbox r ON r.receipt_id=a.receipt_id
        WHERE a.account_key=:key AND a.execution_key=:execution""",
        {'key': account_key(target), 'execution': execution_key(target, fact)})
    if entry is None:
        return None
    require(entry['normalized_hash'] == record['normalized_hash'], 'EXTERNAL_CLOSE_AUTHORITY_CONFLICT',
            'Repeated broker execution differs from its original booked economics.')
    return {'external_close_receipt_id': entry['receipt_id'], 'lot_id': entry['lot_id']}


async def managed_execution_exists(session, target, fact):
    key = account_key(target)
    reference = fact.correlation.broker_order_id
    existing = await row(session, """SELECT 1 AS owned FROM option_broker_order_link
        WHERE account_key=:key AND broker_order_session_key='IBKR_PERM_ID'
        AND broker_order_id IN (:native,:parent)
        UNION ALL SELECT 1 FROM option_order_effect_owner WHERE execution_key=:execution
        UNION ALL SELECT 1 FROM option_execution_identity
        WHERE account_key=:key AND broker_execution_id=:broker_execution AND contract_id=:contract LIMIT 1""",
        {'key': key, 'native': reference, 'parent': reference.partition(':')[0], 'execution': execution_key(target, fact),
         'broker_execution': fact.broker_execution_id, 'contract': fact.contract_id})
    return existing is not None


def candidate_lot(fact, projection, snapshot):
    observation = snapshot.observation
    open_lots = [lot for lot in projection.lots.values() if lot.contract_id == fact.contract_id and lot.signed_remaining]
    if len(open_lots) != 1:
        return None
    lot = open_lots[0]
    delta = fact.contracts if fact.side == 'BUY' else -fact.contracts
    # Retire a fully closed lot. A partial liquidation or another live lot
    # requires further attribution evidence and stays in the ordinary inbox.
    position = next((item for item in observation.positions if item.contract.contract_id == fact.contract_id), None)
    if (lot.signed_remaining + delta != 0 or (position is not None and
            (position.signed_contracts != 0 or position.contract.multiplier != fact.multiplier))):
        return None
    observed_lots = [(item.lot_id, item.signed_remaining_contracts) for item in snapshot.ownership.lots
                     if item.contract_id == fact.contract_id and item.signed_remaining_contracts]
    if observed_lots != [(lot.lot_id, lot.signed_remaining)]:
        return None
    if any(item.contract_id == fact.contract_id and item.revision_ref in snapshot.unallocated_lifecycle
           for item in observation.lifecycle_events):
        return None
    return lot


async def prepare_close(session, target, fact, snapshot, states, groups, projection, fills, allocations):
    lot = candidate_lot(fact, projection, snapshot)
    if lot is None or await managed_execution_exists(session, target, fact):
        return None
    original = next(state for state in states if state['group_id'] == lot.order_group_id)
    spec = OptionExecutionSpec.model_validate(payload(original['frozen_spec']))
    leg = next(item for item in spec.legs if item.leg_id == lot.leg_id)
    opening = payload(fills[lot.fill_id]['payload'])
    if (leg.contract.contract_id != fact.contract_id or leg.contract.multiplier != fact.multiplier
            or utc_datetime(opening['effective_at']) >= utc_datetime(fact.effective_at)):
        return None
    related = {identity for identity, group in groups.items() if any(item.contract_id == fact.contract_id for item in group.legs)}
    if any(state['group_id'] in related and (state['status'] not in TERMINAL or payload(state['progress_reasons']))
           for state in states):
        return None
    scoped = {item['group_id'] for item in allocations if item['lot_id'] == lot.lot_id and not item['released']}
    terminal = await native_terminal_groups(session, target, [groups[identity] for identity in scoped], snapshot)
    remaining = [item for item in allocations if item['group_id'] in scoped]
    return lot, terminal, remaining


async def apply_pending_external_closes(sessions, account_client, target, observed_head, *, snapshot=None):
    if (account_client is None and snapshot is None) or target.broker != 'IBKR' or observed_head is None:
        return 0
    key = account_key(target)
    async with sessions() as session:
        candidate = await row(session, """SELECT receipt_id FROM option_order_raw_inbox
            WHERE account_key=:key AND processing_state='PENDING' AND source=:source
              AND reason='BROKER_CORRELATION_PENDING' LIMIT 1""", {'key': key, 'source': SOURCE})
    if candidate is None:
        return 0
    if snapshot is None:
        try:
            # Passive journal replay must not trigger Account -> Orders -> Account.
            snapshot = await account_client.snapshot(target, refresh=False)
        except OptionDomainError:
            return 0
    observation = snapshot.observation
    if (observation.execution_target != target or not observation.positions_complete or not observation.orders_complete
            or observation.unresolved_positions or observation.open_order_refs or observation.unowned_order_refs):
        return 0
    async with sessions() as session:
        account = await lock_account(session, target)
        cursor = await row(session, 'SELECT consumed_sequence FROM option_broker_feed_cursor WHERE account_key=:key', {'key': key})
        if cursor is None or cursor['consumed_sequence'] != observed_head:
            return 0
        pending = await rows(session, """SELECT receipt_id,source,processing_state,reason,raw_hash,normalized_hash,
            CASE WHEN OCTET_LENGTH(raw_payload)<=32768 THEN raw_payload END AS raw_payload,
            CASE WHEN OCTET_LENGTH(normalized)<=32768 THEN normalized END AS normalized
            FROM option_order_raw_inbox WHERE account_key=:key
            AND processing_state<>'APPLIED' ORDER BY receive_sequence LIMIT :limit""",
            {'key': key, 'limit': PENDING_LIMIT + 1})
        if not pending or len(pending) > PENDING_LIMIT:
            return 0
        candidates = defaultdict(list)
        by_contract = defaultdict(set)
        for record in pending:
            if record['processing_state'] != 'PENDING' or record['reason'] != 'BROKER_CORRELATION_PENDING':
                return 0
            fact = external_execution(record)
            if fact is None:
                # A different unresolved fact can change the signed quantity.
                # Leave attribution pending until the ordinary replay resolves it.
                return 0
            native_key = execution_key(target, fact)
            candidates[native_key].append((record, fact))
            by_contract[fact.contract_id].add(native_key)
        _, states, groups, projection, fills, allocations = await ownership_projection(session, target)
        if projection.reasons:
            return 0
        planned = []
        for native_key, repeats in candidates.items():
            original, fact = repeats[0]
            if (len(by_contract[fact.contract_id]) != 1 or any(item != fact for _, item in repeats)
                    or utc_datetime(fact.effective_at) > utc_datetime(observation.as_of)):
                continue
            try:
                close = await prepare_close(session, target, fact, snapshot, states, groups, projection, fills, allocations)
            except OptionDomainError as exc:
                if exc.code in {'BROKER_TERMINAL_REQUIRED', 'BROKER_ORDER_STILL_OPEN'}:
                    continue
                raise
            if close is not None:
                planned.append((native_key, original, repeats, close))
        if not planned:
            return 0
        now = (await row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now'].replace(tzinfo=timezone.utc)
        try:
            snapshot.require_fresh(now)
        except OptionDomainError:
            return 0
        released_groups = set()
        for native_key, original, repeats, (lot, terminal, closing_allocations) in planned:
            release = [item for item in closing_allocations if item['group_id'] not in released_groups]
            await release_close_allocations(session, release)
            released_groups.update(item['group_id'] for item in release)
            proof = dict(account_checkpoint=snapshot.checkpoint, broker_snapshot_id=observation.snapshot_id,
                         checked_at=utc_string(now), lot_id=lot.lot_id, leg_id=lot.leg_id,
                         prior_quantity=lot.signed_remaining, normalized_hash=original['normalized_hash'],
                         terminal_orders=terminal)
            account['account_sequence'] += 1
            require(account['account_sequence'] <= 2**53-1, 'SEQUENCE_EXHAUSTED', 'Account event sequence exhausted.')
            await session.execute("""INSERT INTO option_external_close_execution
                (execution_key,account_key,lot_id,receipt_id,financial_sequence,proof,proof_hash,created_at)
                VALUES (:execution,:key,:lot,:receipt,:sequence,:proof,:hash,UTC_TIMESTAMP(6))""",
                {'execution': native_key, 'key': key, 'lot': lot.lot_id, 'receipt': original['receipt_id'],
                 'sequence': account['account_sequence'], 'proof': canonical_bytes(proof).decode(), 'hash': digest(proof)})
            result = canonical_bytes(dict(external_close_receipt_id=original['receipt_id'], lot_id=lot.lot_id)).decode()
            for record, _ in repeats:
                await session.execute("""UPDATE option_order_raw_inbox SET processing_state='APPLIED',reason=NULL,
                    result_ref=:result,applied_at=UTC_TIMESTAMP(6) WHERE receipt_id=:id""",
                    {'id': record['receipt_id'], 'result': result})
        await session.execute('UPDATE option_order_account SET account_sequence=:sequence,updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key',
                              {'sequence': account['account_sequence'], 'key': key})
        await project_ownership(session, target)
        notify_committed(session, 'orders.options.external_close', key)
        return len(planned)
