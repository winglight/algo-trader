"""Recovery facts remain distinct from broker cancellation/fill receipts."""
import asyncio
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock

import pytest
import httpx
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionExecutionRequest, OptionLegIntent, OptionLegOrderState, OptionOrderState
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.order_events import client_order_reference
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.option_dispatch import (
    OptionDispatchNoEffect, OptionRunnerDispatchClient, native_no_effect_snapshot_hash,
)
from src.broker_adapters.options.no_effect import NativeNoEffectProof, validate_no_effect
from src.broker_runner.option_dispatch import GuardedOptionDispatch, OptionDispatchRepository
from src.broker_runner.options_context import RunnerOptionContext
from tests.orders.test_options_groups_mariadb import inputs, closing, rehash


def fixture(target=None, *, opening_only=False):
    target = target or ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER', profile_id='fixture', expected_generation=1)
    spec, opening = inputs(target)
    command = opening if opening_only else closing(opening, target)[0]
    now = datetime.now(timezone.utc)
    wire = command.model_dump(mode='json'); wire['expires_at'] = utc_string(now-timedelta(minutes=30))
    command = rehash(wire); group = command.order_group
    native = OptionExecutionRequest(**asdict(market_scope(target)), command_id=group.command_id,
        client_order_id=client_order_reference(target, group.order_group_id), plan_hash=group.plan_hash,
        authorization_ref=group.close_permit_id or 'synthetic-opening-authority', quote_snapshot_ref=command.quote_snapshot_hash,
        valid_until=command.expires_at, capability_revision='synthetic', groups=group.groups, order_type='LMT',
        signed_limit=group.signed_limit, tif='DAY', max_slippage='0', legs=tuple(OptionLegIntent(l.leg_id,
            BrokerOptionBinding(adapter_id='ibkr_paper', adapter_version='fixture', environment=target.environment.lower(), account_scope=target.account_id,
                canonical_id=l.contract_id, broker_contract_id=b.provider_contract_id, local_symbol=b.local_symbol,
                exchange=b.exchange, qualified_at=b.qualified_at, metadata_version='fixture'),
            l.side, l.position_intent.split('_TO_')[1], l.ratio_qty) for l,b in zip(group.legs,command.bindings)))
    prepared = dict(client_id=40, order_id=1234, native_account_ref='DU_SYNTHETIC')
    current = target.model_copy(update={'expected_generation':2})
    at = lambda seconds: utc_string(now-timedelta(seconds=seconds))
    page = lambda source:dict(source=source, account='DU_SYNTHETIC', started_at=at(5), completed_at=at(1))
    snapshot = dict(source='IB_ACCOUNT_SNAPSHOT', native_scope=asdict(market_scope(current)), native_client_id=40,
        native_connected_at=at(60), orders=dict(page('IB_ALL_OPEN_ORDERS'),orders=[]),
        completed_orders=dict(page('IB_COMPLETED_ORDERS'),orders=[dict(order_id=0,
            contract=dict(secType='BAG'), order=dict(permId=99, account='DU_SYNTHETIC', orderRef='synthetic-earlier', whatIf=False))]),
        executions=dict(page('IB_EXECUTIONS'),executions=[dict(contract=dict(secType='OPT'),execution=dict(
            permId=99,acctNumber='DU_SYNTHETIC',clientId=40,orderId=10,orderRef='synthetic-earlier',time=at(3600)))]))
    raw = json.dumps(snapshot,sort_keys=True,separators=(',',':'))
    proof = NativeNoEffectProof(source='BROKER_RETIRED_CONNECTION_ABSENCE_V1',command_hash=command.payload_hash,
        native_request_hash=digest(dataclass_to_payload(native)),native_preparation_hash=digest(prepared),observed_at=utc_string(now),
        evidence=dict(snapshot_raw=raw,snapshot_ref=sha256(raw.encode()).hexdigest(),current_context=current.model_dump(mode='json')))
    record=dict(phase='UNKNOWN',command_hash=command.payload_hash,request_payload=canonical_bytes(command.model_dump(mode='json')).decode(),
        native_payload=canonical_bytes(dataclass_to_payload(native)).decode(),prepared_native_payload=canonical_bytes(prepared).decode(),
        prepared_native_hash=digest(prepared),created_at=(now-timedelta(minutes=31)).replace(tzinfo=None),
        no_effect_proof=canonical_bytes(proof.model_dump(mode='json')).decode(),no_effect_hash=digest(proof.model_dump(mode='json')))
    return command,native,proof,record,snapshot


def replace_snapshot(proof,record,snapshot):
    raw=json.dumps(snapshot,sort_keys=True,separators=(',',':'))
    proof=proof.model_copy(update={'evidence':dict(proof.evidence,snapshot_raw=raw,snapshot_ref=sha256(raw.encode()).hexdigest())})
    return dict(record,no_effect_proof=canonical_bytes(proof.model_dump(mode='json')).decode(),no_effect_hash=digest(proof.model_dump(mode='json')))


