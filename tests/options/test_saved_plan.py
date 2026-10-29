from unittest.mock import AsyncMock,patch
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.plan_profiles import profile_pin
from ati_shared_sdk.common.options.canonical import strict_json_loads
from src.options_service.plan_snapshot import PlanReferenceSnapshot
from src.options_service.plan_binding import plan_spec
from tests.options.test_active_future_draft import environment

@pytest.mark.asyncio
@pytest.mark.parametrize('running',[False,True])
async def test_save_publishes_ready_plan_without_review_or_draft_and_keeps_live_round(running):
    proposals,request,session,basket,old=environment()
    basket['status']='RUNNING' if running else 'DRAFT'
    payload=request.spec.model_dump(mode='json')
    payload.update(plan_profile='T09',template_pins=[profile_pin('T09')])
    request=request.model_copy(update={'spec':OptionExecutionSpec.model_validate(payload)})
    with patch('src.options_service.workspace_estimates.validate_draft_estimate',AsyncMock(return_value=None)),patch('src.options_service.grants.DailyGrantRepository.revoke_available',AsyncMock()),patch('src.options_service.saved_plans.row',AsyncMock(return_value={'round_id':'active'} if running else None)):
        result=await proposals.save_draft(request,'owner','save-plan',receipt_kind='SAVE_PLAN',publish=True)
    assert result['saved'] and result['plan']['spec']==plan_spec(payload).model_dump(mode='json')
    assert 'execution_target' not in result['plan']['spec'] and 'bindings' not in result['plan']['spec']
    assert result['active_round_id']==('active' if running else None)
    calls=session.execute.await_args_list
    assert len(calls)==3
    assert 'INSERT INTO option_local_plan' in calls[0].args[0]
    assert calls[1].args[1]['status']==('RUNNING' if running else 'READY')
    assert 'DELETE FROM option_local_draft' in calls[2].args[0]
    assert not any('option_local_round' in c.args[0] for c in calls),'Never rewrite fills/accepted financial requests'
    frozen=strict_json_loads(calls[0].args[1]['references'])
    assert frozen['confirmation_basis']=='SAVED_CONFIGURATION'
    assert frozen['saved_preferences']['price_inputs']==request.model_dump(mode='json')['price_inputs']
    assert frozen['saved_preferences']['adverse_buffer']==request.adverse_buffer
    assert frozen['saved_preferences']['total_fee_bound_cash']==request.total_fee_bound_cash
    assert frozen['saved_preferences']['workspace_estimate_id']==request.workspace_estimate_id
    PlanReferenceSnapshot.model_validate(frozen).check(result['plan'])
    assert basket['plan']==old
    proposals.repository.receipt.assert_awaited_once()

@pytest.mark.asyncio
async def test_save_retry_returns_original_receipt_without_publishing_another_version():
    proposals,request,session,basket,old=environment()
    receipt={'saved':True,'resource_version':2}
    proposals.repository.previous.return_value=receipt
    assert await proposals.save_draft(request,'owner','save-plan',receipt_kind='SAVE_PLAN',publish=True)==receipt
    session.execute.assert_not_awaited()

@pytest.mark.asyncio
async def test_required_limit_recommendations_are_policy_values_not_invented_market_data():
    from types import SimpleNamespace as N
    from src.options_service.plan_defaults import plan_defaults
    proposals,request,session,basket,old=environment()
    target=request.spec.execution_target
    service=N(repository=N(read=AsyncMock(return_value=dict(resource_version=1,origin=dict(selection=dict(legs=old['legs']))))),
        guard=N(current=AsyncMock(return_value=target),guard=AsyncMock()),
        risk=N(account_limits=AsyncMock(return_value=N(max_open_risk_cash='500',bp_limit_cash='10000'))))
    result=await plan_defaults(service,request.spec.basket_id,'owner')
    assert result['risk_policy']['max_loss_cash']=='500'
    assert result['risk_policy']['max_abs_net_delta_shares']=='200'
    assert result['risk_policy']['max_abs_gamma_shares_per_dollar']=='200'
    assert result['risk_policy']['max_abs_vega_cash_per_vol_point']=='500'
    assert result['risk_policy']['max_contracts']==2
    assert result['execution_authority'] is False
    assert '不是实时' in result['explanation']['max_abs_gamma_shares_per_dollar']


@pytest.mark.asyncio
@pytest.mark.parametrize('code', ['ACCOUNT_ADMISSION_UNAVAILABLE', 'EXECUTION_TARGET_CHANGED', 'ADMISSION_POLICY_UNAVAILABLE'])
async def test_preparation_defaults_keep_saved_terms_when_execution_limits_are_unavailable(code):
    from types import SimpleNamespace as N
    from ati_shared_sdk.common.options.errors import OptionDomainError
    from src.options_service.plan_defaults import plan_defaults
    _, request, _, _, _ = environment()
    target = request.spec.execution_target
    saved = request.spec.model_dump(mode='json')
    saved['risk_policy'].update(max_loss_cash='400', max_bp_claim='8000')
    service = N(repository=N(read=AsyncMock(return_value=dict(resource_version=1, draft=dict(spec=saved)))),
        guard=N(current=AsyncMock(return_value=target), guard=AsyncMock()),
        risk=N(account_limits=AsyncMock(side_effect=OptionDomainError(code, 'Execution-only diagnostic.'))))
    result = await plan_defaults(service, request.spec.basket_id, 'owner')
    assert result['risk_policy']['max_loss_cash'] == '400'
    assert result['risk_policy']['max_bp_claim'] == '8000'
    assert result['account_limits'] == dict(available=False, reason_code='PLAN_ACCOUNT_INDEPENDENT')
    service.guard.current.assert_not_awaited()
    service.guard.guard.assert_not_awaited()
    service.risk.account_limits.assert_not_awaited()
    assert result['execution_authority'] is False

@pytest.mark.asyncio
async def test_running_workspace_keeps_actual_round_after_settings_version_changes():
    from types import SimpleNamespace as N
    from src.options_service.workspace_views import load_workspace
    target=N(broker='ALPACA',environment='PAPER',account_id='paper',profile_id='paper',expected_generation=7)
    original=N(execution_target=target,legs=['fixed-leg'],plan_version=1)
    saved=N(execution_target=target,legs=['fixed-leg'],plan_version=2)
    current=dict(round_id='round',basket_id='basket',state='PREPARING',resource_version=7,entry_request={},preparation=None)
    service=N(repository=N(workspace_round=AsyncMock(return_value=current)))
    with patch('src.options_service.workspace_views.OptionEntryRequest.model_validate',return_value=N(spec=original,context=target)):
        result=await load_workspace(service,'basket','owner','saved-plan',saved)
    assert result['spec'] is original and result['current'] is current
    assert result['current']['resource_version']==7
