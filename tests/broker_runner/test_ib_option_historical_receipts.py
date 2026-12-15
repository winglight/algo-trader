from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionExecutionRequest, OptionLegIntent, option_from_payload
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import BrokerFactBatch, LegFeeFact, client_order_reference

from algo_trader_broker_adapter_ibkr_paper.options_orders import acknowledgement
from src.broker_adapters.options.ibkr import dispatch_recovery, options_fee_revisions, submission_evidence
from src.broker_adapters.options.ibkr.extension import IBOptionHostExtension
from src.broker_runner.options_normalization import scope_of
from tests.orders.test_options_groups_mariadb import closing, inputs


TARGET = ExecutionTarget(account_id='fixture-ib', broker='IBKR', environment='PAPER',
                         profile_id='fixture-profile', expected_generation=3)


@asynccontextmanager
async def sessions():
    yield object()


@pytest.mark.asyncio
async def test_repeat_fee_with_inferred_composite_keeps_existing_single_option_identity(monkeypatch):
    _, command = inputs(TARGET)
    original = LegFeeFact(kind='FEE', contract_id=command.order_group.legs[0].contract_id, leg_id=None,
        correlation=dict(broker_order_id='45', broker_order_session_key='IBKR_PERM_ID', client_order_ref='fixture-ref'),
        broker_execution_id='fixture-exec', revision=1, fee_cash='1.22', currency='USD', status='FINAL',
        effective_at='2026-11-19T14:30:00Z')
    alternate = original.correlation.model_copy(update={'broker_order_id': '45:92'})
    repeated = original.model_copy(update={'correlation': alternate})
    payload = original.model_dump(mode='json')
    lookup = AsyncMock(return_value=dict(payload=payload, payload_hash=digest(payload), input_hash=digest(payload),
                                        source='IB_CALLBACK', native_revision=1))
    monkeypatch.setattr(options_fee_revisions, '_row', lookup)
    source = BrokerFactBatch(kind='BATCH', facts=[dict(kind='LEG_LINK',
        contract_id=original.contract_id, correlation=alternate), repeated])
    assert (await options_fee_revisions.callback_fees(object(), TARGET, source)).facts == [original]
    with pytest.raises(OptionDomainError, match='IB_FEE_REVISION_CONFLICT'):
        await options_fee_revisions.sequence(object(), TARGET, repeated.model_copy(update={'fee_cash':'1.27'}),
            source='IB_CALLBACK', source_id='fixture-exec:1', native_revision=1)


def historical_submission(*, physical_target=TARGET, reduce_only=False):
    _, command = inputs(TARGET)
    if reduce_only:
        command, _ = closing(command, TARGET)
    group = command.order_group
    ref = client_order_reference(TARGET, group.order_group_id)
    clock = utc_string(datetime.now(timezone.utc))
    intents = tuple(OptionLegIntent(leg.leg_id, BrokerOptionBinding('ibkr_paper', 'fixture', 'paper',
        TARGET.account_id, leg.contract_id, str(100 + index), 'fixture-'+leg.leg_id, 'SMART', clock, 'test'),
        leg.side, leg.position_intent.split('_TO_')[1], leg.ratio_qty) for index, leg in enumerate(group.legs))
    request = OptionExecutionRequest(**dataclass_to_payload(scope_of(physical_target)), command_id=group.command_id,
        client_order_id=ref, plan_hash=group.plan_hash, authorization_ref=group.close_permit_id or command.payload_hash,
        quote_snapshot_ref=command.quote_snapshot_hash, valid_until=command.expires_at,
        capability_revision='fixture', groups=group.groups, order_type='LMT', signed_limit=group.signed_limit,
        tif='DAY', max_slippage='0', legs=intents)
    order = dict(account='DU00000', orderRef=ref, orderId=19, clientId=1, totalQuantity=group.groups,
                 lmtPrice=group.signed_limit, action='BUY', openClose='C' if reduce_only else 'O',
                 orderType='LMT', tif='DAY', outsideRth=False)
    contract = dict(secType='BAG', comboLegs=[dict(conId=int(leg.binding.broker_contract_id), ratio=leg.ratio,
        action=leg.side, exchange='SMART', openClose=0) for leg in intents])
    prepared = dict(source='IB_OPTION_PREPARATION_V1', request=dataclass_to_payload(request), order_ref=ref, order=order)
    observations = [dict(kind='openOrder', order=dict(order, permId=101), contract=contract,
                         state=dict(status='Submitted'), observed_at=clock)]
    receipt = dict(command_hash=command.payload_hash,
                   native=dataclass_to_payload(acknowledgement(request, SimpleNamespace(**order), observations)))
    record = dict(phase='ACKNOWLEDGED', prepared_native_hash=digest(prepared),
        prepared_native_payload=prepared, native_payload=prepared['request'],
        request_payload=command.model_dump(mode='json'), command_hash=command.payload_hash,
        receipt_payload=receipt, receipt_hash=digest(receipt))
    raw = dict(native_event_id=ref, raw_payload=canonical_bytes(dict(preparation=canonical_bytes(prepared).decode(),
        observations=observations)))
    return raw, record


