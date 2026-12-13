"""Replay historical externally attributed closes using their retained receipts."""

from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path

from sqlalchemy.exc import ProgrammingError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.execution_identity import option_execution_key
from ati_shared_sdk.common.options.order_events import BROKER_FACT
from ati_shared_sdk.common.options.research_evidence import ExternalOptionClose

from .options_ownership import payload, project_ownership, rows
from .options_store import row


SOURCE = 'IB_OPTION_CALLBACK'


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