def test_retired_same_account_absence_has_native_window_witness_and_no_synthetic_fill_or_cancel():
    command,_,proof,record,_=fixture()
    assert validate_no_effect(record,command)==proof
    assert 'fill' not in type(proof).model_fields and 'status' not in type(proof).model_fields


@pytest.mark.asyncio
async def test_runner_returns_attestation_only_for_a_validated_no_effect_snapshot():
    command, _, _, record, _ = fixture()
    repository = OptionDispatchRepository(None)
    repository.recorded = AsyncMock(return_value={**record, 'receipt_payload': None})

    async def respond(request):
        assert request.url.path == '/broker/options/v1/orders/receipt'
        assert request.headers['Authorization'] == 'Bearer test-orders-service'
        with pytest.raises(OptionDispatchNoEffect) as retained:
            await repository.receipt(command)
        error = retained.value
        return httpx.Response(error.status, json=error.response('test-correlation'))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url='http://runner') as http:
        client = OptionRunnerDispatchClient('http://runner', service_token='test-orders-service', client=http)
        with pytest.raises(OptionDispatchNoEffect, match='OPTION_DISPATCH_NOT_STARTED') as received:
            await client.submit(command, recover=True)
        assert received.value.snapshot_hash == native_no_effect_snapshot_hash(record)

    repository.recorded.return_value['no_effect_hash'] = '0' * 64
    with pytest.raises(OptionDomainError, match='NATIVE_NO_EFFECT_INVALID'):
        await repository.receipt(command)


@pytest.mark.asyncio
@pytest.mark.parametrize('matched', [True,False])
async def test_unknown_dispatch_recovers_retained_callback_only(monkeypatch, matched):
    original = ExecutionTarget(account_id='synthetic',broker='IBKR',environment='LIVE',profile_id='fixture',expected_generation=8)
    command,native,_,record,_ = fixture(original,opening_only=True)
    active = N(bind_option_account=Mock())
    context = RunnerOptionContext(N(),profile_service=None,active_adapter=None,active_profile=None,selected_profile=None,switch_guard=None)
    context.current_target = AsyncMock(return_value=original)
    context.current_account = AsyncMock(return_value=(active,N(native_account_ref='verified')))
    repository = N(receipt=AsyncMock(side_effect=OptionDomainError('OPTION_DISPATCH_UNKNOWN','Pending native reply')),
        recorded=AsyncMock(return_value={**record,'client_order_id':native.client_order_id}),
        native_request=AsyncMock(return_value=native),recovered=AsyncMock(side_effect=lambda _, receipt:receipt),
        no_effect=AsyncMock(),sessions=None)
    legs=tuple(OptionLegOrderState(leg.leg_id,leg.binding.canonical_id,'synthetic-parent',0,native.groups*leg.ratio) for leg in native.legs)
    order=OptionOrderState(native.command_id,native.client_order_id,'synthetic-parent','REJECTED',native.groups,0,native.groups,
                           legs,False,utc_string(datetime.now(timezone.utc)),rejection_reason='Synthetic broker reason')
    observe = AsyncMock()
    retained = AsyncMock(return_value=order if matched else None)
    monkeypatch.setattr('src.broker_adapters.options.state_extension',lambda _:N(observe_dispatch=observe, retained_dispatch_order=retained))
    dispatch = GuardedOptionDispatch(repository,context)
    if matched:
        assert (await dispatch.recover(command)).check(command)==order
    else:
        with pytest.raises(OptionDomainError,match='OPTION_DISPATCH_UNKNOWN'):
            await dispatch.recover(command)
        repository.recovered.assert_not_awaited()
    retained.assert_awaited_once()
    observe.assert_not_awaited()
    repository.no_effect.assert_not_awaited()


@pytest.mark.parametrize('case',['missing_history','empty_witness','missing_end','old_source','other_account','same_generation',
    'other_client','matching_order','matching_execution','unidentified_economics','witness_after_request','bad_hash'])
def test_incomplete_or_ambiguous_native_evidence_cannot_clear_unknown(case):
    command,native,proof,record,snapshot=fixture()
    if case=='missing_history':snapshot['completed_orders']=None
    if case=='empty_witness':snapshot['completed_orders']['orders']=[]
    if case=='missing_end':del snapshot['executions']['completed_at']
    if case=='old_source':snapshot['orders']['started_at']='2000-01-01T00:00:00Z'
    if case=='other_account':snapshot['orders']['account']='OTHER'
    if case=='same_generation':proof=proof.model_copy(update={'evidence':dict(proof.evidence,current_context=command.order_group.execution_target.model_dump(mode='json'))})
    if case=='other_client':snapshot['native_client_id']=41
    if case=='matching_order':snapshot['orders']['orders']=[dict(order_id=1234,order=dict(orderRef=native.client_order_id,clientId=40))]
    if case=='matching_execution':snapshot['executions']['executions'].append(dict(execution=dict(orderRef=native.client_order_id)))
    if case=='unidentified_economics':snapshot['orders']['orders']=[dict(order_id=20,order=dict(orderRef='',clientId=40),contract=dict(secType='BAG',comboLegs=[dict(conId=x.binding.broker_contract_id) for x in native.legs]))]
    if case=='witness_after_request':snapshot['executions']['executions'][0]['execution']['time']=proof.observed_at
    changed=replace_snapshot(proof,record,snapshot)
    if case=='bad_hash':changed['no_effect_hash']='0'*64
    with pytest.raises((OptionDomainError,KeyError,TypeError)):
        validate_no_effect(changed,command)


