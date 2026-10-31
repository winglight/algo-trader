"""Native contract binding lives at Runner; callers supply economic contracts only."""
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import BrokerOptionBinding, QualificationBatch, QualificationResult
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities, OptionCapability, OptionShapeCapability
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.option_plan_binding import bind_plan
from src.broker_runner.options_context import RunnerOptionContext
from src.options_service.plan_binding import plan_spec
from tests.options.test_account_independent_plans import execution_spec


def fixture(monkeypatch, *, expired=False, mismatched=False):
    original = execution_spec()
    plan = plan_spec(original)
    now = datetime.now(timezone.utc)
    target = original.execution_target.model_copy(update=dict(profile_id='current-profile', expected_generation=92))
    runtime = N(current_target=AsyncMock(return_value=target), scope=RunnerOptionContext.scope, guard=AsyncMock())
    capability = OptionCapability('IMPLEMENTED', (), ())
    caps = OptionCapabilities(scope=runtime.scope(target), adapter_id='native', adapter_version='2', revision='1',
        observed_at=utc_string(now-timedelta(seconds=20)), expires_at=utc_string(now+timedelta(seconds=-1 if expired else 30)),
        feeds=('native',), shapes=(OptionShapeCapability('LONG_CALL','SINGLE',capability,1,1,'0.01',False,False,False,False),),
        **{name:capability for name in ('discovery','quotes','greeks','history_bars','history_quotes','history_trades',
            'lifecycle_activities','exercise','do_not_exercise','account_permissions','calendar')})
    async def read(app, context, query, response_type, method):
        assert context is runtime
        if method == 'option_capabilities':
            return dataclass_to_payload(caps)
        assert method == 'qualify_option_contracts'
        results = tuple(QualificationResult(c.canonical_id, 'EXACT',
            BrokerOptionBinding('wrong' if mismatched else 'native','2',target.environment.lower(), target.account_id,
                c.canonical_id,'current-'+str(i),'symbol-'+str(i),'SMART',utc_string(now),'1'),c,())
            for i,c in enumerate(query.contracts))
        return dataclass_to_payload(QualificationBatch(results,utc_string(now)))
    native = AsyncMock(side_effect=read)
    monkeypatch.setattr('src.broker_runner.options_routes.read_native',native)
    return runtime, plan, target, native


@pytest.mark.asyncio
async def test_binding_uses_runner_current_target_without_changing_economics(monkeypatch):
    runtime,plan,target,native=fixture(monkeypatch)
    result=await bind_plan(N(),runtime,plan)
    assert plan_spec(result)==plan
    assert result.execution_target==target
    assert all(b.generation==92 and b.profile_id=='current-profile' for b in result.bindings)
    assert [b.provider_contract_id for b in result.bindings]==['current-0','current-1']
    runtime.current_target.assert_awaited_once()
    runtime.guard.assert_awaited_once_with(runtime.scope(target))
    assert native.await_count==2


@pytest.mark.asyncio
@pytest.mark.parametrize('kwargs,code',[({'expired':True},'CAPABILITY_EXPIRED'),
    ({'mismatched':True},'CONTRACT_BINDING_CHANGED')])
async def test_native_evidence_expiry_and_source_consistency_still_apply(monkeypatch,kwargs,code):
    runtime,plan,_,_=fixture(monkeypatch,**kwargs)
    with pytest.raises(OptionDomainError,match=code):
        await bind_plan(N(),runtime,plan)


@pytest.mark.asyncio
async def test_connection_change_is_rejected_by_runner_final_guard(monkeypatch):
    runtime,plan,_,_=fixture(monkeypatch)
    runtime.guard.side_effect=OptionDomainError('EXECUTION_TARGET_CHANGED','Native connection changed.')
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
        await bind_plan(N(),runtime,plan)


def test_business_plan_rejects_execution_identity_injection():
    from pydantic import ValidationError
    raw=plan_spec(execution_spec()).model_dump(mode='json')
    with pytest.raises(ValidationError):
        from ati_shared_sdk.common.options.models import OptionPlanSpec
        OptionPlanSpec.model_validate({**raw,'execution_target':execution_spec().execution_target.model_dump(mode='json')})

@pytest.mark.parametrize('path,payload', [('/plans/bind', {'execution_target':{'profile_id':'override'}}),
    ('/contracts/bind-economic', {'legs':[], 'account':'override'})])
def test_binding_api_rejects_native_selectors_before_resolving_current_connection(path,payload):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
    from ati_shared_sdk.common.options.http_errors import option_error_response
    from src.broker_runner.options_routes import router
    app=FastAPI()
    app.state.options_service_auth=OptionServiceAuth({'options':'o'*32,'account':'a'*32})
    app.state.option_context=N(current_target=AsyncMock(side_effect=AssertionError('Invalid business contract')))
    app.add_exception_handler(OptionDomainError,option_error_response)
    app.include_router(router)
    with TestClient(app) as client:
        response=client.post('/broker/options/v1'+path,json=payload,headers={'Authorization':'Bearer '+'o'*32})
        assert response.status_code==422 and response.json()['error']['code']=='OPTIONS_CONTRACT_INVALID'
        assert client.post('/broker/options/v1'+path,json=payload,headers={'Authorization':'Bearer '+'a'*32}).status_code==403
    app.state.option_context.current_target.assert_not_awaited()
