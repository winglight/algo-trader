from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch
import json
from pathlib import Path
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from tests.broker_runner.test_options_certification import native
from src.risk_service.plan_preparation import review_preparation
import asyncio


def saved_spec():
    raw=json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec']
    return OptionExecutionSpec.model_validate(raw)


@pytest.mark.asyncio
async def test_slow_account_collection_refreshes_expired_metadata_once_without_a_quote_or_permit():
    spec=saved_spec()
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='PLAN_REVIEW',
        command_id='prep',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    now=datetime.now(timezone.utc)
    first=N(expires_at=utc_string(now-timedelta(seconds=1)),query=object())
    fresh=N(expires_at=utc_string(now+timedelta(seconds=30)))
    caps=native(market_scope(spec.execution_target))
    old=replace(caps,observed_at=utc_string(now-timedelta(seconds=31)),expires_at=utc_string(now-timedelta(seconds=1)))
    market=N(calendar=AsyncMock(side_effect=[first,fresh]),capabilities=AsyncMock(side_effect=[old,caps]),snapshot=AsyncMock())
    account=object()
    guardian=N(require_new_entry=Mock(side_effect=AssertionError('Entry is paused')),
        admission_activation=N(check_entry_phase=AsyncMock(side_effect=AssertionError('No activation during review'))),
        market=market,account=N(snapshot=AsyncMock(return_value=account)))
    service=N(guardian=guardian,policies=N(policy=AsyncMock(return_value=object())))
    with patch('src.risk_service.plan_preparation.assess_preparation',side_effect=RuntimeError('fresh assessment')) as assess:
        with pytest.raises(RuntimeError,match='fresh assessment'):
            await review_preparation(service,request)
    assert market.calendar.await_count==2
    assert market.calendar.await_args.args==(first.query,)
    assert market.capabilities.await_count==2
    assert assess.call_args.args[1:3]==(account,fresh)
    market.snapshot.assert_not_awaited()
    guardian.account.snapshot.assert_awaited_once_with(spec.execution_target,refresh=True)
    guardian.require_new_entry.assert_not_called()
    guardian.admission_activation.check_entry_phase.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_rejects_an_entry_request_without_reading_or_granting_authority():
    spec=saved_spec()
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='ENTRY',
        command_id='entry',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    policies=N(policy=AsyncMock())
    result=await review_preparation(N(policies=policies),request)
    assert result.prepared is False and result.reasons==['PLAN_PREPARATION_SCOPE_INVALID']
    policies.policy.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_account_download_does_not_age_short_lived_native_costs():
    spec=saved_spec()
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='PLAN_REVIEW',
        command_id='slow-funds',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    clock=[datetime.now(timezone.utc)]
    class Clock:
        @staticmethod
        def now(tz):
            return clock[0]
    calendar=N(expires_at=utc_string(clock[0]+timedelta(minutes=1)))
    caps=native(market_scope(spec.execution_target))
    caps=replace(caps,observed_at=utc_string(clock[0]),expires_at=utc_string(clock[0]+timedelta(minutes=1)))
    async def account_read(*args,**kwargs):
        clock[0]+=timedelta(seconds=10)
        return N(as_of=clock[0])
    async def cost_read(*args):
        return N(as_of=clock[0],expires_at=clock[0]+timedelta(seconds=5))
    service=N(guardian=N(market=N(calendar=AsyncMock(return_value=calendar),capabilities=AsyncMock(return_value=caps)),
        account=N(snapshot=AsyncMock(side_effect=account_read))),policies=N(policy=AsyncMock(side_effect=cost_read)))
    def assess(req,account,cal,policy,capabilities,*,now):
        assert policy.as_of<=now<policy.expires_at
        assert (now-account.as_of).total_seconds()<=3
        raise RuntimeError('both independent sources are still current')
    with patch('src.risk_service.plan_preparation.datetime',Clock), \
         patch('src.risk_service.plan_preparation.assess_preparation',side_effect=assess):
        with pytest.raises(RuntimeError,match='both independent sources are still current'):
            await review_preparation(service,request)


