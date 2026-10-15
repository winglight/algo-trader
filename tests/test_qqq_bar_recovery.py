from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market_data import service as market_module
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService
from src.strategy_spec_service import service as spec_module
from src.strategy_spec_service.service import StrategySpecService


NOW = datetime(2026, 10, 15, 12, 43, tzinfo=timezone.utc)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


@pytest.mark.parametrize('extended_hours,paused', [(True, False), (False, True)])
def test_equity_bar_calendar_honors_extended_session(monkeypatch, extended_hours, paused):
    monkeypatch.setattr(market_module, 'datetime', Clock)
    service = MarketDataService(MarketDataServiceSettings())
    result, wait = service._live_market_data_paused(
        symbol='QQQ', exchange='SMART', sec_type='STK', extended_hours=extended_hours
    )
    assert result is paused
    if paused:
        assert wait == (datetime(2026, 10, 15, 13, 30, tzinfo=timezone.utc) - NOW).total_seconds()
    else:
        assert wait == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('use_rth', [False, True])
async def test_qqq_bar_watchdog_can_recover_in_the_requested_session(monkeypatch, use_rth):
    monkeypatch.setattr(market_module, 'datetime', Clock)
    service = MarketDataService(MarketDataServiceSettings(stream_watchdog_stale_restart_after_seconds=0))
    service._ib_client = SimpleNamespace(connection_state_snapshot=lambda: {'connected': True})
    config = MarketDataSubscription(symbol='QQQ', sec_type='STK', exchange='SMART',
                                   enable_bars=True, enable_dom=False, enable_ticker=False,
                                   enable_latest_price=False, bar_timeframe='5m', bar_use_rth=use_rth)
    handle = SimpleNamespace(config=config, stream_started_at=lambda _: monotonic() - 900)
    service._subscriptions[config.subscription_id] = handle
    service._subscription_owners[config.subscription_id] = {'spec-deployment:43': SimpleNamespace(dom=0, ticker=0, latest_price=0, bars=1)}
    service._stream_push_marks[config.subscription_id] = {'bars': NOW - timedelta(minutes=15)}
    service._restart_stream = AsyncMock()
    await service._check_stream_activity(timeout_seconds=30)
    if use_rth:
        service._restart_stream.assert_not_awaited()
    else:
        service._restart_stream.assert_awaited_once()
        assert service._restart_stream.await_args.args[1] == 'bars'


@pytest.mark.asyncio
@pytest.mark.parametrize('marker', ['missing', True, False])
async def test_cached_qqq_bar_closure_uses_boundaries_and_preserves_explicit_open_marker(monkeypatch, marker):
    monkeypatch.setattr(spec_module, 'datetime', Clock)
    service = StrategySpecService(repository=SimpleNamespace())
    bar = {'symbol': 'QQQ', 'timestamp': '2026-10-15T12:35:00+00:00'}
    if marker != 'missing':
        bar['is_closed'] = marker
    service._history_bar_cache.read_bars = AsyncMock(return_value=[bar, {'symbol': 'QQQ', 'timestamp': '2026-10-15T12:40:00+00:00'}])
    result = await service._load_pending_closed_cached_bars(symbol='QQQ', timeframe='5m', processed_at=None)
    if marker is False:
        assert result == []
    else:
        assert len(result) == 1
        assert result[0]['end'] == '2026-10-15T12:40:00+00:00'
        assert result[0]['is_closed'] is True
    assert await service._load_pending_closed_cached_bars(symbol='QQQ', timeframe='5m', processed_at=NOW - timedelta(minutes=3)) == []


@pytest.mark.asyncio
async def test_recovery_wakes_qqq_for_unmarked_backfilled_closed_bar(monkeypatch):
    monkeypatch.setattr(spec_module, 'datetime', Clock)
    service = StrategySpecService(repository=SimpleNamespace())
    service._history_bar_cache.read_bars = AsyncMock(return_value=[{'symbol': 'QQQ', 'timestamp': '2026-10-15T12:35:00+00:00'}])
    service._get_version_bundle_or_raise = AsyncMock(return_value=SimpleNamespace())
    service._ensure_runtime_task = AsyncMock()
    deployment = {'deployment_id': 43, 'version_id': 27, 'status': 'running',
                  'runtime_state': {'bootstrapEvaluatedAt': '2026-10-15T02:44:13+00:00'},
                  'subscription_bindings': [{'subscriptionId': 'QQQ|bar_5m', 'symbol': 'QQQ', 'stream': 'bars', 'timeframe': '5m'}]}
    assert await service._wake_deployment_runtime_for_pending_cached_bars(deployment)
    service._ensure_runtime_task.assert_awaited_once_with(43)
    assert service._deployment_wakeup_events[43].is_set()
