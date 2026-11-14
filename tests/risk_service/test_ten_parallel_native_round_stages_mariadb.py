"""Ten staged synthetic pipelines, not ten broker trades or one persisted plan.

Local/Risk/Runner entry uses the existing AdmissionDB fixture (independent
budgets, same account). Exit/fees use one isolated MariaDB and that same account.
The explicit boundary maps each entry round to a separate existing exit fixture;
it does not relabel an entry authorization, source clock or economic contract.
"""
import asyncio
from contextlib import asynccontextmanager, ExitStack
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
import json
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest
from algo_trader_broker_sdk.options import OptionLegOrderState, OptionOrderState
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence
from ati_shared_sdk.common.options.canonical import digest
from src.broker_runner.option_dispatch import GuardedOptionDispatch
from tests.risk_service import test_paper_native_prepare_chain as entry
from tests.risk_service import test_native_option_round_exit_commissions_mariadb as exit_round

CASE = ContextVar('synthetic_round_case')


async def prepare_claim_send(index, trace, barrier):
    h = await entry.harness('fees_none')
    h.spec = h.spec.model_copy(update={'basket_id': h.spec.basket_id + '-ten-' + str(index)})
    preview = h.runner.preview_option_order
    async def priced(request):
        assert all(l.position_effect == 'OPEN' for l in request.legs)
        await barrier.wait()  # All ten independent prices must arrive together.
        value = await preview(request)
        trace['stages'].append('OPEN_PRICE_REVIEW')
        return value
    h.runner.preview_option_order = priced
    receipt, local, intake = await entry.start_and_advance(h.service, h.spec, h.moment[0])
    assert receipt['state'] == 'PREPARED' and local['state'] == 'OPEN_ACCEPTED'
    command = intake.await_args.args[0]
    trace['entry_group'] = command.order_group.order_group_id
    trace['entry_command'] = command.order_group.command_id
    trace['entry_round'] = command.order_group.round_id
    trace['stages'].append('ENTRY_PREPARED')
    async def owned(query):
        body = dict(query=query.model_dump(mode='json'), ownership=h.account.snapshot.return_value.ownership.model_dump(mode='json'),
            financial_sequence=1, raw_sequence=1, groups=[], lots=[])
        return ProtectionOrdersEvidence(**body, checkpoint=digest(body))
    h.orders.protection_snapshot = owned
    assert (await h.guardian.entry_authority(command, expected_version=1))['status'] == 'COMMITTED'
    trace['stages'].append('CLAIM_COMMITTED')
    caps = await h.market.capabilities(entry.TARGET)
    resolved = {r.binding.broker_contract_id: r for r in h.market.native}
    async def resolve(*args): return resolved[args[2]]
    saved = {}
    async def existing(c): return saved.get(c.payload_hash)
    async def finish(c, receipt=None):
        if receipt is not None: saved[c.payload_hash] = receipt
    repository = N(receipt=existing, begin=AsyncMock(), finish=finish)
    active = N(adapter_id='ibkr_paper', bind_option_account=Mock(), option_capabilities=AsyncMock(return_value=caps))
    async def native(scope, request, *, authorize, check_authority, **kwargs):
        await authorize()
        check_authority()
        assert all(l.position_effect == 'OPEN' for l in request.legs)
        trace['open_sends'] += 1
        trace['stages'].append('MOCK_NATIVE_OPEN_ACK')
        return OptionOrderState(request.command_id, request.client_order_id, 'synthetic-open-'+str(index),
            'ACKNOWLEDGED', request.groups, 0, request.groups,
            tuple(OptionLegOrderState(l.leg_id,l.binding.canonical_id,'synthetic-open-'+str(index),0,
                request.groups*l.ratio) for l in request.legs), False, utc_string(h.moment[0]))
    context = N(current_account=AsyncMock(return_value=(active, object())),
        normalizer=N(_resolve=resolve), guarded_option_order=native)
    dispatch = GuardedOptionDispatch(repository, context,
        orders=N(authorize_option=h.guardian.entry_authority))
    first = await dispatch.submit(command)
    assert await dispatch.submit(command) == first and trace['open_sends'] == 1
    details = await h.protection.get(command.order_group.protection_session_id, entry.TARGET)
    policy = details.entry_authorization.risk_evidence.policy
    assert policy.opening_fee_cash is None and policy.closing_fee_cash is None
    assert policy.paper_model is None and len(h.runner.previews) == 1
    assert next(iter(h.db.limits.values()))['max_open_risk_cash'] == 500
    trace['entry_policy'] = policy.method