@pytest.mark.asyncio
async def test_historical_generation_uses_exact_preparation_and_confirmed_parent(monkeypatch):
    raw, record = historical_submission()
    lookup = AsyncMock(return_value=record)
    monkeypatch.setattr(submission_evidence, '_row', lookup)
    current = TARGET.model_copy(update={'expected_generation': 5})
    assert await submission_evidence.original_submission_target(sessions, current, raw) == TARGET
    assert lookup.await_args.args[-1] == {'key': account_key(TARGET), 'client': raw['native_event_id']}
    retained = record['receipt_payload']
    record['receipt_payload'] = dict(retained, native=dict(retained['native'], parent_order_ref='102'))
    record['receipt_hash'] = digest(record['receipt_payload'])
    with pytest.raises(OptionDomainError, match='did not confirm the retained native parent'):
        await submission_evidence.original_submission_target(sessions, current, raw)


@pytest.mark.asyncio
@pytest.mark.parametrize('generation', [TARGET.expected_generation, TARGET.expected_generation + 1])
async def test_empty_submission_recovers_only_the_retained_native_order_link(monkeypatch, generation):
    raw, record = historical_submission()
    frame = strict_json_loads(raw['raw_payload'])
    frame['observations'] = []
    current = TARGET.model_copy(update={'expected_generation': generation})
    raw.update(source='IB_OPTION_SUBMISSION', receipt_id='fixture-raw', raw_payload=canonical_bytes(frame),
               observed_target=current.model_dump(mode='json'))
    monkeypatch.setattr(submission_evidence, '_row', AsyncMock(return_value=record))
    normalize = AsyncMock()
    journal = SimpleNamespace(sessions=sessions, normalize=normalize)

    extension = IBOptionHostExtension()
    assert await extension.process_source(journal, current, raw) is True
    _, identity, fact = normalize.await_args.args
    assert identity == raw['receipt_id']
    assert fact.kind == 'LINK' and fact.correlation.broker_order_id == '101'
    assert fact.correlation.client_order_ref == raw['native_event_id']

    normalize.reset_mock()
    record['prepared_native_hash'] = '0' * 64
    with pytest.raises(OptionDomainError, match='differs from its acknowledged native preparation'):
        await extension.process_source(journal, current, raw)
    normalize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('observed_after_another_reconnect', [False, True])
async def test_empty_rebound_close_replays_to_original_order(monkeypatch, observed_after_another_reconnect):
    physical = TARGET.model_copy(update={'expected_generation': TARGET.expected_generation + 1})
    observed = physical.model_copy(update={
        'expected_generation': physical.expected_generation + int(observed_after_another_reconnect),
    })
    raw, record = historical_submission(physical_target=physical, reduce_only=True)
    monkeypatch.setattr(submission_evidence, '_row', AsyncMock(return_value=record))
    assert await submission_evidence.original_submission_target(sessions, observed, raw) == physical

    frame = strict_json_loads(raw['raw_payload'])
    frame['observations'] = []
    raw.update(source='IB_OPTION_SUBMISSION', receipt_id='fixture-rebound-close', raw_payload=canonical_bytes(frame),
               observed_target=observed.model_dump(mode='json'))
    journal = SimpleNamespace(sessions=sessions, normalize=AsyncMock())
    assert await IBOptionHostExtension().process_source(journal, observed, raw) is True
    destination, identity, fact = journal.normalize.await_args.args
    assert destination == TARGET and identity == raw['receipt_id']
    assert fact.kind == 'LINK' and fact.correlation.broker_order_id == '101'
    assert fact.correlation.client_order_ref == raw['native_event_id']


