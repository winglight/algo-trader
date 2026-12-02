"""Daily loss uses realized PnL, with separate equity and total PnL evidence."""

import json
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.notification_localization import build_global_halt_localized_content

from tests.risk_service.test_account_identity_scope import runtime, snapshot


@pytest.mark.asyncio
async def test_vps_equity_move_clears_previous_false_halt_and_preserves_its_snapshot():
    actor = runtime()
    settings_key = 'risk:broker_account:settings:logical'
    settings = json.loads(actor._cache._manager.client.values[settings_key])
    settings['daily_max_loss'] = 280
    actor._cache._manager.client.values[settings_key] = json.dumps(settings)
    actor._publish_global_halt_notification = AsyncMock()
    first = snapshot('paper', 99138.62)
    first['metrics'] = {'NetLiquidation': 99138.62, 'RealizedPnL': 0, 'UnrealizedPnL': 213.37}
    await actor._update_drawdown_from_account_snapshot(first)
    historical = {'scope': 'daily', 'metrics': {'daily_pnl': -281.67, 'daily_pnl_basis': 'BROKER_DAILY_PNL'}}
    await actor._cache.set_daily_halt(True)
    await actor._cache.save_halt_snapshot(historical)
    last = snapshot('paper', 98800.62)
    last['metrics'].update(DailyPnL=-445.13, UnrealizedPnL=-445.13, RealizedPnL=0)
    last['updated_at'] = '2026-10-19T13:00:00+00:00'
    await actor._update_drawdown_from_account_snapshot(last)
    missing = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert missing['daily_halt'] is False
    assert missing['metrics']['daily_pnl'] is None
    assert missing['triggers']['daily_max_loss'] is None

    last['metrics']['RealizedPnLToday'] = 0
    await actor._update_drawdown_from_account_snapshot(last)
    result = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert result['daily_halt'] is False
    assert result['metrics']['daily_pnl'] == 0
    assert result['metrics']['broker_daily_pnl'] == -445.13
    assert result['metrics']['equity_change'] == -338
    assert result['metrics']['daily_pnl_basis'] == 'BROKER_REALIZED_PNL'
    assert await actor._cache.load_halt_snapshot() == historical
    actor._publish_global_halt_notification.assert_not_awaited()


@pytest.mark.asyncio
async def test_realized_daily_loss_at_limit_triggers_even_with_positive_total_pnl():
    actor = runtime()
    settings_key = 'risk:broker_account:settings:logical'
    settings = json.loads(actor._cache._manager.client.values[settings_key])
    settings['daily_max_loss'] = 280
    actor._cache._manager.client.values[settings_key] = json.dumps(settings)
    actor._publish_global_halt_notification = AsyncMock()
    observation = snapshot('paper', 99138.62)
    observation['metrics'].update(DailyPnL=100, RealizedPnLToday=-280)
    observation['realized_pnl_observed_at'] = '2026-10-19T11:59:50+00:00'
    await actor._update_drawdown_from_account_snapshot(observation)
    result = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert result['daily_halt'] is True
    trigger = result['trigger_snapshot']['metrics']
    assert trigger['daily_pnl'] == -280
    assert trigger['broker_daily_pnl'] == 100
    assert trigger['equity_change'] == 0
    assert trigger['daily_pnl_date'] == '2026-10-19'
    assert trigger['daily_pnl_timezone'] == 'America/New_York'
    assert trigger['daily_pnl_last_observed_at'] == observation['realized_pnl_observed_at']
    assert trigger['daily_pnl_basis'] == 'BROKER_REALIZED_PNL'
    _, notification_metrics = await actor._build_halt_notification_payload('daily', None)
    localized = build_global_halt_localized_content(symbol='daily', metrics=notification_metrics)
    assert 'Daily realized PnL -280.00' in localized['en']['message']
    assert '当日已实现盈亏 -280.00' in localized['zh']['message']

    equity_only = snapshot('paper', 99125)
    equity_only['updated_at'] = '2026-10-19T13:00:00+00:00'
    equity_only['metrics'].pop('DailyPnL')
    await actor._update_drawdown_from_account_snapshot(equity_only)
    current = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert current['metrics']['daily_pnl'] == -280
    assert current['trigger_snapshot']['metrics'] == trigger
    stale = {**equity_only, 'realized_pnl_observed_at': '2026-10-19T11:59:00+00:00'}
    stale['metrics']['RealizedPnLToday'] = 0
    await actor._update_drawdown_from_account_snapshot(stale)
    assert (await actor.describe_halt_status(_preserve_bound_scope=True))['metrics']['daily_pnl'] == -280


@pytest.mark.asyncio
async def test_prior_day_sample_and_unscoped_realized_value_do_not_count_as_today():
    actor = runtime()
    old = snapshot('paper', 99138.62)
    old['metrics'].update(DailyPnL=-400, RealizedPnLToday=0)
    await actor._update_drawdown_from_account_snapshot(old)
    assert (await actor.describe_halt_status(_preserve_bound_scope=True))['metrics']['daily_pnl'] == 0
    next_day = snapshot('paper', 98800.62)
    next_day['updated_at'] = '2026-10-20T12:00:00+00:00'
    next_day['metrics']['RealizedPnLToday'] = -300
    next_day['realized_pnl_observed_at'] = old['updated_at']
    await actor._update_drawdown_from_account_snapshot(next_day)
    next_day['metrics'] = {'NetLiquidation': 98800.62, 'RealizedPnL': -300}
    next_day.pop('realized_pnl_observed_at')
    await actor._update_drawdown_from_account_snapshot(next_day)
    result = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert result['metrics']['daily_pnl'] is None
    assert result['metrics']['daily_pnl_basis'] == 'UNAVAILABLE'
    assert result['metrics']['loss_streak_days'] == 0
    assert result['daily_halt'] is False