@pytest.mark.asyncio
async def test_ten_unique_prepare_claim_final_send_paths_run_in_parallel_without_fee_invention():
    traces = [dict(case=i, stages=[], open_sends=0) for i in range(10)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = entry.NOW + entry.timedelta(seconds=6)
            return value if tz else value.replace(tzinfo=None)
    with patch('src.risk_service.options_entry_service.datetime', Clock), patch('src.broker_runner.option_dispatch.datetime', Clock):
        await asyncio.wait_for(asyncio.gather(*(prepare_claim_send(i,t,barrier)
            for barrier in [asyncio.Barrier(10)] for i,t in enumerate(traces))), 20)
    assert len({t['entry_group'] for t in traces}) == len({t['entry_command'] for t in traces}) == 10


@pytest.mark.asyncio
@pytest.mark.integration
async def test_ten_same_account_staged_rounds_reach_stop_or_tp_broker_fees_and_flat():
    traces = [dict(case=i, stages=[], open_sends=0, close_sends=0) for i in range(10)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = entry.NOW + entry.timedelta(seconds=6)
            return value if tz else value.replace(tzinfo=None)
    with patch('src.risk_service.options_entry_service.datetime', Clock), patch('src.broker_runner.option_dispatch.datetime', Clock):
        barrier = asyncio.Barrier(10)
        await asyncio.wait_for(asyncio.gather(*(prepare_claim_send(i,t,barrier) for i,t in enumerate(traces))), 20)
    original = {name:getattr(exit_round,name) for name in ('database','inputs','execution',
        'evaluate_protection','build_close_authorization','OptionDispatchReceipt','OptionNativeInterpretation','project_round_cashflows','OptionGroupService')}
    async with original['database'](target_override=entry.TARGET) as shared:
        @asynccontextmanager
        async def database(**kwargs): yield shared
        service, native_runners = [], {}
        async def send(command, **kwargs):
            return await native_runners[CASE.get()].submit_option_group(command, **kwargs)
        def group_service(repository, **kwargs):
            native_runners[CASE.get()] = kwargs['runner']
            if not service:
                service.append(original['OptionGroupService'](repository,guard=kwargs['guard'],risk=kwargs['risk'],
                    runner=N(submit_option_group=send)))
            return service[0]  # One production account dispatch lock, as in runtime.
        def inputs(target, *, suffix):
            spec, command = original['inputs'](target,suffix=suffix+'-ten-'+str(CASE.get()))
            trace=traces[CASE.get()]
            trace.update(exit_group=command.order_group.order_group_id, exit_round=command.order_group.round_id,
                phase_boundary='SEPARATE_EXIT_FIXTURE_SAME_SYNTHETIC_ACCOUNT_NOT_ENTRY_AUTHORITY_REUSE')
            trace['stages'].append('MARIADB_ROUND_OPEN_FILLS')
            return spec, command
        def execution(command,index):
            return original['execution'](command,index,
                fill_id=command.order_group.order_group_id+'-'+command.order_group.legs[index].leg_id)
        def evaluate(details,*args,**kwargs):
            details.active_close_intent_id += '-ten-'+str(CASE.get())
            result=original['evaluate_protection'](details,*args,**kwargs)
            traces[CASE.get()]['stages'].append(result[0].reason)
            return result
        def authorize(details,**kwargs):
            for key in ('group_id','command_id','permit_id'):kwargs[key]+='-ten-'+str(CASE.get())
            result=original['build_close_authorization'](details,**kwargs)
            traces[CASE.get()]['close_group']=result.command.order_group.order_group_id
            traces[CASE.get()]['close_command']=result.command.order_group.command_id
            return result
        def receipt(**kwargs):
            trace=traces[CASE.get()];trace['close_sends']+=1;trace['stages'].append('MOCK_NATIVE_CLOSE_ACK')
            native=kwargs['native'];suffix='-ten-'+str(CASE.get())
            native['parent_order_ref']+=suffix
            for leg in native['legs']:leg['broker_order_ref']+=suffix
            return original['OptionDispatchReceipt'](**kwargs)
        def interpreted(*args,**kwargs):
            value=original['OptionNativeInterpretation'](*args,**kwargs);suffix='-ten-'+str(CASE.get())
            traces[CASE.get()]['stages'].append('BROKER_COMMISSION_REPORT')
            return replace(value,order_id=value.order_id+suffix,session_key=value.session_key+suffix,
                legs=tuple(replace(l,order_id=l.order_id+suffix) for l in value.legs),
                fees=tuple(replace(f,order_id=f.order_id+suffix) for f in value.fees))
        def project(evidence):
            result=original['project_round_cashflows'](evidence);trace=traces[CASE.get()]
            assert result.quantities_agree and not any(result.quantities.values())
            if result.fees_cash is None:
                assert result.net_cashflow is None;trace['stages'].append('FLAT_FEES_UNKNOWN_NET_NONE')
            else:
                trace.update(fee_cash=str(result.fees_cash),net_cash=str(result.net_cashflow),flat=True)
                trace['stages'].append('FLAT_BROKER_FEES_NET')
            return result
        async def run(index):
            token=CASE.set(index)
            try:
                await exit_round.test_native_fills_trigger_one_close_and_late_broker_fees_complete_net_pnl(
                    'STOP' if index<5 else 'TAKE_PROFIT','1.4' if index<5 else '2.5','-180' if index<5 else '40')
            finally:CASE.reset(token)
        with ExitStack() as stack:
            for name,value in dict(database=database,inputs=inputs,execution=execution,evaluate_protection=evaluate,
                build_close_authorization=authorize,OptionDispatchReceipt=receipt,
                OptionNativeInterpretation=interpreted,project_round_cashflows=project,OptionGroupService=group_service).items():
                stack.enter_context(patch.object(exit_round,name,value))
            results=await asyncio.gather(*(run(i) for i in range(10)),return_exceptions=True)
        print('TEN_STAGED_SYNTHETIC_ROUNDS '+json.dumps(traces,sort_keys=True))
        assert not [str(r) for r in results if isinstance(r,BaseException)]
    assert len({t['entry_group'] for t in traces}) == len({t['exit_group'] for t in traces}) == len({t['close_group'] for t in traces}) == 10
    assert len({t['entry_command'] for t in traces}) == len({t['close_command'] for t in traces}) == 10
    assert all(t['open_sends']==t['close_sends']==1 and t['flat'] and t['fee_cash']=='5.2' for t in traces)
    assert sum('STOP' in t['stages'] for t in traces)==sum('TAKE_PROFIT' in t['stages'] for t in traces)==5
