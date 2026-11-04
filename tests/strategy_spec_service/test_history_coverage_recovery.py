"""Service recovery regressions using actual methods and compiled feature coverage.

No Redis, network, account or broker is contacted; their boundaries are fakes.
"""
import asyncio
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import unittest
from ati_shared_sdk.common import history_requirements as planner
from ati_shared_sdk.common.workflow_runtime import StrategyStudioWorkflowEngine, StrategyStudioWorkflowDefinition
import json
from src.strategy_spec_service.service import StrategySpecService
ROOT = Path(__file__).resolve().parents[2]
names = {'_build_workflow_runtime_inputs', '_ensure_workflow_history_coverage', '_recover_missing_market_data_subscriptions', '_queue_market_data_subscription_recovery', '_sync_history_cache_targets'}
ns = {name: getattr(StrategySpecService, name) for name in names}
SOURCE_WORKFLOW = StrategyStudioWorkflowDefinition.model_validate(json.loads((ROOT / 'tests/fixtures/noise_workflow.json').read_text()))
COMPILER = StrategyStudioWorkflowEngine()
SOURCE_NODE_ID = next((n.node_id for n in SOURCE_WORKFLOW.nodes if n.type == 'source.market_bars'))
REQ = COMPILER._required_history_for_node(SOURCE_WORKFLOW, SOURCE_NODE_ID)
assert REQ.calendar_windows[0].minimum_comparable_sessions == 14
NOW = datetime.now(timezone.utc).replace(hour=15, minute=30, second=0, microsecond=0) - timedelta(days=1)

def bars(days):
    # Comparable-session buckets use exchange wall time, including DST changes.
    local_now = NOW.astimezone(ZoneInfo('America/New_York'))
    return [{'timestamp': (local_now - timedelta(days=d, minutes=5)).astimezone(timezone.utc).isoformat(),
             'end': (local_now - timedelta(days=d)).astimezone(timezone.utc).isoformat()}
            for d in reversed(range(days))]

class Harness:

    def __init__(self, data, requirement=REQ):
        self.data = data
        self.requirement = requirement
        self.syncs = []
        self.states = []
        self.restarts = 0
        self.reads = []
        self.binding = {'subscriptionId': 'MNQ|bar_5m', 'symbol': 'MNQ', 'stream': 'bars', 'timeframe': '5m'}
        self.deployment = {'deployment_id': 44, 'version_id': 1, 'status': 'running', 'subscription_bindings': [self.binding], 'runtime_state': {}}
        self.workflow = SimpleNamespace(execution_profile=SimpleNamespace(symbol='MNQ', timeframe='5m'), nodes=[SimpleNamespace(node_id='bars', type='source.market_bars', config={'symbol': 'MNQ', 'timeframe': '5m', 'lookbackBars': 1000}), SimpleNamespace(node_id='positions', type='source.position_context', config={})])
        self.repository = SimpleNamespace(get_deployment=self.get_deployment, list_position_groups=self.no_positions, record_event=self.record_event)
        self._history_bar_cache = SimpleNamespace(read_bars=self.read_bars)
        self._market_data_client = SimpleNamespace(sync_history_cache_targets=self.sync)
        self._subscription_recovery_force_existing = {}
        self._subscription_recovery_subscription_ids = {}
        self._subscription_recovery_tasks = {}
        self._subscription_recovery_queued_at = {}
        self.sync_error = None

    async def get_deployment(self, *a):
        return self.deployment

    async def record_event(self, **k):
        pass

    async def no_positions(self, **k):
        raise AssertionError('history repair queried account positions')

    async def read_bars(self, **k):
        self.reads.append(k)
        return self.data

    async def sync(self, req):
        self.syncs.append(req)
        if self.sync_error:
            raise self.sync_error

    async def _get_version_bundle_or_raise(self, *a):
        return object()

    def _build_workflow_definition(self, *a):
        return self.workflow

    def _build_history_cache_targets(self, *a):
        return [{'symbol': 'MNQ', 'timeframe': '5m'}, {'symbol': 'MNQ', 'timeframe': '1h'}]

    def _workflow_required_history_for_node(self, *a):
        return self.requirement

    def _timeframe_interval_delta(self, *a):
        return timedelta(minutes=5)

    def _history_window_delta_for_bars(self, **k):
        return timedelta(days=4)

    def _closed_workflow_bar_end(self, b, **k):
        end = datetime.fromisoformat(b['end'])
        return end if end <= k['now'] else None

    def _latest_closed_workflow_bar_end(self, bars, **k):
        return datetime.fromisoformat(bars[-1]['end'])

    def _bar_binding_update_due(self, *a, **k):
        return True

    def _deployment_owner_id(self, *a):
        return 'owner44'

    def _canonical_market_data_subscription_id(self, b):
        return b['subscriptionId']

    def _candidate_market_data_subscription_ids(self, b):
        return [b['subscriptionId']]

    def _subscription_recovery_state_for_deployment(self, d):
        return d['runtime_state'].get('recovery', {})
    _coerce_int = staticmethod(lambda x: int(x) if x else None)
    _parse_datetime = staticmethod(lambda x: datetime.fromisoformat(x) if isinstance(x, str) else x)

    def _market_data_subscription_recovery_interval_seconds(self, *a):
        return 180

    def _subscription_recovery_payload(self, **k):
        return {**k, 'nextAllowedAt': k.get('next_allowed_at'), 'attemptCount': k.get('attempt_count', 0)}

    async def _persist_subscription_recovery_state(self, d, state):
        self.states.append(state)
        d['runtime_state']['recovery'] = state
        return d

    def _set_subscription_recovery_state_memory(self, dep, state):
        self.deployment['runtime_state']['recovery'] = state

    async def _load_market_data_subscription_snapshots_for_bindings(self, *a, **k):
        return {'healthy': True}

    async def _load_cached_history_snapshots(self, *a, **k):
        return {'nonempty': True}

    def _deployment_market_data_subscriptions_current(self, *a, **k):
        return True

    def _recoverable_market_data_subscription_bindings(self, *a, **k):
        return []

    async def _mark_market_data_subscriptions_ensured(self, d, **k):
        return d

    async def _ensure_market_data_subscriptions(self, *a, **k):
        self.restarts += 1
        raise AssertionError('healthy stream restarted')

    async def _wake_deployment_runtime_for_pending_cached_bars(self, *a, **k):
        pass

    async def _wait_and_wake_deployment_runtime_for_pending_cached_bars(self, *a, **k):
        pass
