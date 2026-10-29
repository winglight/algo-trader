"""Account changes affect execution observations, never the economic plan."""
import asyncio
from copy import deepcopy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import EntryGrant, OptionExecutionSpec
from src.options_service.grants import DailyGrantRepository, project_grant
from src.options_service.plan_binding import plan_hash, plan_spec, read_plan_version
from src.options_service.plan_snapshot import freeze_references, project_references
from src.options_service.repository import wire
from src.options_service.workspace_views import load_workspace


def execution():
    raw=json.loads((Path(__file__).resolve().parents[1]/'orders/fixtures/options-journal.json').read_text())['spec']
    return OptionExecutionSpec.model_validate(raw)


def source_plan(spec):
    raw=dict(plan_id='plan',basket_id=spec.basket_id,version=spec.plan_version,
        spec=spec.model_dump(mode='json'),content_hash='0'*64,resource_version=1,status='CONFIRMED')
    raw['content_hash']=content_hash('LegacyPlanVersion',raw)
    return raw


def entry(spec, name='check'):
    return OptionEntryRequest(context=spec.execution_target,spec=spec,command_id=name,
        round_id=name+'_round',order_group_id=name+'_group',intent_id=name+'_intent')


def grant_payload(spec, now):
    evaluation=entry(spec)
    grant=EntryGrant(grant_id='grant',basket_id=spec.basket_id,
        plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),
        execution_target=spec.execution_target,trade_date=spec.entry_policy.trade_date,
        mode='DAILY_FIRST_APPROVED',max_rounds=1,approved_by='owner',approved_at=utc_string(now),
        expires_at=utc_string(now+timedelta(hours=1)),status='AVAILABLE')
    return dict(grant=grant.model_dump(mode='json'),plan_id='plan',resource_version=1,
        round_id=None,reasons=[],evaluation_request=evaluation.model_dump(mode='json'),last_decision=None)


def test_legacy_reference_projection_checks_original_hash_before_removing_account_pin():
    spec=execution()
    original=source_plan(spec)
    frozen=freeze_references(original,original['spec'],None)
    neutral=read_plan_version(original).model_dump(mode='json')
    projected=project_references(frozen,original,neutral)
    assert projected['spec_hash']==plan_hash(neutral['spec'])
    assert projected['spec_hash']!=frozen['spec_hash']
    assert 'execution_target' not in neutral['spec'] and 'bindings' not in neutral['spec']
    changed=deepcopy(original)
    changed['spec']['execution_target']['expected_generation']+=1
    with pytest.raises(OptionDomainError,match='PLAN_REFERENCE_CHANGED'):
        project_references(frozen,changed,neutral)


@pytest.mark.asyncio
async def test_not_started_workspace_reads_plan_without_discovering_an_account():
    neutral=read_plan_version(source_plan(execution())).model_dump(mode='json')
    service=N(repository=N(read=AsyncMock(return_value=dict(plan=neutral)),workspace_round=AsyncMock(return_value=None)),
        guard=N(current=AsyncMock(side_effect=AssertionError('Plan read must not discover an account'))))
    result=await load_workspace(service,neutral['basket_id'],'owner','plan')
    assert result['spec']==plan_spec(neutral['spec']) and result['current'] is None
    service.guard.current.assert_not_awaited()


@pytest.mark.asyncio
async def test_workspace_round_scope_is_retained_separately_from_account_free_plan():
    spec=execution()
    neutral=plan_spec(spec)
    request=entry(spec)
    current=dict(round_id='round',state='PREPARING',resource_version=1,
        entry_request=request.model_dump(mode='json'),preparation=None)
    service=N(repository=N(workspace_round=AsyncMock(return_value=current)))
    result=await load_workspace(service,spec.basket_id,'owner','plan',neutral)
    assert result['spec']==spec and result['current'] is current
    assert not hasattr(neutral,'execution_target')


def test_old_daily_approval_is_projected_only_after_exact_original_hash_validation():
    spec=execution()
    now=datetime(2026,10,5,13,tzinfo=timezone.utc)
    payload=grant_payload(spec,now)
    original=deepcopy(payload)
    projected=project_grant(payload)
    assert projected['grant']['plan_hash']==plan_hash(spec)
    assert payload==original
    payload['grant']['plan_hash']='e'*64
    with pytest.raises(OptionDomainError,match='DAILY_GRANT_CHANGED'):
        project_grant(payload)


