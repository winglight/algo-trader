from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec, Quote
from src.options_service import preflight


@pytest.fixture
def case(monkeypatch):
    raw = json.loads((Path(__file__).parents[1] / 'orders/fixtures/options-journal.json').read_text())['spec']
    spec = OptionExecutionSpec.model_validate(raw)
    clock = [datetime(2026, 10, 5, 14, tzinfo=timezone.utc)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    monkeypatch.setattr(preflight, 'datetime', Clock)
    basket = dict(basket_id=spec.basket_id, resource_version=1, status='DRAFT', draft=None, plan=None,
        origin=dict(selection=dict(selection_id='selection', strategy_id='strategy', strategy_version=1,
            structure='CALL_DEBIT_VERTICAL', legs=raw['legs'])))
    future = utc_string(clock[0] + timedelta(seconds=30))
    snapshot = N(quotes=[Quote(contract_id=leg.contract.contract_id, bid='1', ask='1.1', bid_size=10, ask_size=10,
        as_of=utc_string(clock[0]), received_at=utc_string(clock[0]), provider=spec.execution_target.broker,
        feed='OPRA', quality='EXECUTABLE', delta=None, gamma=None, vega_per_vol_point=None, theta_per_day=None,
        iv_decimal=None, greeks_source=None, greeks_as_of=None, oi=None, oi_date=None) for leg in spec.legs],
        executable=True, quality_reasons=[], observed_at=utc_string(clock[0]),
        expires_at=utc_string(clock[0]+timedelta(seconds=3)), feed='OPRA', snapshot_hash='a'*64)
    calendar = N(reason_codes=[], expires_at=future, entry_deadline='2026-10-05T19:30:00Z',
        due_at='2026-10-05T19:45:00Z', calendar=dict(sessions=[dict(
            session_open_at='2026-10-05T13:30:00Z', session_close_at='2026-10-05T20:00:00Z')]))
    market = N(snapshot=AsyncMock(return_value=snapshot), calendar=AsyncMock(return_value=calendar),
        underlying_snapshot=AsyncMock(return_value=N(model_dump=lambda **kwargs:dict(underlying='SPY',
            bid='700', ask='700.1', as_of='2026-10-05T13:00:00Z', display_only=True))))
    limits = N(context=spec.execution_target, configured=True, resource_version=1, as_of=utc_string(clock[0]))
    service = N(repository=N(read=AsyncMock(side_effect=lambda *args:deepcopy(basket))),
        new_entry_enabled=True, guard=N(current=AsyncMock(return_value=spec.execution_target), guard=AsyncMock()),
        risk=N(account_limits=AsyncMock(return_value=limits), evaluate=AsyncMock(), prepare=AsyncMock()),
        proposals=N(market=market, feed='OPRA'))
    caps = dict(execution_target=spec.execution_target.model_dump(mode='json'), feed='OPRA',
        account=dict(state='CURRENT', expires_at=future), adapter=dict(state='CURRENT', expires_at=future),
        structures=[dict(structure='CALL_DEBIT_VERTICAL', route='NATIVE', reason_codes=[])])
    monkeypatch.setattr(preflight, 'account_capabilities', AsyncMock(return_value=caps))
    monkeypatch.setattr(preflight, 'execution_bindings', AsyncMock(return_value=(spec.bindings, N())))
    from ati_shared_sdk.common.options.admission_activation import AccountAdmissionState
    service.risk.account_readiness = AsyncMock(return_value=AccountAdmissionState(context=spec.execution_target,
        retained_context=spec.execution_target,reason_codes=[],policy_id='policy',policy_expires_at=future,as_of=utc_string(clock[0])))
    return service, basket, spec, clock, snapshot, calendar


@pytest.mark.asyncio
async def test_accepted_selection_checks_native_inputs_without_execution_authority(case):
    service, basket, spec, *_ = case
    before = deepcopy(basket)
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    assert result['reason_codes'] == ['GREEKS_MISSING', 'PLAN_CONFIRMATION_REQUIRED', 'PLAN_DRAFT_REQUIRED']
    assert result['checks']['market']['quote_basis'] == 'EXECUTABLE'
    assert result['execution_authority'] is False
    assert result['content_hash'] == digest({k:v for k,v in result.items() if k != 'content_hash'})
    assert basket == before
    assert all(all(value is None for value in quote['greeks'].values())
        for quote in result['checks']['market']['quotes'])
    service.risk.evaluate.assert_not_awaited()
    service.risk.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_mcp_preflight_retains_observed_greek_values_and_original_clock(case):
    service, _, spec, _, snapshot, _ = case
    observed = '2026-10-05T13:59:59Z'
    snapshot.quotes = [q.model_copy(update=dict(delta='0.41', gamma='0.02',
        greeks_source='PROVIDER_MODEL', greeks_as_of=observed)) for q in snapshot.quotes]
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    assert all(q['greeks']['delta']=='0.41' and q['greeks']['gamma']=='0.02'
        and q['greeks']['greeks_source']=='PROVIDER_MODEL' and q['greeks']['greeks_as_of']==observed
        and q['greeks']['vega_per_vol_point'] is None for q in result['checks']['market']['quotes'])
    assert result['execution_authority'] is False
    service.risk.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_preflight_uses_saved_draft_quote_limits_and_keeps_original_clock(case):
    service,basket,spec,clock,snapshot,_=case
    saved=spec.model_dump(mode='json')
    saved['entry_policy'].update(max_quote_age_ms=5000,max_leg_skew_ms=5000)
    basket['draft']={'spec':saved}
    original=utc_string(clock[0]-timedelta(seconds=4))
    snapshot.quotes[0]=snapshot.quotes[0].model_copy(update={'as_of':original})
    result=await preflight.basket_preflight(service,spec.basket_id,'owner')
    query=service.proposals.market.snapshot.call_args.args[0]
    assert (query.max_age_ms,query.max_leg_skew_ms)==(5000,5000)
    assert 'QUOTE_LEG_SKEW' not in result['reason_codes']
    assert 'QUOTE_STALE' not in result['reason_codes']
    assert result['checks']['market']['quotes'][0]['source_as_of']==original
    assert result['execution_authority'] is False
    service.risk.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_unauthorized_basket_never_reads_account_or_broker(case):
    service, _, spec, *_ = case
    service.repository.read.side_effect = OptionDomainError('BASKET_NOT_FOUND', 'Not owned', status=404)
    with pytest.raises(OptionDomainError):
        await preflight.basket_preflight(service, spec.basket_id, 'other')
    service.guard.current.assert_not_awaited()
    service.proposals.market.snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_feed_probe_preserves_denial_and_runtime_feed(case):
    service, _, spec, *_ = case
    service.proposals.feed = 'INDICATIVE'
    service.proposals.market.snapshot.side_effect = OptionDomainError('OPRA_ACCESS_DENIED', 'Denied', status=403)
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner', feed='OPRA')
    assert service.proposals.market.snapshot.call_args.args[0].feed == 'OPRA'
    assert service.proposals.feed == 'INDICATIVE'
    assert 'OPRA_ACCESS_DENIED' in result['reason_codes']
    assert result['execution_authority'] is False
    service.risk.evaluate.assert_not_awaited()
    service.risk.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_indicative_fallback_preserves_provenance_even_when_stale(case):
    service, _, spec, clock, snapshot, _ = case
    service.proposals.feed = snapshot.feed = 'INDICATIVE'
    original = utc_string(clock[0]-timedelta(seconds=60))
    snapshot.quotes = [q.model_copy(update=dict(feed='INDICATIVE', quality='STALE',
        reference_pricing_allowed=True, as_of=original)) for q in snapshot.quotes]
    snapshot.executable = False
    snapshot.quality_reasons = ['QUOTE_STALE']
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    market = result['checks']['market']
    assert market['reference_pricing_declared'] is True
    assert 'QUOTE_STALE' in result['reason_codes']
    assert all(q['source_as_of']==original and q['source_age_ms']==60000
        and q['quality']=='STALE' and q['feed']=='INDICATIVE' for q in market['quotes'])
    assert result['execution_authority'] is False
    service.risk.evaluate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('hour', [13, 21])
async def test_outside_option_session_reads_only_underlying(case, hour):
    service, _, spec, clock, snapshot, calendar = case
    clock[0] = clock[0].replace(hour=hour)
    calendar.expires_at = utc_string(clock[0]+timedelta(seconds=30))
    original = deepcopy(snapshot.quotes)
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    service.proposals.market.snapshot.assert_not_awaited()
    service.proposals.market.underlying_snapshot.assert_awaited_once()
    assert result['checks']['market']['quote_basis']=='SESSION_CLOSED'
    assert result['checks']['market']['live_quote_requested'] is False
    assert result['checks']['underlying']['underlying']=='SPY'
    assert 'MARKET_SESSION_CLOSED' in result['reason_codes']
    assert not any('QUOTE_STALE' in reason for reason in result['reason_codes'])
    assert snapshot.quotes==original and result['execution_authority'] is False


@pytest.mark.asyncio
async def test_unavailable_calendar_never_requests_option_quotes(case):
    service, _, spec, *_ = case
    service.proposals.market.calendar.side_effect = OptionDomainError('CALENDAR_UNAVAILABLE', 'Unknown session')
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    service.proposals.market.snapshot.assert_not_awaited()
    assert 'CALENDAR_UNAVAILABLE' in result['reason_codes']


@pytest.mark.asyncio
async def test_expired_contracts_are_reported_without_qualifying_them(case):
    service, _, spec, clock, *_ = case
    clock[0] = datetime(2026, 10, 20, 14, tzinfo=timezone.utc)
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    assert 'CONTRACT_EXPIRED' in result['reason_codes']
    preflight.execution_bindings.assert_not_awaited()


@pytest.mark.asyncio
async def test_risk_context_error_does_not_hide_market_failure(case):
    service, _, spec, _, snapshot, _ = case
    service.risk.account_limits.side_effect = OptionDomainError('EXECUTION_TARGET_CHANGED', 'Changed')
    snapshot.quotes = []
    snapshot.executable = False
    snapshot.quality_reasons = ['QUOTE_MISSING:L1', 'QUOTE_MISSING:L2']
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    assert {'EXECUTION_TARGET_CHANGED', 'QUOTE_MISSING', 'QUOTE_MISSING:L1'} <= set(result['reason_codes'])
    service.risk.evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_aligned_context_does_not_hide_expired_admission_policy(case):
    service, _, spec, *_ = case
    retained=service.risk.account_readiness.return_value
    service.risk.account_readiness.return_value=retained.model_copy(update=dict(reason_codes=['ADMISSION_POLICY_UNAVAILABLE']))
    result=await preflight.basket_preflight(service,spec.basket_id,'owner')
    assert 'ADMISSION_POLICY_UNAVAILABLE' in result['reason_codes']
    assert 'EXECUTION_TARGET_CHANGED' not in result['reason_codes']
    assert result['execution_authority'] is False
    service.risk.evaluate.assert_not_awaited()
    service.risk.prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy',[False,True])
async def test_saved_plan_generation_is_not_an_execution_preflight_condition(case,legacy):
    from src.options_service.plan_binding import plan_spec
    service,basket,spec,*_=case
    saved=spec.model_dump(mode='json')
    saved['execution_target']['expected_generation']+=100
    basket['plan']={'spec':saved if legacy else plan_spec(saved).model_dump(mode='json')}
    basket['status']='READY'
    result=await preflight.basket_preflight(service,spec.basket_id,'owner')
    assert 'EXECUTION_TARGET_CHANGED' not in result['reason_codes']
    assert result['execution_target']==spec.execution_target.model_dump(mode='json')
    assert service.proposals.market.snapshot.await_args.args[0].context==spec.execution_target
    service.risk.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_final_read_expires_original_quotes(case):
    service, _, spec, clock, *_ = case
    original = service.repository.read.side_effect
    calls = 0
    def read(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            clock[0] += timedelta(seconds=4)
        return original(*args)
    service.repository.read.side_effect = read
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    assert 'QUOTE_STALE' in result['reason_codes']


@pytest.mark.asyncio
async def test_plan_and_generation_changes_during_observation_are_blockers(case):
    service, basket, spec, *_ = case
    service.guard.current.side_effect = [spec.execution_target,
        spec.execution_target.model_copy(update={'expected_generation':8})]
    original = service.repository.read.side_effect
    service.repository.read.side_effect = lambda *args: original(*args)
    async def changed_calendar(query):
        basket['resource_version'] += 1
        return case[-1]
    service.proposals.market.calendar.side_effect = changed_calendar
    result = await preflight.basket_preflight(service, spec.basket_id, 'owner')
    assert {'EXECUTION_TARGET_CHANGED', 'RESOURCE_VERSION_CONFLICT'} <= set(result['reason_codes'])


@pytest.mark.asyncio
async def test_preflight_flags_real_missing_greeks_and_clears_only_after_native_values_arrive(case):
    service,basket,spec,clock,snapshot,_=case
    missing=await preflight.basket_preflight(service,spec.basket_id,'owner')
    assert 'GREEKS_MISSING' in missing['reason_codes']
    assert all(q.delta is None for q in snapshot.quotes),'Diagnostics must not manufacture model data.'
    snapshot.quotes=[q.model_copy(update=dict(delta='0.4',gamma='0.02',vega_per_vol_point='0.05',theta_per_day='-0.1',
        greeks_source='PROVIDER_MODEL',greeks_as_of=utc_string(clock[0]))) for q in snapshot.quotes]
    ready=await preflight.basket_preflight(service,spec.basket_id,'owner')
    assert 'GREEKS_MISSING' not in ready['reason_codes'] and ready['checks']['market']['greeks_state']=='CURRENT'
    assert not ready['execution_authority']
    service.risk.prepare.assert_not_awaited()



@pytest.mark.asyncio
async def test_preflight_explicitly_leaves_funding_scope_and_start_unverified(case):
    service, basket, spec, clock, snapshot, _ = case
    basket['plan']={'spec':spec.model_dump(mode='json')}
    snapshot.quotes=[q.model_copy(update=dict(delta='0.4',gamma='0.02',vega_per_vol_point='0.05',theta_per_day='-0.1',
        greeks_source='PROVIDER_MODEL',greeks_as_of=utc_string(clock[0]))) for q in snapshot.quotes]
    result=await preflight.basket_preflight(service,spec.basket_id,'owner')
    assert result['reason_codes']==[]
    assert result['state']=='REVIEW_REQUIRED'
    assert result['checks']['capabilities']['capability_scope']=='ADAPTER_ONLY'
    assert result['funding_model_state']==result['start_eligibility']=='NOT_EVALUATED'
    assert 'FUNDING_MODEL_SCOPE' in result['unverified']
    assert result['execution_authority'] is False
    service.risk.prepare.assert_not_awaited()
    service.risk.evaluate.assert_not_awaited()


def test_real_mcp_preflight_roundtrip_keeps_unverified_scope(case):
    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator
    from ati_shared_sdk.common.http_security import create_access_token
    from src.options_service.application import create_app
    service, _, spec, *_=case
    app=create_app(service,jwt_secret='isolated-test-secret',worker_enabled=False)
    token=create_access_token('alice',secret='isolated-test-secret',expire_minutes=5,roles=['admin'])
    client=TestClient(app,headers={'Authorization':'Bearer '+token})
    catalog=client.post('/options-api/v1/mcp',json=dict(jsonrpc='2.0',id=1,method='tools/list')).json()['result']['tools']
    result=client.post('/options-api/v1/mcp',json=dict(jsonrpc='2.0',id=2,method='tools/call',
        params=dict(name='local_options_preflight',arguments=dict(basket_id=spec.basket_id)))).json()['result']['structuredContent']
    Draft202012Validator(next(t for t in catalog if t['name']=='local_options_preflight')['outputSchema']).validate(result)
    assert result['ok'] is True
    assert result['data']['funding_model_state']=='NOT_EVALUATED'
    assert result['data']['checks']['capabilities']['capability_scope']=='ADAPTER_ONLY'
    assert result['data']['execution_authority'] is False
    service.risk.prepare.assert_not_awaited()
    service.risk.evaluate.assert_not_awaited()
