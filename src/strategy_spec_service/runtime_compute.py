"""Keep prepared, I/O-free native strategy computation off the HTTP event loop."""
import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress

from ati_shared_sdk.common.workflow_runtime import StrategyStudioWorkflowEngine, StrategyStudioWorkflowDefinition

_SOURCES = frozenset({'source.market_bars', 'input.market_bars'})
_PREPARED_NODES = _SOURCES | frozenset({
    'feature.indicator_pack', 'feature.row_merge', 'feature.computation_transform',
    'feature.state_machine', 'feature.asof_join', 'feature.market_regime_classifier',
    'feature.volume_profile', 'decision.signal_rule_engine', 'execution.trade_signal_batch',
    'risk.trend_guardrails', 'risk.signal_guardrails', 'strategy.trend_tracker',
})
_NATIVE_EXECUTORS = {
    kind: method.__func__ for kind, method in StrategyStudioWorkflowEngine()._executors.items()
    if kind in _PREPARED_NODES
}


def supports_prepared_compute(engine, workflow, inputs):
    # Custom executors, external providers and subflows keep their original
    # loop/client ownership. Only exact built-ins with bound bars are isolated.
    if type(engine) is not StrategyStudioWorkflowEngine or not isinstance(workflow, StrategyStudioWorkflowDefinition):
        return False
    for node in workflow.nodes:
        if not node.enabled:
            continue
        if node.type not in _PREPARED_NODES:
            return False
        executor = engine._executors.get(node.type)
        if (getattr(executor, '__self__', None) is not engine
                or getattr(executor, '__func__', None) is not _NATIVE_EXECUTORS[node.type]):
            return False
        if node.type in _SOURCES:
            value = inputs.get(node.node_id)
            bars = value.get('bars') if isinstance(value, Mapping) else value
            if not isinstance(bars, Sequence) or isinstance(bars, (str, bytes)):
                return False
    return True


def _compute(workflow, inputs, variables, event_emitter):
    # This request-local engine has no broker, database, market-data client
    # or recorder. Order/Risk routing remains after the awaited result.
    isolated = StrategyStudioWorkflowEngine(event_emitter=event_emitter)
    return asyncio.run(isolated.run(workflow, inputs=inputs, variables=variables))


async def run_prepared_workflow(engine, workflow, *, inputs, variables, lock):
    if variables.get('runtimeMode') != 'realtime' or not supports_prepared_compute(engine, workflow, inputs):
        return await engine.run(workflow, inputs=inputs, variables=variables)

    async with lock:
        task = asyncio.create_task(asyncio.to_thread(_compute, workflow, inputs, variables, engine._event_emitter))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A cancelled pass must join its pure worker before releasing the
            # single compute slot or permitting a new pass of that deployment.
            with suppress(Exception):
                await task
            raise
