"""Native SPEC is compiled locally and preserves declared strategy semantics."""
import json
import pytest
from ati_shared_sdk.common.historical_runtime.local_example import create_example
from ati_shared_sdk.common.schemas import StrategySpecDocument,compute_strategy_spec_hash
from src.copilot_service.compiler import compile_workflow
from src.copilot_service.generation import StrategyGenerator


def test_native_strategy_v3_projection_and_hash_use_shared_contract(tmp_path):
    root=tmp_path/'synthetic'
    create_example(root)
    raw=json.loads((root/'workflow.json').read_text())
    raw['workflowId']='synthetic-copilot-compile'
    result=compile_workflow(raw)
    assert result['adoptionEligible'],result['adoptionBlockers']
    spec=StrategySpecDocument.model_validate(result['normalizedSpec'])
    assert spec.spec_hash==compute_strategy_spec_hash(spec)
    from ati_shared_sdk.common.spec_layering import StrategyExitLifecycleV3
    assert spec.strategy_v3_projection['exitLifecycle']==StrategyExitLifecycleV3.model_validate(raw['runtimeSpecs']['eeSpec']).model_dump(mode='json',by_alias=True)
    assert spec.primary_timeframe=='5m'
    assert spec.stage_graph_spec.output_node_id=='signals'
    assert spec.stage_graph_spec.nodes[-1].output_object_type=='trade_signal_batch'
    assert spec.data_subscription_spec.subscriptions[0].symbol=='QQQ'
    before=raw['runtimeSpecs']['eeSpec']['rules'][0]['triggerParams']['value']
    assert before==1.5  # Explicit synthetic fixture, never an inferred live budget.


def test_analysis_candidate_is_retained_without_claiming_adoption_or_trading_ready():
    from tests.test_copilot_generation import workflow
    result=compile_workflow(dict(workflow(),workflowId='synthetic-analysis'))
    assert not result['adoptionEligible']
    assert 'TRADE_SIGNAL_OUTPUT_REQUIRED' in result['adoptionBlockers']
    assert 'EXPLICIT_EXIT_PROTECTION_REQUIRED' in result['adoptionBlockers']


def test_arbitrary_wiring_and_missing_exit_are_never_silently_replaced(tmp_path):
    root=tmp_path/'synthetic'
    create_example(root)
    raw=json.loads((root/'workflow.json').read_text())
    raw['runtimeBindings']={'orderIntentRoute':'https://untrusted.invalid/send'}
    with pytest.raises(ValueError,match='Custom execution wiring'):compile_workflow(raw)
    raw['runtimeBindings']={}
    raw['runtimeSpecs']['eeSpec']={}
    with pytest.raises(ValueError,match='Exit execution requires'):compile_workflow(raw)
