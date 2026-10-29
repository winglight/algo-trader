"""Plan calendars stay offline; model review binds only its temporary request."""
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec, TemplatePin
from src.options_service import calendar_views, model_adoption
from src.options_service.plan_binding import plan_hash, plan_spec, read_plan_version
from src.options_service.repository import wire
from tests.options.test_account_independent_plan_consumers import execution, source_plan
from tests.options.test_preserved_plan_preferences import model_draft


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['CONFIRMED','DRAFT'])
@pytest.mark.parametrize('legacy',[False,True])
async def test_local_calendar_lists_economic_plans_without_an_account(kind,legacy):
    original=source_plan(execution())
    saved=original if legacy else read_plan_version(original).model_dump(mode='json')
    if kind=='DRAFT':
        saved={'spec':saved['spec']}
    spec=plan_spec(saved['spec'])
    record=dict(basket_id=spec.basket_id,status='READY',resource_version=1,plan_id='plan',round_id=None,
        source_payload=wire(saved),source_hash=digest(saved),source_kind=kind,origin_payload=None,
        underlying='SPY',kind='ENTRY_OPEN',event_at=spec.entry_policy.valid_from,
        expiry_date=spec.legs[0].contract.expiry,trade_date=spec.entry_policy.trade_date)
    session=N(execute=AsyncMock(return_value=N(mappings=lambda:N(all=lambda:[record]))))
    @asynccontextmanager
    async def sessions():
        yield session
    repo=N(sessions=sessions,now=AsyncMock(return_value=datetime(2026,10,5,14,tzinfo=timezone.utc)))
    with patch.object(calendar_views,'row',AsyncMock(return_value=dict(sequence=7))):
        result=await calendar_views.calendar_page(repo,'owner',calendar_views.CalendarQuery(account_id='any-account'))
    assert result['items'][0]['execution_target'] is None
    assert result['items'][0]['plan_version']==spec.plan_version
    assert result['items'][0]['source']==kind
    assert result['projection_revision']==7
    assert 'r.round_id IS NULL OR' in session.execute.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('active',[False,True])
async def test_native_calendar_binds_plan_reads_but_retains_actual_round_scope(active):
    spec=execution()
    neutral=read_plan_version(source_plan(spec)).model_dump(mode='json')
    fresh=spec.model_dump(mode='json')
    fresh['execution_target']['expected_generation']+=1
    for binding in fresh['bindings']:
        binding['generation']=fresh['execution_target']['expected_generation']
    fresh=OptionExecutionSpec.model_validate(fresh)
    @asynccontextmanager
    async def sessions():
        yield None
    async def calendar(query):
        return N(query=query,model_dump=lambda **_:dict(query=query.model_dump(mode='json')))
    service=N(repository=N(read=AsyncMock(return_value=dict(plan=neutral,draft=None)),sessions=sessions,
        round=AsyncMock(return_value=dict(entry_request=dict(spec=spec.model_dump(mode='json'))))),
        guard=N(guard=AsyncMock()),proposals=N(market=N(calendar=AsyncMock(side_effect=calendar))))
    before=deepcopy(neutral)
    with patch.object(calendar_views,'row',AsyncMock(return_value=dict(round_id='round') if active else None)), \
         patch('src.options_service.plan_binding.bind_execution_plan',AsyncMock(return_value=fresh)) as bind:
        result=await calendar_views.calendar_details(service,spec.basket_id,'owner')
    assert result['execution_target']==(spec if active else fresh).execution_target.model_dump(mode='json')
    assert result['source']==('ROUND' if active else 'CONFIRMED')
    assert bind.await_count==(0 if active else 1)
    assert neutral==before and 'execution_target' not in neutral['spec']


@pytest.mark.asyncio
@pytest.mark.parametrize('allowed',[False,True])
async def test_model_adoption_preserves_neutral_source_and_reviews_separate_execution(allowed,monkeypatch):
    raw=model_draft()
    original=OptionExecutionSpec.model_validate(raw['spec'])
    neutral=plan_spec(original)
    raw['spec']=neutral.model_dump(mode='json')
    raw['model_policy']['spec_hash']=plan_hash(neutral)
    before=deepcopy(raw)
    now=datetime(2026,10,5,14,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return now
    monkeypatch.setattr(model_adoption,'datetime',Clock)
    proposal=dict(basket_id=original.basket_id,proposal_hash='e'*64,resource_version=1,
        basket_hash=digest(raw),target_at=raw['model_policy']['target_at'],groups=original.groups,
        model_inputs=dict(profit_cap=raw['model_policy']['profit_cap']))
    current=dict(resource_version=1,draft=raw)
    async def bind(_,source):
        return OptionExecutionSpec.model_validate({**source.model_dump(mode='json'),
            'protocol':'option-execution/1.0','execution_target':original.execution_target.model_dump(mode='json'),
            'bindings':[b.model_dump(mode='json') for b in original.bindings]})
    async def evaluate(request):
        request.model_policy.check_spec(request.spec)
        evidence=dict(request=request.model_dump(mode='json'),expires_at='2026-10-05T14:00:30Z')
        return N(request_hash=digest(request.model_dump(mode='json')),allowed=allowed,evidence=evidence,reasons=[],
            model_dump=lambda **_:dict(allowed=allowed,evidence=evidence,request_hash=digest(request.model_dump(mode='json'))))
    service=N(proposals=N(get=AsyncMock(return_value=proposal)),repository=N(read=AsyncMock(return_value=current),
        operation_id=lambda *_:'model-adoption'),check_plan_source=AsyncMock(),guard=N(guard=AsyncMock()),
        risk=N(evaluate=AsyncMock(side_effect=evaluate)))
    request=N(proposal_hash=proposal['proposal_hash'],expected_version=1,variant_id='T05',
        model_template_pin=TemplatePin.model_validate(raw['model_policy']['template_pin']))
    with patch.object(model_adoption,'installed_definition',AsyncMock(return_value=N(definition=N(
        algorithm_version='model-pricing/1',defaults=N(proposal_kind='T05'))))), \
         patch('src.options_service.plan_binding.bind_execution_plan',AsyncMock(side_effect=bind)):
        if allowed:
            result=await model_adoption.candidate(service,original.basket_id,'proposal',request,'owner','adopt')
            assert result['spec']['protocol']=='option-plan/1.0'
            assert 'execution_target' not in result['spec'] and 'bindings' not in result['spec']
            assert result['model_policy']['spec_hash']==plan_hash(result['spec'])
            runtime=result['model_adoption_review']['evidence']['request']
            assert runtime['spec']['protocol']=='option-execution/1.0'
            assert runtime['context']==original.execution_target.model_dump(mode='json')
            assert runtime['model_policy']['spec_hash']!=result['model_policy']['spec_hash']
        else:
            with pytest.raises(OptionDomainError,match='MODEL_ADOPTION_BLOCKED'):
                await model_adoption.candidate(service,original.basket_id,'proposal',request,'owner','adopt')
    assert raw==before
