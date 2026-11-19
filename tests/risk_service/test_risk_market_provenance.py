"""Actual monitor and cached-summary consumers retain one price/event source."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import PriceState, RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['account', 'bar', 'tick'])
async def test_monitor_and_cached_summary_share_atomic_market_context(source):
    now = datetime.now(timezone.utc)
    bar_end = now-timedelta(minutes=5) if source == 'account' else now-timedelta(seconds=5)
    settings = RiskServiceSettings(price_ticker_stale_seconds=60, price_account_stale_seconds=60)
    store = RiskStateStore()
    positions = await store.update_positions({'updated_at': now.isoformat(), 'positions': [{
        'symbol': 'MES', 'position': 1, 'avg_cost': 100, 'account': 'test',
        'local_symbol': 'MESZ6', 'contract_id': 1}]})
    await store.update_price({'symbol': 'MES', 'local_symbol': 'MESZ6', 'contract_id': 1,
        'timestamp': bar_end.isoformat(), 'price': 101, 'open': 100, 'high': 102, 'low': 99,
        'volume': 10, 'averageVolume': 8, 'timeframe': '5m', 'price_source': 'bar_close',
        'bar_start': (bar_end-timedelta(minutes=5)).isoformat(), 'bar_end': bar_end.isoformat()})
    if source == 'account':
        await store.update_account_prices({'updated_at': now.isoformat(), 'positions': [{
            'symbol': 'MES', 'local_symbol': 'MESZ6', 'contract_id': 1, 'market_price': 105}]})
    elif source == 'tick':
        await store.update_price({'symbol': 'MES', 'local_symbol': 'MESZ6', 'contract_id': 1,
                                 'timestamp': now.isoformat(), 'price': 105})
    service = RiskService(settings, state_store=store)
    service.request_spec_position_management_refresh = lambda *_: None
    capture = AsyncMock(return_value=())
    service.evaluate_position = capture
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)
    price = await store.get_price('MES', local_symbol='MESZ6', contract_id=1)
    await monitor._evaluate_position(positions[0], price)
    await service._evaluate_cached_positions_for_exit_summary()
    assert capture.await_count == 2
    immediate, cached = [call.args[0] for call in capture.await_args_list]
    fields = ['market_price', 'market_timestamp', 'market_open', 'market_high', 'market_low',
              'market_volume', 'market_average_volume', 'market_bar_start', 'market_bar_end',
              'market_timeframe', 'is_bar_close', 'confirmed_timeframes']
    assert {name: getattr(immediate, name) for name in fields} == {name: getattr(cached, name) for name in fields}
    if source == 'bar':
        assert cached.market_price == 101
        assert cached.market_timestamp == cached.market_bar_end == bar_end
        assert cached.is_bar_close and cached.confirmed_timeframes == ('5m',)
        assert (cached.market_open, cached.market_high, cached.market_low) == (100, 102, 99)
    else:
        assert cached.market_price == 105
        assert cached.market_timestamp == now
        assert not cached.is_bar_close and cached.confirmed_timeframes == ()
        assert all(getattr(cached, name) is None for name in ['market_open', 'market_high', 'market_low',
            'market_volume', 'market_average_volume', 'market_bar_start', 'market_bar_end', 'market_timeframe'])


@pytest.mark.parametrize('is_bar_close', [False, True])
def test_holding_metrics_use_the_source_event_clock_and_repeat_identically(is_bar_close):
    now = datetime.now(timezone.utc)
    opened = now-timedelta(seconds=10_000)
    event_end = opened+timedelta(seconds=300)
    service = RiskService(RiskServiceSettings())
    service._spec_ee_runtime_timeframe_seconds = lambda _: 300
    context = PositionRiskContext(symbol='MES', quantity=1, avg_cost=100, market_price=101,
        market_timestamp=opened if is_bar_close else event_end,
        market_bar_start=opened if is_bar_close else None,
        market_bar_end=event_end if is_bar_close else None, is_bar_close=is_bar_close)
    for _ in range(3):
        assert service._spec_ee_holding_metrics(record=SimpleNamespace(), context=context, opened_at=opened) == (1, 300)


def test_closed_bar_missing_clock_cannot_fabricate_a_time_stop_duration():
    service = RiskService(RiskServiceSettings())
    service._spec_ee_runtime_timeframe_seconds = lambda _: 300
    context = PositionRiskContext(symbol='MES', quantity=1, avg_cost=100, market_price=101, is_bar_close=True)
    assert service._spec_ee_holding_metrics(record=SimpleNamespace(), context=context,
        opened_at=datetime.now(timezone.utc)-timedelta(hours=5)) == (0, None)


@pytest.mark.parametrize('source', ['ticker', 'account'])
def test_best_live_price_with_source_preserves_existing_price_selection(source):
    now = datetime.now(timezone.utc)
    price = PriceState(symbol='MES', latest_price=101, timestamp=now-timedelta(seconds=5),
                       account_price=105, account_timestamp=now if source == 'account' else now-timedelta(seconds=10))
    params = dict(now=now, ticker_stale_seconds=60, account_stale_seconds=60)
    selected, actual_source = price.best_live_price_with_source(**params)
    assert selected == price.best_live_price(**params)
    assert actual_source == source


@pytest.mark.asyncio
async def test_delayed_completed_bar_cannot_trigger_wall_clock_time_stop_but_fresh_event_can(monkeypatch):
    from tests.risk_service.test_spec_ee_arbitration import _OrdersClient, _time_stop_registry
    from src.risk_service.spec_runtime import SpecEEStateStore
    now = datetime.now(timezone.utc)
    opened = now-timedelta(seconds=10_000)
    orders = _OrdersClient([{'symbol': 'MNQ', 'side': 'BUY', 'filled_quantity': 1,
        'account': 'test', 'strategy': 'strategy-time', 'deployment_id': 9, 'executed_at': opened.isoformat()}])
    store = RiskStateStore()
    await store.update_positions({'positions': [{'symbol': 'MNQ', 'position': 1, 'avg_cost': 100, 'account': 'test'}]})
    registry = _time_stop_registry()
    # This case isolates the time stop; protective order handoff is exercised
    # separately and must not make the test depend on an Account service.
    registry.records_for_symbol('MNQ')[0].exit_engine_spec.strategy_ee_spec.layers.risk[0].enabled = False
    service = RiskService(RiskServiceSettings(), orders_client=orders, state_store=store,
        spec_runtime_registry=registry, spec_ee_state_store=SpecEEStateStore())
    monkeypatch.setattr(service, '_is_submission_market_open', lambda _: (True, None))
    monkeypatch.setattr(service, '_cancel_tracked_protective_stop', AsyncMock(return_value=(True, None)))
    delayed = PositionRiskContext(symbol='MNQ', account='test', quantity=1, avg_cost=100,
        market_price=99, market_timestamp=opened, market_bar_start=opened,
        market_bar_end=opened+timedelta(seconds=300), market_timeframe='5m', is_bar_close=True,
        confirmed_timeframes=('5m',))
    await service.evaluate_position(delayed)
    await service.evaluate_position(delayed)
    assert all(submission.ee_rule_id != 'time_stop.not_profitable' for submission in orders.submissions)
    current = PositionRiskContext(symbol='MNQ', account='test', quantity=1, avg_cost=100,
        market_price=99, market_timestamp=now, is_bar_close=False)
    await service.evaluate_position(current)
    exits = [submission for submission in orders.submissions if submission.ee_rule_id == 'time_stop.not_profitable']
    assert len(exits) == 1
    metadata = exits[0].raw_payload['metadata']
    assert 'time_stop.not_profitable' in exits[0].notes
    assert metadata['holding_bars'] == 33


def test_delayed_event_in_known_lifecycle_preserves_tight_stop_and_partial_marker():
    from tests.risk_service.test_spec_ee_arbitration import _time_stop_registry
    from src.risk_service.spec_runtime import SpecEEStateStore, evaluate_exit_v2
    record = _time_stop_registry().records_for_symbol('MNQ')[0]
    opened = datetime.now(timezone.utc)-timedelta(seconds=10_000)
    store = SpecEEStateStore()
    context = store.get_or_create(record=record, symbol='MNQ', quantity=1, avg_cost=100,
                                 side='long', position_opened_at=opened)
    context.state = 'PROTECTED'
    context.risk.initial_risk_points = 40
    context.risk.initial_stop_price = 60
    context.risk.current_stop_price = 105
    context.state_metrics.holding_seconds = 1000
    context.triggered_rules['partial:1.0'] = {'triggered': True}
    decision = evaluate_exit_v2(record=record, symbol='MNQ', quantity=1, avg_cost=100,
        side='long', market_price=110, state_store=store, position_opened_at=opened,
        holding_bars=1, holding_seconds=300, market_timestamp=opened+timedelta(seconds=300))
    retained = store.get_or_create(record=record, symbol='MNQ', quantity=1, avg_cost=100,
                                  side='long', position_opened_at=opened)
    assert retained is context
    assert retained.risk.current_stop_price == 105
    assert retained.triggered_rules['partial:1.0'] == {'triggered': True}
    assert decision['explanation']['holdingSeconds'] == 300  # Still the actual event clock.
