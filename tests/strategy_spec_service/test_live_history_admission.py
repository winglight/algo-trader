"""Actual runtime builder, isolated via AST to avoid network/service startup."""
import ast
import asyncio
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement, SessionTimeHistoryWindow

SOURCE = Path(__file__).resolve().parents[2] / 'src/strategy_spec_service/service.py'
tree = ast.parse(SOURCE.read_text())
cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'StrategySpecService')
method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_build_workflow_runtime_inputs')
module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), method], type_ignores=[])
ns = dict(asyncio=asyncio, datetime=datetime, timezone=timezone, Mapping=Mapping, Any=Any,
          HistoryRequirement=HistoryRequirement, HistoryCoveragePlanner=HistoryCoveragePlanner,
          _normalize_runtime_timeframe=lambda x: x or None,
          _WORKFLOW_NODE_HISTORY_CACHE_TIMEOUT_SECONDS=1, LOGGER=logging.getLogger(__name__))
exec(compile(ast.fix_missing_locations(module), str(SOURCE), 'exec'), ns)

NY = ZoneInfo('America/New_York')
def row(day, clock):
    stamp = datetime.fromisoformat(f'{day}T{clock}').replace(tzinfo=NY)
    return {'timestamp': stamp.isoformat(), 'end': (stamp + timedelta(minutes=5)).isoformat()}

class Harness:
    _build_workflow_runtime_inputs = ns['_build_workflow_runtime_inputs']
    def __init__(self, rows):
        self.rows = rows
        self._history_bar_cache = SimpleNamespace(read_bars=self.read_bars)
        self.requirement = HistoryRequirement(14, (SessionTimeHistoryWindow(14, 'America/New_York', 5, minimum_comparable_sessions=14, active_session_open='09:30', active_session_close='16:00'),))
        self.workflow = SimpleNamespace(execution_profile=SimpleNamespace(symbol='SPY', timeframe='5m'), nodes=[SimpleNamespace(node_id='spy-bars-5m', type='source.market_bars', config={'lookbackBars':1000})])
    async def read_bars(self, **kwargs): return self.rows
    def _workflow_required_history_for_node(self, *args): return self.requirement
    def _timeframe_interval_delta(self, *args): return timedelta(minutes=5)
    def _history_window_delta_for_bars(self, **kwargs): return timedelta(days=4)
    def _closed_workflow_bar_end(self, bar, **kwargs):
        end = datetime.fromisoformat(bar['end'])
        return end if end <= kwargs['now'] else None
    def _latest_closed_workflow_bar_end(self, bars, **kwargs): return datetime.fromisoformat(bars[-1]['end'])
    def _bar_binding_update_due(self, *args, **kwargs): return False
    def run(self):
        return asyncio.run(self._build_workflow_runtime_inputs(workflow=self.workflow, deployment={'deployment_id':43}, end_at=datetime(2026,10,16,14,tzinfo=timezone.utc)))

def test_runtime_accepts_premarket_but_rechecks_first_active_row():
    rows = [row(f'2026-09-{d:02d}', '09:30') for d in range(1,14)]
    rows += [row('2026-10-16', '07:30'), row('2026-10-16', '07:35')]
    h = Harness(rows)
    admitted = h.run()
    assert len(admitted['spy-bars-5m']) == 15
    h.rows.append(row('2026-10-16', '09:30'))
    assert h.run() == {}

def test_runtime_full_active_history_stays_accepted():
    rows = [row(f'2026-09-{d:02d}', '09:30') for d in range(1,31)]
    rows.append(row('2026-10-16', '09:30'))
    assert len(Harness(rows).run()['spy-bars-5m']) == 31

def test_first_rth_close_admits_only_closed_row():
    h = Harness([row(f'2026-09-{d:02d}', '09:30') for d in range(1,31)] + [row('2026-10-16', '07:35'), row('2026-10-16', '09:30')])
    def at(clock):
        return asyncio.run(h._build_workflow_runtime_inputs(workflow=h.workflow, deployment={'deployment_id':43}, end_at=datetime.fromisoformat('2026-10-16T'+clock).replace(tzinfo=NY)))['spy-bars-5m']
    assert at('09:34')[-1]['timestamp'] == row('2026-10-16','07:35')['timestamp']
    assert at('09:35')[-1]['timestamp'] == row('2026-10-16','09:30')['timestamp']

def test_multiple_sources_keep_independent_calendar_obligations():
    h = Harness([row(f'2026-09-{d:02d}', '09:30') for d in range(1,31)] + [row('2026-10-16', '07:35')])
    h.workflow.nodes.append(SimpleNamespace(node_id='futures-bars', type='source.market_bars', config={'symbol':'MNQ','lookbackBars':1000}))
    h._workflow_required_history_for_node = lambda workflow, node: h.requirement if node == 'spy-bars-5m' else HistoryRequirement(14,(SessionTimeHistoryWindow(14,'America/New_York',5),))
    result = h.run()
    assert 'spy-bars-5m' in result
    assert 'futures-bars' not in result  # Unbounded source still has zero 07:35 comparable sessions.