def test_gate_proof_requires_false_consumption_and_exact_original_native_request():
    command,_,proof,record,_=fixture()
    gate=proof.model_copy(update={'source':'RUNNER_UNCONSUMED_GATE_V1','evidence':{'gate_consumed':False}})
    current=dict(record,no_effect_proof=canonical_bytes(gate.model_dump(mode='json')).decode(),no_effect_hash=digest(gate.model_dump(mode='json')))
    assert validate_no_effect(current,command)==gate
    gate=gate.model_copy(update={'evidence':{'gate_consumed':True}})
    current.update(no_effect_proof=canonical_bytes(gate.model_dump(mode='json')).decode(),no_effect_hash=digest(gate.model_dump(mode='json')))
    with pytest.raises(OptionDomainError,match='NATIVE_NO_EFFECT_INVALID'):validate_no_effect(current,command)


@pytest.mark.asyncio
@pytest.mark.parametrize('completed_status,expected_status,reason', [
    ('Cancelled', 'CANCELED', None),
    ('Rejected by System:\nInsufficient funds.<br>Initial margin required.', 'CANCELED',
     'Insufficient funds. Initial margin required.'),
])
async def test_native_reobservation_restores_original_parent_instead_of_absence_or_resubmission(
    completed_status, expected_status, reason,
):
    from src.broker_adapters.options.ibkr.dispatch_recovery import observe
    command,native,proof,record,snapshot=fixture()
    prepared=json.loads(record['prepared_native_payload'])
    parent=dict(order_id=prepared['order_id'], received_at=proof.observed_at,
        state=dict(status='Cancelled', completedStatus=completed_status),
        contract=dict(secType='BAG',currency='USD',comboLegs=[dict(conId=leg.binding.broker_contract_id,
            ratio=leg.ratio,action=leg.side,openClose=0) for leg in native.legs]),
        order=dict(orderId=prepared['order_id'],clientId=40,permId=12345,account='DU_SYNTHETIC',
            orderRef=native.client_order_id,whatIf=False,modelCode='',action='BUY',totalQuantity=native.groups,
            lmtPrice=native.signed_limit,orderType='LMT',tif='DAY',outsideRth=False,openClose='C',
            native_unset_integer=2**63-1))
    snapshot['completed_orders']['orders'].append(parent)
    raw=json.dumps(snapshot).encode()
    scope=market_scope(command.order_group.execution_target.model_copy(update={'expected_generation':2}))
    async def read(requested, *, retain_lifecycle):
        assert requested==scope
        ref=await retain_lifecycle(raw)
        return N(scope=scope,source_checkpoint=ref)
    adapter=N(option_account_state=read)
    archived=[]
    async def retain(value):
        archived.append(value)
        return sha256(value).hexdigest()
    result=await observe(adapter,scope,native,prepared,retain)
    restored=result['order']
    assert restored.client_order_id==native.client_order_id and restored.parent_order_ref=='12345'
    assert restored.status==expected_status and restored.filled_groups==0
    assert restored.rejection_reason==reason
    assert archived==[raw]


@pytest.mark.asyncio
@pytest.mark.parametrize('consumed',[False,True])
async def test_context_fences_queued_worker_before_certifying_no_send_and_never_certifies_a_consumed_gate(consumed):
    command,native,_,_,_=fixture();target=command.order_group.execution_target
    scope=RunnerOptionContext.scope(target);captured=[];sent=[]
    async def submit(request,gate):
        captured.append(gate)
        await gate.prepare()
        if consumed:
            gate.consume();sent.append(request)
        raise RuntimeError('Synthetic native boundary failure')
    active=N(submission_gate_version=1,bind_option_account=Mock(),submit_option_order_guarded=submit)
    context=object.__new__(RunnerOptionContext)
    context._bound=(object(),target,'DU_SYNTHETIC');context._nonce='nonce'
    context.active_adapter=lambda:active;context.active_profile=lambda:target.profile_id
    verified=object();context.current_account=AsyncMock(return_value=(active,verified))
    proof=AsyncMock()
    with pytest.raises(RuntimeError,match='Synthetic'):
        await context.guarded_option_order(scope,native,authorize=AsyncMock(),check_authority=Mock(),on_unconsumed=proof)
    if consumed:proof.assert_not_awaited();assert sent==[native]
    else:
        proof.assert_awaited_once()
        with pytest.raises(Exception):captured[0].consume()
        assert not sent
