"""Pure contract tests; no broker, HTTP, database or runtime service is started."""
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.schemas import StrategySpecDocument
from src.strategy_spec_service.service import (
    StrategySpecService, _normalize_runtime_timeframe, _resolve_spec_primary_timeframe,
)

def bundle_for(timeframes,primary=None,markers=None,manifest_primary=None):
    spec=StrategySpecDocument.model_validate({'metadata':{'workflowId':'clock-test','name':'Clock test'},'primaryTimeframe':primary,'dataSubscriptionSpec':{'subscriptions':[{'subscriptionId':f'SPY|bar_{token}','symbol':'SPY','stream':'bars','timeframe':token,'historyLookback':'300 bars','metadata':(markers or {}).get(token,{})} for token in timeframes]},'stageGraphSpec':{'nodes':[{'nodeId':f'source-{index}','title':'Source','type':'source.market_bars','config':{'symbol':'SPY','timeframe':token}} for index,token in enumerate(timeframes)]}})
    return SimpleNamespace(normalized_spec=spec,release_metadata=SimpleNamespace(spec_hash='fixture'),manifest=SimpleNamespace(universe_spec={'primaryTimeframe':manifest_primary} if manifest_primary else {}))

@pytest.mark.parametrize('order',[['5m','1h'],['1h','5m']])
def test_explicit_primary_survives_reconstruction_and_all_detail_sources(order):
    bundle=bundle_for(order,primary='1h',markers={'5m':{'source':'execution_profile'}})
    before=bundle.normalized_spec.model_dump()
    service=StrategySpecService()
    service._resolve_deployment_symbol=lambda *args:'SPY'
    workflow=StrategySpecService._build_workflow_definition(service,bundle,{})
    assert workflow.universe_spec.primary_timeframe=='1h'
    assert workflow.execution_profile.timeframe=='1h'
    assert sorted(target.timeframe for target in workflow.execution_profile.subscription_targets)==['1h','5m']
    assert sorted(target.timeframe for target in workflow.data_subscription_spec.subscriptions)==['1h','5m']
    assert workflow.execution_profile.duration=='300 bars'
    assert bundle.normalized_spec.model_dump()==before

def test_legacy_primary_requires_unambiguous_evidence():
    assert _resolve_spec_primary_timeframe(bundle_for(['5m']))=='5m'
    assert _resolve_spec_primary_timeframe(bundle_for(['5m','1h'],manifest_primary='1h'))=='1h'
    assert _resolve_spec_primary_timeframe(bundle_for(['5m','1h'],markers={'1h':{'source':'execution_profile'}}))=='1h'
    assert _resolve_spec_primary_timeframe(bundle_for(['5m','1h'],markers={'1h':{'role':'decision_clock'}}))=='1h'
    with pytest.raises(ValueError,match='explicit primaryTimeframe'):
        _resolve_spec_primary_timeframe(bundle_for(['5m','1h']))
    with pytest.raises(ValueError,match='available bar subscription'):
        _resolve_spec_primary_timeframe(bundle_for(['5m','1h'],primary='15m'))

@pytest.mark.parametrize('token',['300 bars','auto','0m','1M'])
def test_invalid_or_calendar_intervals_fail_before_running(token):
    with pytest.raises(ValueError): _resolve_spec_primary_timeframe(bundle_for([token]))
    with pytest.raises(ValueError): StrategySpecService._timeframe_interval_delta(token)

def test_alias_identity_is_canonical_but_not_arbitrarily_rebased():
    assert _normalize_runtime_timeframe('1M')=='1mo'
    assert _normalize_runtime_timeframe('5 minutes')=='5m'
    assert _normalize_runtime_timeframe('60min')=='60m'
    assert StrategySpecService._timeframe_interval_delta('5 minutes').total_seconds()==300
    assert StrategySpecService._canonical_market_data_subscription_id({'symbol':'SPY','stream':'bars','timeframe':'1M'})=='SPY|bar_1mo'

@pytest.mark.parametrize('snapshot_extra',[{'timeframe':'5 minutes'},{'request_id':'bar_5min'},{'bar_subscribers':[{'timeframe':'1h'},{'timeframe':'5 minutes'}]}])
def test_snapshot_alias_fallbacks_use_the_same_canonical_identity(snapshot_extra):
    snapshot={'symbol':'SPY','enable_bars':True,**snapshot_extra}
    actual=StrategySpecService._market_data_snapshot_for_binding({'symbol':'SPY','stream':'bars','timeframe':'5 minutes'},snapshots={'opaque-key':snapshot})
    assert actual is snapshot

