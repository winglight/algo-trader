from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionExecutionRequest, OptionLegIntent
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import BrokerFactBatch, LegFeeFact, client_order_reference

from algo_trader_broker_adapter_ibkr_paper.options_orders import acknowledgement
from src.broker_adapters.options.ibkr import options_fee_revisions, submission_evidence
from src.broker_runner.options_normalization import scope_of
from tests.orders.test_options_groups_mariadb import inputs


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


def historical_submission():
    _, command = inputs(TARGET)
    group = command.order_group
    ref = client_order_reference(TARGET, group.order_group_id)
    clock = utc_string(datetime.now(timezone.utc))
    intents = tuple(OptionLegIntent(leg.leg_id, BrokerOptionBinding('ibkr_paper', 'fixture', 'paper',
        TARGET.account_id, leg.contract_id, str(100 + index), 'fixture-'+leg.leg_id, 'SMART', clock, 'test'),
        leg.side, 'OPEN', leg.ratio_qty) for index, leg in enumerate(group.legs))
    request = OptionExecutionRequest(**dataclass_to_payload(scope_of(TARGET)), command_id=group.command_id,
        client_order_id=ref, plan_hash=group.plan_hash, authorization_ref=command.payload_hash,
        quote_snapshot_ref=command.quote_snapshot_hash, valid_until=command.expires_at,
        capability_revision='fixture', groups=group.groups, order_type='LMT', signed_limit=group.signed_limit,
        tif='DAY', max_slippage='0', legs=intents)
    order = dict(account='DU00000', orderRef=ref, orderId=19, clientId=1, totalQuantity=group.groups,
                 lmtPrice=group.signed_limit, action='BUY', openClose='O', orderType='LMT', tif='DAY', outsideRth=False)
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
