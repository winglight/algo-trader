from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch,AsyncMock
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.proposals import SaveDraft
from src.options_service.workspace_estimates import validate_draft_estimate, WorkspaceEstimate


def saved():
 raw=json.loads((Path(__file__).resolve().parents[2]/'tests/orders/fixtures/options-journal.json').read_text())['spec']
 refs=[dict(leg_id=raw['legs'][0]['leg_id'],entry='3',stop='2.75',take_profit='3.1'),dict(leg_id=raw['legs'][1]['leg_id'],entry='1.5',stop='1.75',take_profit='1.4')]
 raw['order_policy']['entry_signed_limit']='1.5'
 raw['exit_policy']['rule']=dict(mode='net',leg_prices=refs,underlying_direction=None,underlying_stop=None,keep_take_profit=True)
 raw['valuation_scenario']=dict(algorithm='quote',opinion_enabled=False,path='none',entry_spot='0',stop_spot='0',target_spot='0',iv_shift_points='0',target_profit_cash='0',target_at=None,entry_at=None)
 spec=OptionExecutionSpec.model_validate(raw)
 return SaveDraft(expected_version=1,spec=spec,price_inputs=[dict(leg_id=r['leg_id'],selected_source='A',manual_price=None,override_reason=None) for r in refs],adverse_buffer='0.03',total_fee_bound_cash='4',workspace_estimate_id='estimate',workspace_estimate_hash='a'*64)

@pytest.mark.asyncio
async def test_a_b_source_requires_exact_retained_context_and_calculation():
 req=saved();refs=req.spec.exit_policy.rule.leg_prices
 result=dict(estimate_hash='a'*64,execution_target=req.spec.execution_target.model_dump(mode='json'),request=dict(scenario=req.spec.valuation_scenario.model_dump(mode='json'),groups=req.spec.groups,adverse_buffer='0.03',total_fee_bound_cash='4'),price_layers=[dict(leg_id=r.leg_id,a_price=r.entry,b=dict(model_price=r.entry),reference=r.model_dump(mode='json')) for r in refs])
 receipt=dict(receipt=json.dumps(result),receipt_hash=digest(result))
 with patch('src.options_service.workspace_estimates.row',AsyncMock(return_value=receipt)):
  layers=await validate_draft_estimate(None,None,req.spec.basket_id,req)
  assert [r['selected_source'] for r in layers]==['A','A']
  changed=req.model_copy(update={'adverse_buffer':'0.04'})
  with pytest.raises(OptionDomainError,match='PRICE_ESTIMATE_CHANGED'):await validate_draft_estimate(None,None,req.spec.basket_id,changed)
  changed=req.model_copy(update={'workspace_estimate_hash':'b'*64})
  with pytest.raises(OptionDomainError,match='PRICE_ESTIMATE_CHANGED'):await validate_draft_estimate(None,None,req.spec.basket_id,changed)


def test_manual_edit_must_have_reason_and_identical_leg_and_net_references():
 req=saved().model_dump(mode='json');req['price_inputs'][0].update(selected_source='MANUAL',manual_price='2.9',override_reason='edited')
 with pytest.raises(ValueError,match='PRICE_ESTIMATE_CHANGED'):SaveDraft.model_validate(req)
 req['price_inputs'][0].update(manual_price='3',override_reason='')
 with pytest.raises(ValueError,match='MANUAL_PRICE_REASON_REQUIRED'):SaveDraft.model_validate(req)
 req['price_inputs'][0]['override_reason']='verified'
 assert SaveDraft.model_validate(req).price_inputs[0].manual_price=='3'
 req['spec']['exit_policy']['initial_stop_value']='1.1'
 with pytest.raises(ValueError,match='LEG_PRICE_TOTAL_MISMATCH'):SaveDraft.model_validate(req)


def test_empty_or_invalid_estimate_amounts_fail_at_request_boundary():
 req=dict(expected_version=1,scenario=saved().spec.valuation_scenario.model_dump(mode='json'),groups=1,
  adverse_buffer='0.03',total_fee_bound_cash='4',risk_budget_cash='1000',include_model=True)
 for key,value in [('risk_budget_cash',''),('risk_budget_cash','0'),('adverse_buffer','-1'),('total_fee_bound_cash','NaN')]:
  with pytest.raises(ValueError):WorkspaceEstimate.model_validate({**req,key:value})