def test_binding_transport_keys_are_canonical_without_mutating_signed_spec():
    bundle=bundle_for(['5 minutes'])
    before=bundle.normalized_spec.model_dump()
    service=SimpleNamespace(_resolve_deployment_symbol=lambda *args:'SPY')
    binding=StrategySpecService._build_subscription_bindings(service,bundle)[0]
    assert binding['timeframe']=='5m'
    assert binding['subscriptionId']=='SPY|bar_5m'
    assert binding['topic']=='md.bar.SPY.5m'
    assert binding['cacheKey']=='md:bars:SPY:5m'
    assert bundle.normalized_spec.model_dump()==before


def legacy_clock_bundle():
    bundle = bundle_for(['1h', '5m'])
    bundle.normalized_spec.stage_graph_spec = {
        'nodes': [
            {'nodeId': 'five', 'title': 'Five', 'type': 'source.market_bars', 'config': {'timeframe': '5m'}},
            {'nodeId': 'hour', 'title': 'Hour', 'type': 'source.market_bars', 'config': {'timeframe': '1h'}},
            {'nodeId': 'features', 'title': 'Features', 'type': 'feature.indicator_pack'},
            {'nodeId': 'join', 'title': 'Join', 'type': 'feature.asof_join'},
            {'nodeId': 'state', 'title': 'State', 'type': 'feature.state_machine'},
            {'nodeId': 'decision', 'title': 'Decision', 'type': 'decision.signal_rule_engine', 'config': {'anchorInput': 'entry'}},
            {'nodeId': 'output', 'title': 'Output', 'type': 'execution.trade_signal_batch'},
        ],
        'edges': [
            {'fromNodeId': 'five', 'toNodeId': 'features', 'toInputKey': 'bars'},
            {'fromNodeId': 'features', 'toNodeId': 'join', 'toInputKey': 'primary'},
            {'fromNodeId': 'hour', 'toNodeId': 'join', 'toInputKey': 'contextFeatures'},
            {'fromNodeId': 'join', 'toNodeId': 'state', 'toInputKey': 'features'},
            {'fromNodeId': 'state', 'toNodeId': 'decision', 'toInputKey': 'features', 'toInputAlias': 'entry'},
            {'fromNodeId': 'hour', 'toNodeId': 'decision', 'toInputKey': 'features', 'toInputAlias': 'context'},
            {'fromNodeId': 'decision', 'toNodeId': 'output', 'toInputKey': 'decision'},
        ], 'outputNodeId': 'output',
    }
    from ati_shared_sdk.common.schemas.strategy_spec import StageGraphSpec
    bundle.normalized_spec.stage_graph_spec = StageGraphSpec.model_validate(bundle.normalized_spec.stage_graph_spec)
    return bundle


@pytest.mark.parametrize('reverse', [False, True])
def test_legacy_smc_clock_follows_declared_anchor_through_causal_primary(reverse):
    bundle = legacy_clock_bundle()
    if reverse:
        bundle.normalized_spec.stage_graph_spec.nodes.reverse()
        bundle.normalized_spec.stage_graph_spec.edges.reverse()
        bundle.normalized_spec.data_subscription_spec.subscriptions.reverse()
    before = bundle.normalized_spec.model_dump()
    assert _resolve_spec_primary_timeframe(bundle) == '5m'
    workflow = StrategySpecService._build_workflow_definition(StrategySpecService(), bundle, {})
    assert workflow.execution_profile.timeframe == '5m'
    assert bundle.normalized_spec.model_dump() == before


@pytest.mark.parametrize('fault', ['missing_anchor', 'ambiguous_anchor', 'cycle', 'unsupported_node', 'disabled_source'])
def test_legacy_clock_without_unique_cardinality_proof_is_rejected(fault):
    bundle = legacy_clock_bundle()
    graph = bundle.normalized_spec.stage_graph_spec
    nodes = {node.node_id: node for node in graph.nodes}
    if fault == 'missing_anchor':
        nodes['decision'].config.clear()
    elif fault == 'ambiguous_anchor':
        graph.edges[5].to_input_alias = 'entry'
    elif fault == 'cycle':
        graph.edges[0].from_node_id = 'state'
    elif fault == 'unsupported_node':
        nodes['state'].type = 'feature.unspecified'
    else:
        nodes['five'].enabled = False
    with pytest.raises(ValueError, match='Multi-timeframe StrategySpec requires'):
        _resolve_spec_primary_timeframe(bundle)