for name in names:
    setattr(Harness, name, ns[name])

class RecoveryTests(unittest.IsolatedAsyncioTestCase):

    async def test_periodic_coverage_inspection_never_starts_history_warm(self):
        h = Harness(bars(3))
        self.assertFalse(await h._ensure_workflow_history_coverage(
            h.deployment, warm_if_missing=False
        ))
        self.assertFalse(h.syncs)
        h.data = bars(29)
        self.assertTrue(await h._ensure_workflow_history_coverage(
            h.deployment, warm_if_missing=False
        ))
        self.assertFalse(h.syncs)

    async def test_fresh_shallow_real_builder_requests_history_only(self):
        h = Harness(bars(1))
        await h._recover_missing_market_data_subscriptions(44)
        self.assertEqual(len(h.syncs), 1)
        self.assertEqual(h.restarts, 0)
        self.assertEqual(h.states[-1]['status'], 'in_progress')
        self.assertIn('coverage', h.states[-1]['reason'])
        self.assertEqual([t.timeframe for t in h.syncs[0].targets], ['5m', '1h'])
        self.assertTrue(h.syncs[0].remove_missing)
        self.assertTrue(h.syncs[0].wait_for_warm)
        self.assertEqual(h.reads[0]['symbol'], 'MNQ')
        self.assertIsNone(h.reads[0]['limit'])
        self.assertLess(h.reads[0]['start'], datetime.now(timezone.utc) - timedelta(days=40))

    async def test_covered_recovers_without_sync(self):
        h = Harness(bars(29))
        await h._recover_missing_market_data_subscriptions(44)
        self.assertEqual(h.states[-1]['status'], 'recovered')
        self.assertFalse(h.syncs)

    async def test_partial_then_warmed_rechecks(self):
        h = Harness(bars(3))
        self.assertFalse(await h._ensure_workflow_history_coverage(h.deployment))
        h.data = bars(29)
        self.assertTrue(await h._ensure_workflow_history_coverage(h.deployment))
        self.assertEqual(len(h.syncs), 1)

    async def test_dns_or_timeout_remains_retriable_not_recovered(self):
        for error in [OSError('Temporary failure in name resolution'), asyncio.TimeoutError()]:
            h = Harness(bars(1))
            h.sync_error = error
            await h._recover_missing_market_data_subscriptions(44)
            self.assertEqual(h.states[-1]['status'], 'in_progress')
            self.assertIsNotNone(h.states[-1]['nextAllowedAt'])
            self.assertEqual(h._queue_market_data_subscription_recovery(h.deployment), 'skipped_by_cooldown')
            h.sync_error = None
            h.data = bars(29)
            await h._recover_missing_market_data_subscriptions(44)
            self.assertEqual(h.states[-1]['status'], 'recovered')
            self.assertEqual(h.restarts, 0)

    async def test_running_task_dedup(self):
        h = Harness(bars(1))
        h._subscription_recovery_tasks[44] = asyncio.create_task(asyncio.sleep(0.05))
        self.assertEqual(h._queue_market_data_subscription_recovery(h.deployment), 'in_progress')
        self.assertFalse(h.syncs)
        await h._subscription_recovery_tasks[44]

    async def test_noncalendar_preserves_compiler_bar_requirement(self):
        h = Harness(bars(29), planner.HistoryRequirement.coerce({'barWarmup': 14}))
        self.assertTrue(await h._ensure_workflow_history_coverage(h.deployment))
        self.assertFalse(h.syncs)
        self.assertEqual(h.reads[-1]['limit'], 1002)
        h.data = bars(2)
        self.assertFalse(await h._ensure_workflow_history_coverage(h.deployment))

    async def test_normal_builder_keeps_freshness_and_positions_semantics(self):
        h = Harness(bars(29))
        h.workflow.nodes = h.workflow.nodes[:1]
        self.assertEqual(await h._build_workflow_runtime_inputs(workflow=h.workflow, deployment=h.deployment), {})

    async def test_new_bucket_rechecks_instead_of_cached_ready(self):
        h = Harness(bars(29))
        self.assertTrue(await h._ensure_workflow_history_coverage(h.deployment))
        h.data.append({'timestamp': (NOW + timedelta(minutes=5)).isoformat(), 'end': (NOW + timedelta(minutes=10)).isoformat()})
        self.assertFalse(await h._ensure_workflow_history_coverage(h.deployment))
        self.assertEqual(len(h.syncs), 1)
if __name__ == '__main__':
    unittest.main()
