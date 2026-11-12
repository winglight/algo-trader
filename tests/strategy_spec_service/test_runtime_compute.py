import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest
from ati_shared_sdk.common.workflow_runtime import StrategyStudioWorkflowDefinition, StrategyStudioWorkflowEngine
from src.strategy_spec_service import runtime_compute


def fixture():
    start = datetime(2026, 7, 20, tzinfo=timezone.utc)
    bars = [{'timestamp': (start + timedelta(minutes=5*i)).isoformat(),
             'open': 100+i, 'high': 102+i, 'low': 99+i, 'close': 101+i, 'volume': 1000}
            for i in range(120)]
    workflow = StrategyStudioWorkflowDefinition.model_validate({
        'workflowId': 'synthetic-compute', 'name': 'Compute fixture',
        'executionProfile': {'symbol': 'MNQ', 'timeframe': '5m'},
        'nodes': [{'nodeId': 'bars', 'type': 'source.market_bars', 'title': 'Bars',
                   'config': {'symbol': 'MNQ', 'timeframe': '5m', 'lookbackBars': 120}},
                  {'nodeId': 'features', 'type': 'feature.indicator_pack', 'title': 'Features', 'config': {}}],
        'edges': [{'fromNodeId': 'bars', 'toNodeId': 'features', 'toInputKey': 'bars', 'fromPath': '$.data.bars'}],
        'outputNodeId': 'features',
    })
    return workflow, {'bars': {'symbol': 'MNQ', 'timeframe': '5m', 'bars': bars}}, {
        'runtimeMode': 'realtime', 'eventTimestamp': (start+timedelta(minutes=600)).isoformat()}


@pytest.mark.asyncio
async def test_native_prepared_worker_preserves_full_computation_result():
    workflow, inputs, variables = fixture()
    original = await StrategyStudioWorkflowEngine().run(workflow, inputs=inputs, variables=variables)
    result = await runtime_compute.run_prepared_workflow(StrategyStudioWorkflowEngine(), workflow,
        inputs=inputs, variables=variables, lock=asyncio.Lock())
    assert original.status == result.status == 'completed'
    assert result.output == original.output
    assert [(r.node_id, r.output, r.status) for r in result.node_runs] == [
        (r.node_id, r.output, r.status) for r in original.node_runs]


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_busy_kernel_leaves_event_loop_responsive_and_cancellation_joins_worker(monkeypatch, cancel):
    workflow, inputs, variables = fixture()
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = runtime_compute._compute
    main_thread = threading.get_ident()
    def compute(*args):
        assert threading.get_ident() != main_thread
        entered.set()
        try:
            assert release.wait(2)
            return original(*args)
        finally:
            finished.set()
    monkeypatch.setattr(runtime_compute, '_compute', compute)
    lock = asyncio.Lock()
    task = asyncio.create_task(runtime_compute.run_prepared_workflow(StrategyStudioWorkflowEngine(), workflow,
        inputs=inputs, variables=variables, lock=lock))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        async def health():
            return 'ok'
        assert await asyncio.wait_for(health(), .2) == 'ok'
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
            assert lock.locked() and not task.done()
        release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).status == 'completed'
        assert finished.is_set() and not lock.locked()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


def test_external_nodes_missing_inputs_and_custom_executors_keep_original_loop():
    workflow, inputs, _ = fixture()
    engine = StrategyStudioWorkflowEngine()
    assert runtime_compute.supports_prepared_compute(engine, workflow, inputs)
    assert not runtime_compute.supports_prepared_compute(engine, workflow, {})
    workflow.nodes[1].type = 'decision.agent_signal'
    assert not runtime_compute.supports_prepared_compute(engine, workflow, inputs)
    workflow.nodes[1].type = 'feature.indicator_pack'
    async def custom(*args):
        return {}
    engine._executors['feature.indicator_pack'] = custom
    assert not runtime_compute.supports_prepared_compute(engine, workflow, inputs)