@pytest.mark.asyncio
async def test_daily_claim_uses_fresh_execution_decision_after_runner_reconnection():
    spec=execution()
    now=datetime(2026,10,5,13,tzinfo=timezone.utc)
    payload=grant_payload(spec,now)
    new=spec.model_dump(mode='json')
    new['execution_target']['expected_generation']+=1
    for binding in new['bindings']:
        binding['generation']=new['execution_target']['expected_generation']
    fresh=entry(OptionExecutionSpec.model_validate(new),'fresh')
    plan=read_plan_version(source_plan(spec))
    repo=DailyGrantRepository(N(sessions=None))
    repo.day=AsyncMock(return_value=dict(auto_claimed=False,suppressed_by_user=False,active_grant_id='grant'))
    repo.save=AsyncMock()
    session=N(execute=AsyncMock())
    record=dict(status='AVAILABLE',payload=wire(payload),payload_hash=digest(payload))
    decision=N(allowed=True,evidence=N(expires_at=utc_string(now+timedelta(seconds=30))),
        request_hash=digest(fresh.model_dump(mode='json')),model_dump=lambda **_:dict(request_hash=digest(fresh.model_dump(mode='json'))))
    with patch('src.options_service.grants.row',AsyncMock(return_value=record)), \
         patch('src.options_service.grants.entry_trigger',return_value=True) as trigger:
        result=await repo.claim(session,dict(basket_id=spec.basket_id),plan,'grant','round',decision,now,
            execution_request=fresh)
    assert result.execution_target==fresh.context
    assert result.plan_hash==plan_hash(plan.spec)
    trigger.assert_called_once_with(fresh,decision.evidence,now)
    assert repo.save.await_args.args[1]['evaluation_request']==fresh.model_dump(mode='json')


@pytest.mark.asyncio
async def test_applying_template_changes_only_economic_next_draft_without_account_read():
    from ati_shared_sdk.common.options.policy_templates import ExitTemplateDefinition
    from src.options_service.template_installation import apply_template, ApplyInstalledTemplate
    from tests.options.test_workspace_estimate_proof import saved
    draft=saved()
    original=draft.model_dump(mode='json')
    definition=ExitTemplateDefinition.model_validate(dict(schema='option.exit-template/v1',
        economic_hypothesis='Retain the saved exit terms.',falsification_conditions=['Exit trigger invalidated'],
        underlying_scope=['SPY'],required_data=['QUOTE'],editable_parameters=[],
        defaults=dict(exit_policy=original['spec']['exit_policy'])))
    pin=dict(template_id='installed-exit',version=1,kind='EXIT',content_hash='b'*64)
    command=ApplyInstalledTemplate(expected_version=1,pin=pin)
    session=N(execute=AsyncMock())
    @asynccontextmanager
    async def sessions():
        yield session
    repository=N(sessions=sessions,basket=AsyncMock(return_value=dict(plan_version=draft.spec.plan_version-1)),
        previous=AsyncMock(return_value=None),version=lambda *_:None,receipt=AsyncMock())
    service=N(repository=repository,proposals=N(_draft=AsyncMock()),
        guard=N(current=AsyncMock(side_effect=AssertionError('No account in template application')),
            guard=AsyncMock(side_effect=AssertionError('No Runner guard in template application'))))
    record=dict(payload=wire(original),payload_hash=digest(original))
    with patch('src.options_service.template_installation.row',AsyncMock(return_value=record)), \
         patch('src.options_service.template_installation.installed_definition',AsyncMock(return_value=N(
             environment='LIVE',definition=definition))):
        result=await apply_template(service,draft.spec.basket_id,command,'owner','template')
    assert result['spec']['protocol']=='option-plan/1.0'
    assert 'execution_target' not in result['spec'] and 'bindings' not in result['spec']
    assert result['spec']['legs']==original['spec']['legs']
    assert pin in result['spec']['template_pins']
    service.guard.current.assert_not_awaited()
    service.guard.guard.assert_not_awaited()
    assert original==draft.model_dump(mode='json')


@pytest.mark.asyncio
@pytest.mark.parametrize('priority',[0,1])
async def test_entry_monitor_refreshes_unused_grant_transport_but_keeps_started_round(priority):
    from src.options_service.trading_runtime import LocalTradingRuntime
    spec=execution()
    request=entry(spec)
    fresh=spec.model_dump(mode='json')
    fresh['execution_target']['expected_generation']+=1
    for binding in fresh['bindings']:
        binding['generation']=fresh['execution_target']['expected_generation']
    fresh=OptionExecutionSpec.model_validate(fresh)
    results=[N(mappings=lambda:N(all=lambda:[])),N(mappings=lambda:N(all=lambda:[dict(
        priority=priority,basket_id=spec.basket_id,request=wire(request.model_dump(mode='json')),
        trade_date=spec.entry_policy.trade_date)]))]
    session=N(execute=AsyncMock(side_effect=results))
    @asynccontextmanager
    async def sessions():
        yield session
    actor=LocalTradingRuntime.__new__(LocalTradingRuntime)
    actor.service=N(repository=N(sessions=sessions),imports=None)
    actor.archiver=N(run_once=AsyncMock(return_value=dict(deadlines=[])))
    actor.clock=lambda:datetime(2026,10,5,14,tzinfo=timezone.utc)
    actor.signals=N(notify=lambda *_:None)
    actor.monitors={};actor.timers={};actor.fired=set();actor.stopping=False
    actor.watch=AsyncMock()
    with patch('src.options_service.plan_binding.bind_execution_plan',AsyncMock(return_value=fresh)) as bind:
        try:
            await actor.sync()
            await asyncio.gather(*(task for _,task in actor.monitors.values()))
            observed=actor.watch.await_args.args[1]
            assert observed.context==(fresh.execution_target if priority else spec.execution_target)
            assert plan_hash(observed.spec)==plan_hash(spec)
            assert bind.await_count==priority
        finally:
            await actor.close()