def test_older_sdk_falls_back_to_strict_and_warns_once(monkeypatch, caplog):
    class OlderPlanner:
        evaluate = HistoryCoveragePlanner.evaluate
        conservative_start = staticmethod(HistoryCoveragePlanner.conservative_start)
        _timestamp = HistoryCoveragePlanner._timestamp
        _bucket = staticmethod(HistoryCoveragePlanner._bucket)
    monkeypatch.setitem(ns, 'HistoryCoveragePlanner', OlderPlanner)
    h = Harness([row(f'2026-09-{d:02d}', '09:30') for d in range(1,31)] + [row('2026-10-16', '07:35')])
    with caplog.at_level(logging.WARNING):
        assert h.run() == {}
        assert h.run() == {}
    warnings = [r for r in caplog.records if 'Shared SDK lacks live history admission' in r.getMessage()]
    assert len(warnings) == 1
    h.rows[-1] = row('2026-10-16', '09:30')
    assert 'spy-bars-5m' in h.run()  # Strict active-session coverage still works.

def test_noncallable_sdk_capability_also_falls_back(monkeypatch):
    class OlderPlanner:
        evaluate_live = None
        evaluate = HistoryCoveragePlanner.evaluate
        conservative_start = staticmethod(HistoryCoveragePlanner.conservative_start)
        _timestamp = HistoryCoveragePlanner._timestamp
        _bucket = staticmethod(HistoryCoveragePlanner._bucket)
    monkeypatch.setitem(ns, 'HistoryCoveragePlanner', OlderPlanner)
    h = Harness([row(f'2026-09-{d:02d}', '09:30') for d in range(1,31)] + [row('2026-10-16', '07:35')])
    assert h.run() == {}



def test_live_cache_admission_survives_shared_source_node_and_runs_downstream():
    """Regression for MNQ's Sunday 21:55 impossible 14-session RTH bucket."""
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels.intraday_noise_area import KERNEL
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
    from src.strategy_spec_service.service import StrategySpecService

    workflow = StrategyStudioWorkflowDefinition.model_validate({
        'workflowId': 'mnq-noise-live-consumer', 'name': 'MNQ noise live consumer',
        'executionProfile': {'mode': 'live', 'symbol': 'MNQ', 'timeframe': '5m'},
        'nodes': [
            {'nodeId': 'bars', 'type': 'source.market_bars', 'title': 'MNQ 5m',
             'config': {'symbol': 'MNQ', 'timeframe': '5m', 'lookbackBars': 1000}},
            {'nodeId': 'noise', 'type': 'feature.indicator_pack', 'title': 'Noise',
             'config': {'version': 'indicator_pack.v3', 'computations': [{
                 'id': 'noise', 'kind': 'indicator',
                 'implementation': {'name': 'intraday_noise_area', 'version': '1.0.0'},
                 'inputs': {name: {'type': 'series', 'ref': f'bar.{name}'}
                            for name in ('open', 'close', 'timestamp')},
                 'parameters': {p.name: p.default for p in KERNEL.definition.parameters},
                 'condition': {'type': 'always'},
                 'outputs': {'upper': 'noiseUpper', 'lower': 'noiseLower',
                             'averageMove': 'noiseAverageMove', 'sessionOpen': 'noiseSessionOpen',
                             'previousClose': 'noisePreviousClose'},
             }]}},
        ],
        'edges': [{'fromNodeId': 'bars', 'toNodeId': 'noise', 'toInputKey': 'bars',
                   'fromPath': '$.data.bars'}],
        'outputNodeId': 'noise',
    })
    latest = datetime(2026, 10, 18, 21, 55, tzinfo=NY)
    rows = []
    for offset in reversed(range(1000)):
        at = latest - timedelta(minutes=5 * offset)
        rows.append({'timestamp': at.isoformat(), 'end': (at + timedelta(minutes=5)).isoformat(),
                     'open': 100.0, 'high': 102.0, 'low': 99.0, 'close': 101.0, 'volume': 1000})
    async def read_bars(**kwargs):
        return rows
    service = StrategySpecService(market_data_client=object())
    service._history_bar_cache = SimpleNamespace(read_bars=read_bars)
    async def evaluate():
        inputs = await service._build_workflow_runtime_inputs(
            workflow=workflow, deployment={'deployment_id': 44},
            end_at=latest + timedelta(minutes=5), trigger_timeframe='5m',
        )
        assert len(inputs['bars']) == 1000
        return await StrategyStudioWorkflowEngine().run(
            workflow, inputs=inputs,
            variables={'runtimeMode': 'realtime', 'triggerTimeframe': '5m',
                       'eventTimestamp': rows[-1]['end']}, emit_events=False,
        )
    result = asyncio.run(evaluate())
    assert result.status == 'completed', result.error
    assert [node.node_id for node in result.node_runs] == ['bars', 'noise']
    assert result.output['data']['latest']['noiseUpper'] is None
    assert result.output['data']['latest']['noiseLower'] is None