@pytest.mark.asyncio
@pytest.mark.parametrize('reduce_only, changes', [
    (False, {'expected_generation': TARGET.expected_generation + 1}),
    (True, {'expected_generation': TARGET.expected_generation - 1}),
    (True, {'expected_generation': TARGET.expected_generation + 1, 'profile_id':'other-profile'}),
])
async def test_empty_submission_rejects_unauthorized_native_connection(monkeypatch, reduce_only, changes):
    physical = TARGET.model_copy(update=changes)
    observed = TARGET.model_copy(update={'expected_generation': TARGET.expected_generation + 2})
    raw, record = historical_submission(physical_target=physical, reduce_only=reduce_only)
    frame = strict_json_loads(raw['raw_payload'])
    frame['observations'] = []
    raw.update(source='IB_OPTION_SUBMISSION', receipt_id='fixture-rebound-rejected', raw_payload=canonical_bytes(frame),
               observed_target=observed.model_dump(mode='json'))
    monkeypatch.setattr(submission_evidence, '_row', AsyncMock(return_value=record))
    journal = SimpleNamespace(sessions=sessions, normalize=AsyncMock())

    with pytest.raises(OptionDomainError, match='DISPATCH_EVIDENCE_INVALID'):
        await IBOptionHostExtension().process_source(journal, observed, raw)

    journal.normalize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('callback_generation', [TARGET.expected_generation, TARGET.expected_generation + 1])
async def test_receipt_recovers_exact_filled_bag_from_retained_callbacks(callback_generation):
    raw, _ = historical_submission()
    event = strict_json_loads(raw['raw_payload'])
    prepared = strict_json_loads(event['preparation'])
    native = option_from_payload(OptionExecutionRequest, prepared['request'])
    observation = event['observations'][0]
    order = dict(observation['order'], whatIf=False, modelCode='')
    prepared.update(client_id=order['clientId'], order_id=order['orderId'], native_account_ref=order['account'])
    stamp = observation['observed_at']
    parent = dict(kind='orderStatus', order=order, state={'status': 'Filled'}, observed_at=stamp,
                  contract=dict(observation['contract'], currency='USD'))
    fills = [dict(kind='execDetails', execution=dict(acctNumber=order['account'], permId=order['permId'],
        clientId=order['clientId'], orderId=order['orderId'], orderRef=native.client_order_id, modelCode='',
        side='BOT' if leg.side == 'BUY' else 'SLD', pendingPriceRevision=False, execId=f'0001.0000.{index:02x}.01',
        shares=str(native.groups * leg.ratio), price='1', time=stamp), contract=dict(secType='OPT',
            conId=int(leg.binding.broker_contract_id), localSymbol=leg.binding.local_symbol))
        for index, leg in enumerate(native.legs, 1)]

    current = TARGET.model_copy(update={'expected_generation': TARGET.expected_generation + 1})
    observed = TARGET.model_copy(update={'expected_generation': callback_generation})

    def row(frame, scope=observed):
        wire = canonical_bytes(dict(frame, native_account_ref=order['account']))
        return dict(raw_payload=wire, raw_hash=sha256(wire).hexdigest(), observed_target=scope.model_dump(mode='json'))

    rows = [row(parent), *(row(fill) for fill in fills)]

    @asynccontextmanager
    async def journal():
        yield SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(mappings=lambda:
              SimpleNamespace(all=lambda: rows))))

    receipt = await IBOptionHostExtension().retained_dispatch_order(journal, current, native, prepared,
                                                                  datetime.now(timezone.utc))
    assert receipt.status == 'FILLED' and receipt.filled_groups == native.groups
    assert receipt.parent_order_ref == str(order['permId'])
    rows.pop()
    wrong_profile = observed.model_copy(update={'profile_id': 'other-profile'})
    future = observed.model_copy(update={'expected_generation': current.expected_generation + 1})
    rows.extend([row(fills[-1], wrong_profile), row(fills[-1], future)])
    assert await dispatch_recovery.retained_order(journal, current, native, prepared, datetime.now(timezone.utc)) is None
