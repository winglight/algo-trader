"""Daily loss uses the broker's daily PnL, with separate equity evidence."""

import json
from unittest.mock import AsyncMock

import pytest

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
    historical = {'scope': 'daily', 'metrics': {'daily_pnl': -338, 'daily_pnl_basis': 'EQUITY_CHANGE'}}
    await actor._cache.set_daily_halt(True)
    await actor._cache.save_halt_snapshot(historical)
    last = snapshot('paper', 98800.62)
    last['metrics'].pop('DailyPnL')
    last['updated_at'] = '2026-10-19T13:00:00+00:00'
    await actor._update_drawdown_from_account_snapshot(last)
    missing = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert missing['daily_halt'] is False
    assert missing['metrics']['daily_pnl'] is None
    assert missing['triggers']['daily_max_loss'] is None

    last['metrics']['DailyPnL'] = -17.38
    await actor._update_drawdown_from_account_snapshot(last)
    result = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert result['daily_halt'] is False
    assert result['metrics']['daily_pnl'] == -17.38
    assert result['metrics']['equity_change'] == -338
    assert result['metrics']['daily_pnl_basis'] == 'BROKER_DAILY_PNL'
    assert await actor._cache.load_halt_snapshot() == historical
    actor._publish_global_halt_notification.assert_not_awaited()


@pytest.mark.asyncio
async def test_broker_daily_loss_at_limit_triggers_with_its_own_observation_time():
    actor = runtime()
    settings_key = 'risk:broker_account:settings:logical'
    settings = json.loads(actor._cache._manager.client.values[settings_key])
    settings['daily_max_loss'] = 280
    actor._cache._manager.client.values[settings_key] = json.dumps(settings)
    actor._publish_global_halt_notification = AsyncMock()
    observation = snapshot('paper', 99138.62)
    observation['metrics']['DailyPnL'] = -280
    observation['daily_pnl_observed_at'] = '2026-10-19T11:59:50+00:00'
    await actor._update_drawdown_from_account_snapshot(observation)
    result = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert result['daily_halt'] is True
    trigger = result['trigger_snapshot']['metrics']
    assert trigger['daily_pnl'] == -280
    assert trigger['equity_change'] == 0
    assert trigger['daily_pnl_date'] == '2026-10-19'
    assert trigger['daily_pnl_timezone'] == 'America/New_York'
    assert trigger['daily_pnl_last_observed_at'] == observation['daily_pnl_observed_at']
    assert trigger['daily_pnl_basis'] == 'BROKER_DAILY_PNL'

    equity_only = snapshot('paper', 99125)
    equity_only['updated_at'] = '2026-10-19T13:00:00+00:00'
    equity_only['metrics'].pop('DailyPnL')
    await actor._update_drawdown_from_account_snapshot(equity_only)
    current = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert current['metrics']['daily_pnl'] == -280
    assert current['trigger_snapshot']['metrics'] == trigger


@pytest.mark.asyncio
async def test_prior_day_pnl_and_realized_only_value_do_not_replace_unknown_daily_pnl():
    actor = runtime()
    old = snapshot('paper', 99138.62)
    old['metrics']['DailyPnL'] = 0
    await actor._update_drawdown_from_account_snapshot(old)
    assert (await actor.describe_halt_status(_preserve_bound_scope=True))['metrics']['daily_pnl'] == 0
    next_day = snapshot('paper', 98800.62)
    next_day['updated_at'] = '2026-10-20T12:00:00+00:00'
    next_day['daily_pnl_observed_at'] = old['updated_at']
    await actor._update_drawdown_from_account_snapshot(next_day)
    next_day['metrics'] = {'NetLiquidation': 98800.62, 'RealizedPnLToday': -300}
    next_day.pop('daily_pnl_observed_at')
    await actor._update_drawdown_from_account_snapshot(next_day)
    result = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert result['metrics']['daily_pnl'] is None
    assert result['metrics']['daily_pnl_basis'] == 'UNAVAILABLE'
    assert result['daily_halt'] is False
