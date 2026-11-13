"""Input rendezvous tests use isolated bars and mocks; no financial clients."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.strategy_semantics.volume_profile import compile_volume_profile_config, evaluate_volume_profile
from ati_shared_sdk.common.strategy_semantics.price_distribution import PriceDistributionError
from src.strategy_spec_service.volume_profile_inputs import (
    inspect_inputs, inspect_failed_inputs, changed_wait_inputs, wait_for_input_change,
)
from src.strategy_spec_service.deployment_events import DeploymentChanges
from src.strategy_spec_service.service import StrategySpecService


def fixture():
    config = {
        'version': 'volume_profile.v1', 'distributionInputMode': 'distribution_bars',
        'priceBinning': {'mode': 'ticks', 'tickSizeDecimal': '0.25', 'ticksPerBin': 4,
            'alignment': 'instrument_tick_grid', 'levelPriceConvention': 'bin_center', 'offGridPricePolicy': 'error'},
        'window': {'type': 'rolling_bars', 'bars': 78, 'minimumPeriods': 78, 'includeCurrentAnchorBar': False},
        'allocation': {'mode': 'uniform_range', 'coveragePolicy': 'require_complete',
            'minimumCoverageRatio': 1.0, 'volumeReconciliationTolerancePct': 0.01},
        'valueArea': {'enabled': True, 'percentage': 0.7, 'method': 'contiguous_from_poc',
            'pocTieBreak': 'closest_to_weighted_mean_then_lower', 'expansionTieBreak': 'include_both'},
        'outputs': ['poc', 'vah', 'val'], 'artifactPolicy': {'mode': 'latest'},
    }
    wf = StrategyStudioWorkflowDefinition.model_validate({
        'workflowId': 'sync-test', 'name': 'Sync test', 'executionProfile': {'symbol': 'MNQ', 'timeframe': '5m'},
        'nodes': [{'nodeId': name, 'type': 'source.market_bars', 'title': name,
                   'config': {'symbol': 'MNQ', 'timeframe': tf, 'lookbackBars': 400}}
                  for name, tf in [('anchor', '5m'), ('lower', '1m')]] +
                 [{'nodeId': 'vp', 'type': 'feature.volume_profile', 'title': 'VP', 'config': config}],
        'edges': [{'edgeId': name, 'fromNodeId': name, 'toNodeId': 'vp', 'toInputKey': port, 'fromPath': '$.data.bars'}
                  for name, port in [('anchor', 'anchorBars'), ('lower', 'distributionBars')]],
    })
    base = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
    def bar(offset, minutes, volume):
        return {'symbol': 'MNQ', 'timeframe': f'{minutes}m', 'timestamp': (base+timedelta(minutes=offset)).isoformat(),
                'end': (base+timedelta(minutes=offset+minutes)).isoformat(), 'open': 100, 'high': 101,
                'low': 99, 'close': 100, 'volume': volume, 'is_closed': True}
    inputs = {'anchor': [bar(0, 5, 500)], 'lower': [bar(i, 1, 100) for i in range(5)]}
    return wf, inputs, bar


def test_missing_constituent_and_strict_volume_are_waits_without_mutation():
    wf, inputs, _ = fixture()
    original = wf.model_dump()
    assert inspect_inputs(wf, inputs) is None
    inputs['lower'].pop()
    wait = inspect_inputs(wf, inputs)
    assert wait['code'] == 'volume_profile_distribution_incomplete'
    inputs['lower'].append({**inputs['lower'][-1], 'timestamp': wait['anchorEnd']})
    # Use a valid full packet with a >0.01% mismatch.
    _, inputs, _ = fixture()
    inputs['lower'][-1]['volume'] = 99
    assert inspect_inputs(wf, inputs)['code'] == 'volume_profile_volume_mismatch'
    with pytest.raises(PriceDistributionError, match='volume mismatch'):
        evaluate_volume_profile(inputs['anchor'], inputs['lower'], compile_volume_profile_config(wf.nodes[-1].config))
    inputs['lower'][-1]['volume'] = 99.96  # 0.008% is within the saved 0.01% tolerance.
    assert inspect_inputs(wf, inputs) is None
    assert wf.model_dump() == original


@pytest.mark.asyncio
async def test_same_end_revision_changes_fingerprint_but_future_or_open_packet_does_not():
    wf, inputs, bar = fixture()
    inputs['lower'][-1]['volume'] = 99
    wait = inspect_inputs(wf, inputs)
    async def read(**kw):
        return deepcopy(inputs['anchor' if kw['timeframe'] == '5m' else 'lower'])
    cache = SimpleNamespace(read_bars=AsyncMock(side_effect=read))
    assert not await changed_wait_inputs(wait, cache)
    inputs['lower'].append(bar(5, 1, 200))
    inputs['lower'].append({**bar(4, 1, 200), 'is_closed': False})
    assert not await changed_wait_inputs(wait, cache)
    inputs['lower'][4]['volume'] = 100
    assert await changed_wait_inputs(wait, cache)
    assert all(c.kwargs['limit'] >= 2 for c in cache.read_bars.await_args_list)


@pytest.mark.asyncio
async def test_committed_history_is_scoped_and_idle_has_no_reads():
    changes = DeploymentChanges()
    cursor = await changes.open()
    task = asyncio.create_task(wait_for_input_change(cursor, 7, {'MNQ:bar_1m', 'MNQ:bar_5m'}))
    changes.notify('market.history', 'QQQ:bar_1m')
    changes.notify('strategy_spec.deployment', '8')
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()
    changes.notify('market.history', 'MNQ:bar_1m')
    assert await asyncio.wait_for(task, 1) == 'history'


def test_older_native_mismatch_identifies_its_actual_bucket():
    wf, inputs, bar = fixture()
    inputs['anchor'].append(bar(5, 5, 500))
    inputs['lower'].extend(bar(i, 1, 100) for i in range(5, 10))
    inputs['lower'][4]['volume'] = 99
    assert inspect_inputs(wf, inputs) is None  # latest bucket is already aligned
    failure = SimpleNamespace(node_type='feature.volume_profile', node_id='vp', status='failed',
                              error='volume_profile_volume_mismatch at `anchorBars[0].volume`: Anchor 0 volume mismatch is 0.200000%.')
    wait = inspect_failed_inputs(wf, inputs, [failure])
    assert wait['anchorEnd'] == inputs['anchor'][0]['end']
    failure.error = 'volume_profile_price_off_grid at `anchorBars[0]`: invalid price'
    assert inspect_failed_inputs(wf, inputs, [failure]) is None


@pytest.mark.asyncio
async def test_gate_returns_before_compute_risk_or_processed_cursor(monkeypatch):
    from src.strategy_spec_service import runtime_compute
    wf, inputs, _ = fixture()
    inputs['lower'].pop()
    deployment = {'deployment_id': 7, 'package_id': 3, 'version_id': 24, 'run_id': 'run', 'runtime_state': {}}
    repo = SimpleNamespace(update_deployment_runtime=AsyncMock(return_value=None), record_event=AsyncMock())
    service = StrategySpecService(repository=repo)
    service._has_strategy_spec_document = lambda b: False
    service._build_workflow_definition = lambda *args: wf
    service._build_runtime_signal_state = AsyncMock(return_value={})
    service._resolve_strategy_runtime_contract_identity = AsyncMock(return_value={})
    service._is_index_future_symbol = lambda s: False
    service._build_workflow_runtime_inputs = AsyncMock(return_value=inputs)
    service._workflow_market_input_issues = lambda **kw: []
    service._record_processed_bar_trigger = AsyncMock()
    service._record_processed_workflow_bars = AsyncMock()
    compute = AsyncMock()
    monkeypatch.setattr(runtime_compute, 'run_prepared_workflow', compute)
    trigger = {'timestamp': inputs['anchor'][-1]['end'], 'timeframe': '5m', 'subscriptionId': 'MNQ|bar_5m'}
    result = await service._emit_runtime_signal_flow(deployment=deployment, bundle=SimpleNamespace(), trigger=trigger)
    assert result['runtime_state']['inputAlignmentWait']['code'] == 'volume_profile_distribution_incomplete'
    compute.assert_not_awaited()
    service._record_processed_bar_trigger.assert_not_awaited()
    service._record_processed_workflow_bars.assert_not_awaited()
    assert [c.kwargs['event_name'] for c in repo.record_event.await_args_list] == ['workflow.inputs_waiting']
    await service._record_volume_profile_input_wait(result, inspect_inputs(wf, inputs), trigger)
    assert repo.record_event.await_count == 1


@pytest.mark.asyncio
async def test_persisted_wait_retries_revision_once_and_completed_primary_is_fenced():
    wf, inputs, _ = fixture()
    inputs['lower'][-1]['volume'] = 99
    trigger = {'timestamp': inputs['anchor'][-1]['end'], 'timeframe': '5m', 'subscriptionId': 'MNQ|bar_5m'}
    deployment = {'deployment_id': 7, 'package_id': 3, 'version_id': 24, 'status': 'running', 'runtime_state': {}}
    repo = SimpleNamespace(get_deployment=AsyncMock(side_effect=lambda _: deployment),
        update_deployment_runtime=AsyncMock(return_value=None), record_event=AsyncMock())
    service = StrategySpecService(repository=repo)
    deployment.update(await service._record_volume_profile_input_wait(deployment, inspect_inputs(wf, inputs), trigger))
    # A fresh service resumes only saved wait metadata and the committed cache.
    service = StrategySpecService(repository=repo)
    service._get_version_bundle_or_raise = AsyncMock(return_value=object())
    service._resolve_pending_bar_triggers = AsyncMock(return_value=[trigger])
    service._signal_deployment_for_bar_wakeup = AsyncMock()
    service._history_bar_cache = SimpleNamespace(read_bars=AsyncMock(side_effect=lambda **kw: inputs['anchor' if kw['timeframe'] == '5m' else 'lower']))
    await service._wake_volume_profile_for_history_change(7)
    service._signal_deployment_for_bar_wakeup.assert_not_awaited()
    inputs['lower'][-1]['volume'] = 100
    await service._wake_volume_profile_for_history_change(7)
    service._signal_deployment_for_bar_wakeup.assert_awaited_once_with(7)
    service._resolve_pending_bar_triggers.return_value = []  # existing processed-primary cursor fence
    await service._wake_volume_profile_for_history_change(7)
    service._signal_deployment_for_bar_wakeup.assert_awaited_once()


def test_missing_history_and_configuration_faults_keep_original_recovery_path():
    wf, inputs, _ = fixture()
    assert inspect_inputs(wf, {'anchor': inputs['anchor']}) is None
    wf.nodes[-1].config['allocation']['minimumCoverageRatio'] = 2
    inputs['lower'].pop()
    assert inspect_inputs(wf, inputs) is None


@pytest.mark.asyncio
async def test_success_after_alignment_clears_wait_and_only_then_marks_processed(monkeypatch):
    from src.strategy_spec_service import runtime_compute
    wf, inputs, bar = fixture()
    inputs['lower'].pop()
    deployment = {'deployment_id': 7, 'package_id': 3, 'version_id': 24, 'run_id': 'run', 'runtime_state': {}}
    repo = SimpleNamespace(update_deployment_runtime=AsyncMock(return_value=None), record_event=AsyncMock())
    service = StrategySpecService(repository=repo)
    service._has_strategy_spec_document = lambda b: False
    service._build_workflow_definition = lambda *args: wf
    service._build_runtime_signal_state = AsyncMock(return_value={})
    service._resolve_strategy_runtime_contract_identity = AsyncMock(return_value={})
    service._is_index_future_symbol = lambda s: False
    service._build_workflow_runtime_inputs = AsyncMock(return_value=inputs)
    service._workflow_market_input_issues = lambda **kw: []
    service._record_workflow_runtime_events = AsyncMock()
    service._record_processed_workflow_bars = AsyncMock(side_effect=lambda dep, **kw: dep)
    compute = AsyncMock(return_value=SimpleNamespace(status='completed', output=None, node_runs=[], error=None))
    monkeypatch.setattr(runtime_compute, 'run_prepared_workflow', compute)
    trigger = {'timestamp': inputs['anchor'][-1]['end'], 'timeframe': '5m', 'symbol': 'MNQ', 'subscriptionId': 'MNQ|bar_5m'}
    deployment = await service._emit_runtime_signal_flow(deployment=deployment, bundle=SimpleNamespace(), trigger=trigger)
    assert not deployment['runtime_state'].get('lastProcessedBarTimestamps')
    inputs['lower'].append(bar(4, 1, 100))
    deployment = await service._emit_runtime_signal_flow(deployment=deployment, bundle=SimpleNamespace(), trigger=trigger)
    compute.assert_awaited_once()
    assert 'inputAlignmentWait' not in deployment['runtime_state']
    assert deployment['runtime_state']['lastProcessedBarTimestamps']['MNQ|bar_5m'] == trigger['timestamp']
    assert [c.kwargs['event_name'] for c in repo.record_event.await_args_list] == [
        'workflow.inputs_waiting', 'workflow.evaluated', 'workflow.inputs_ready']


@pytest.mark.asyncio
async def test_new_primary_supersedes_unchanged_wait_packet():
    wf, inputs, _ = fixture()
    inputs['lower'][-1]['volume'] = 99
    trigger = {'timestamp': inputs['anchor'][-1]['end'], 'timeframe': '5m', 'subscriptionId': 'MNQ|bar_5m'}
    deployment = {'deployment_id': 7, 'package_id': 3, 'version_id': 24, 'status': 'running', 'runtime_state': {}}
    repo = SimpleNamespace(get_deployment=AsyncMock(side_effect=lambda _: deployment),
        update_deployment_runtime=AsyncMock(return_value=None), record_event=AsyncMock())
    service = StrategySpecService(repository=repo)
    deployment.update(await service._record_volume_profile_input_wait(deployment, inspect_inputs(wf, inputs), trigger))
    newer = {**trigger, 'timestamp': '2026-11-12T15:10:00+00:00'}
    service._get_version_bundle_or_raise = AsyncMock(return_value=object())
    service._resolve_pending_bar_triggers = AsyncMock(return_value=[newer])
    service._signal_deployment_for_bar_wakeup = AsyncMock()
    service._history_bar_cache = SimpleNamespace(read_bars=AsyncMock())
    await service._wake_volume_profile_for_history_change(7)
    service._signal_deployment_for_bar_wakeup.assert_awaited_once_with(7)
    service._history_bar_cache.read_bars.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_listener_consumes_committed_same_timestamp_revisions(monkeypatch):
    import src.strategy_spec_service.service as module
    changes, queue = DeploymentChanges(), asyncio.Queue()
    async def stream():
        while True:
            yield await queue.get()
    channel = SimpleNamespace(listen=AsyncMock(side_effect=lambda _: stream()))
    monkeypatch.setattr(module, 'PubSubChannel', lambda *args, **kw: channel)
    service = StrategySpecService(repository=SimpleNamespace(signals=changes), redis_manager=object())
    service._bar_wakeup_channels_for_deployment = AsyncMock(return_value=['market.bar-MNQ-1m'])
    service._volume_profile_history_subjects = AsyncMock(return_value={'MNQ:bar_1m'})
    service._wake_volume_profile_for_history_change = AsyncMock()
    service._bar_payload_matches_running_deployment = AsyncMock(return_value=False)
    task = asyncio.create_task(service._run_deployment_bar_wakeup_loop(7))
    for _ in range(15):
        await asyncio.sleep(0)
    assert service._wake_volume_profile_for_history_change.await_count == 1  # attach catch-up
    changes.notify('market.history', 'QQQ:bar_1m')
    for _ in range(15):
        await asyncio.sleep(0)
    assert service._wake_volume_profile_for_history_change.await_count == 1
    # The ordinary pub/sub packet may be timestamp-deduped. The cache commit
    # still reaches the history path and can retry its pending primary.
    queue.put_nowait({'sameTimestampRevision': True})
    changes.notify('market.history', 'MNQ:bar_1m')
    for _ in range(15):
        await asyncio.sleep(0)
    assert service._wake_volume_profile_for_history_change.await_count == 2
    service._bar_payload_matches_running_deployment.assert_awaited_once()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