@pytest.mark.asyncio
async def test_source_lock_delay_gets_one_real_account_reread_without_changing_bound():
    from tests.risk_service.test_settings_backed_admission import snapshot
    raw=saved_spec().model_dump(mode='json')
    raw['risk_policy']['account_snapshot_max_age_ms']=3000
    spec=OptionExecutionSpec.model_validate(raw)
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='PLAN_REVIEW',
        command_id='source-lock-delay',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    now=datetime.now(timezone.utc)
    old=snapshot(target=spec.execution_target,now=now-timedelta(seconds=4),sequence=2)
    fresh=snapshot(target=spec.execution_target,now=now,sequence=3)
    calendar=N(expires_at=utc_string(now+timedelta(minutes=1)))
    caps=native(market_scope(spec.execution_target))
    caps=replace(caps,observed_at=utc_string(now),expires_at=utc_string(now+timedelta(minutes=1)))
    account=N(snapshot=AsyncMock(side_effect=[old,fresh]))
    service=N(guardian=N(market=N(calendar=AsyncMock(return_value=calendar),capabilities=AsyncMock(return_value=caps)),
        account=account),policies=N(policy=AsyncMock(return_value=object())))
    def assess(req,observed,*args,**kwargs):
        assert observed is fresh
        assert req.spec.risk_policy.account_snapshot_max_age_ms==spec.risk_policy.account_snapshot_max_age_ms
        assert old.observation.as_of!=fresh.observation.as_of
        raise RuntimeError('actual refreshed source reached assessment')
    with patch('src.risk_service.plan_preparation.assess_preparation',side_effect=assess):
        with pytest.raises(RuntimeError,match='actual refreshed source reached assessment'):
            await review_preparation(service,request)
    assert account.snapshot.await_count==2
    service.policies.policy.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('source_stays_stale',[False,True])
async def test_review_reacquires_costs_that_finished_before_slow_funds_without_a_quote_or_new_clock(source_stays_stale):
    from ati_shared_sdk.common.options.errors import OptionDomainError
    spec=saved_spec()
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='PLAN_REVIEW',
        command_id='stale-native-cost',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    clock=[datetime.now(timezone.utc)];initial=clock[0];cost_ready=asyncio.Event()
    class Clock:
        @staticmethod
        def now(tz):return clock[0]
    def cost(at):
        values=dict(method='BROKER_WHAT_IF',as_of=utc_string(at),expires_at=utc_string(at+timedelta(seconds=5)))
        return N(**values,model_dump=lambda **kw:values.copy())
    original=cost(initial)
    calls=[]
    async def costs(*args):
        calls.append(clock[0])
        cost_ready.set()
        return original if len(calls)==1 or source_stays_stale else cost(clock[0])
    async def funds(*args,**kwargs):
        await cost_ready.wait()
        clock[0]=initial+timedelta(seconds=10)
        return N(observation=N(as_of=utc_string(clock[0])))
    calendar=N(expires_at=utc_string(initial+timedelta(minutes=1)))
    caps=replace(native(market_scope(spec.execution_target)),observed_at=utc_string(initial),expires_at=calendar.expires_at)
    market=N(calendar=AsyncMock(return_value=calendar),capabilities=AsyncMock(return_value=caps),snapshot=AsyncMock())
    service=N(guardian=N(market=market,account=N(snapshot=AsyncMock(side_effect=funds))),policies=N(policy=AsyncMock(side_effect=costs)))
    def assess(req,account,cal,policy,capabilities,*,now):
        if source_stays_stale:
            assert policy.as_of==original.as_of
            raise OptionDomainError('EXPOSURE_POLICY_UNAVAILABLE','Actual costs remained expired.')
        assert policy.as_of==utc_string(clock[0]) and original.as_of==utc_string(initial)
        raise RuntimeError('actual fresh cost reached strict assessment')
    with patch('src.risk_service.plan_preparation.datetime',Clock), \
            patch('src.risk_service.options_entry_service.datetime',Clock), \
            patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate',side_effect=lambda wire:N(**wire)), \
            patch('src.risk_service.plan_preparation.assess_preparation',side_effect=assess):
        if source_stays_stale:
            result=await review_preparation(service,request)
            assert not result.prepared and result.reasons==['EXPOSURE_POLICY_UNAVAILABLE']
        else:
            with pytest.raises(RuntimeError,match='actual fresh cost'):
                await review_preparation(service,request)
    assert len(calls)==(3 if source_stays_stale else 2)
    service.guardian.account.snapshot.assert_awaited_once()
    market.snapshot.assert_not_awaited()
