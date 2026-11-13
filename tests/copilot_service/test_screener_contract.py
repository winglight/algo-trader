import json
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.screener_strategy import PATTERN_SEMANTICS
from ati_shared_sdk.common.schemas import StrategySpecDocument, compute_strategy_spec_hash
from src.copilot_service.compiler import compile_workflow
from src.copilot_service.generation import GenerationRequest, StrategyGenerator


def dedicated():
    return dict(schemaVersion='ati-screener-strategy.v1',workflowId='test-proposed',name='ORB15',
        description='15-minute opening range, post-selection confirmation and shared portfolio risk.',
        usage='SCREENER',pattern='ORB15',timeframe='5m',timezone='America/New_York',semantics=PATTERN_SEMANTICS,
        parameters=dict(entryStart='09:45',entryEnd='10:15',stopAtrBuffer='.1',targetR='2',flattenMinutesBeforeClose=5),
        risk=dict(perTradeLoss='50',maxNotional='10000',maxPositions=1,dailyEntries=2,cooldownSeconds=7200,
                  lossCountStop=2,accountDailyLoss='200',maxStopAtr='1.5',maxChaseAtr='.2'))


@pytest.mark.asyncio
async def test_copilot_generates_a_dynamic_template_without_inventing_a_fixed_symbol():
    complete=AsyncMock(return_value=dedicated())
    result=await StrategyGenerator(complete).generate(GenerationRequest(goal='Use Screener candidates for ORB15',usage='SCREENER'),request_id='test-generation')
    assert result['state']=='valid_candidate' and result['adoptionEligible']
    spec=StrategySpecDocument.model_validate(result['normalizedSpec'])
    assert spec.metadata.usage=='SCREENER'
    assert spec.data_subscription_spec.subscriptions==[]
    assert spec.screener_strategy_spec.risk.daily_entries==2
    assert spec.spec_hash==compute_strategy_spec_hash(spec)
    assert result['executionReady'] is False and result['executionAuthority'] is False
    assert complete.call_args.kwargs['response_schema']['properties']['pattern']['enum']==['ORB15','VWAP_FIRST_PULLBACK','CONSOLIDATION_BREAKOUT']


def test_typed_spec_round_trip_preserves_the_complete_portfolio_contract():
    compiled=compile_workflow(dedicated())
    restored=StrategySpecDocument.model_validate_json(json.dumps(compiled['normalizedSpec']))
    assert restored.screener_strategy_spec.parameters.stop_atr_buffer==restored.screener_strategy_spec.risk.max_chase_atr/2
    assert restored.screener_strategy_spec.model_dump(mode='json',by_alias=True)['risk']['perTradeLoss']=='50'


def test_dedicated_generation_rejects_an_incomplete_pattern_instead_of_silently_substituting():
    value=dedicated();value['pattern']='CONSOLIDATION_BREAKOUT'
    _,issues=StrategyGenerator(AsyncMock()).validate(value,'test-workflow')
    assert any('CONSOLIDATION_PARAMETERS_REQUIRED' in issue['message'] for issue in issues)
