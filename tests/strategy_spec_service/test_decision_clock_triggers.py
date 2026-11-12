from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from src.strategy_spec_service.service import StrategySpecService
from tests.strategy_spec_service.test_timeframe_contract import bundle_for


@pytest.mark.asyncio
@pytest.mark.parametrize('primary', ['1m', '5m'])
async def test_context_streams_do_not_trigger_full_strategy_calculation(primary):
    bundle = bundle_for(['1m', '5m'], primary=primary)
    bindings = [{'subscriptionId': f'MNQ|bar_{t}', 'symbol': 'MNQ', 'stream': 'bars', 'timeframe': t}
                for t in ('1m', '5m')]
    deployment = {'deployment_id': 16, 'version_id': 1, 'status': 'running',
                  'subscription_bindings': bindings, 'runtime_state': {}}
    repo = SimpleNamespace(get_deployment=AsyncMock(return_value=deployment),
                           get_version_bundle=AsyncMock(return_value=bundle))
    service = StrategySpecService(repository=repo)
    now = datetime.now(timezone.utc)
    async def bars(**kwargs):
        minutes = int(kwargs['timeframe'].removesuffix('m'))
        return [{'symbol': 'MNQ', 'timestamp': (now-timedelta(minutes=minutes+1)).isoformat(),
                 'end': (now-timedelta(minutes=1)).isoformat(), 'is_closed': True}]
    reader = AsyncMock(side_effect=bars)
    service._history_bar_cache = SimpleNamespace(read_bars=reader)
    channels = await service._bar_wakeup_channels_for_deployment(16)
    # Context notifications can retry an unprocessed primary whose inputs were
    # late; they must not execute another completed primary decision.
    assert channels == ['market.bar-MNQ-1m', 'market.bar-MNQ-5m']
    pending = await service._resolve_pending_bar_triggers(deployment=deployment, bundle=bundle)
    assert [r['timeframe'] for r in pending] == [primary]
    assert [r.kwargs['timeframe'] for r in reader.await_args_list] == [primary]
    deployment['runtime_state'] = {'lastProcessedBarTimestamps': {f'MNQ|bar_{primary}': pending[0]['timestamp']}}
    assert await service._resolve_pending_bar_triggers(deployment=deployment, bundle=bundle) == []
    # Auxiliary subscriptions remain available to the full input/history loader.
    assert deployment['subscription_bindings'] == bindings and len(bindings) == 2


def test_legacy_declared_graph_clock_selects_primary_without_source_order_guessing():
    from tests.strategy_spec_service.test_timeframe_contract import legacy_clock_bundle
    bundle = legacy_clock_bundle()
    bindings = [{'stream': 'bars', 'timeframe': t} for t in ('1h', '5m')]
    assert StrategySpecService._decision_bar_bindings(bundle, bindings) == [bindings[1]]


def test_context_subscription_health_uses_actual_push_without_requiring_an_extra_decision():
    service = StrategySpecService()
    now = datetime.now(timezone.utc)
    context = {'stream': 'bars', 'subscriptionId': 'MNQ|bar_1m', 'symbol': 'MNQ', 'timeframe': '1m'}
    deployment = {'deployment_id': 16, 'subscription_bindings': [context],
        'runtime_state': {'primaryTimeframe': '5m', 'lastProcessedBarTimestamps': {
            'MNQ|bar_1m': (now-timedelta(minutes=4)).isoformat()}}}
    service._deployment_market_data_subscriptions_present = lambda *args, **kw: True
    service._market_data_snapshot_for_binding = lambda *args, **kw: {}
    service._extract_market_data_subscriber = lambda *args, **kw: {'pushed_at': now.isoformat()}
    service._snapshot_has_only_open_newer_bar = lambda *args, **kw: False
    service._history_snapshot_update_due = lambda *args, **kw: False
    service._bar_binding_update_due = lambda binding, *, reference_at, now: (now-reference_at).total_seconds() > 90
    assert service._deployment_market_data_subscriptions_current(deployment, snapshots={})
    deployment['runtime_state']['primaryTimeframe'] = '1m'
    assert not service._deployment_market_data_subscriptions_current(deployment, snapshots={})
