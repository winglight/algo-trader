"""The loss guard explains its equity basis independently of broker realized PnL."""

import json
from unittest.mock import AsyncMock

import pytest

from tests.risk_service.test_account_identity_scope import runtime, snapshot


@pytest.mark.asyncio
async def test_equity_loss_trigger_retains_its_original_basis_after_current_pnl_changes():
    actor = runtime()
    settings_key = 'risk:broker_account:settings:logical'
    settings = json.loads(actor._cache._manager.client.values[settings_key])
    settings['daily_max_loss'] = 180
    actor._cache._manager.client.values[settings_key] = json.dumps(settings)
    actor._publish_global_halt_notification = AsyncMock()
    first = snapshot('paper', 96133.79)
    first['metrics']['RealizedPnL'] = 0
    await actor._update_drawdown_from_account_snapshot(first)
    last = snapshot('paper', 95928.68)
    last['metrics']['RealizedPnL'] = 0
    last['updated_at'] = '2026-10-19T13:00:00+00:00'
    await actor._update_drawdown_from_account_snapshot(last)
    result = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert result['daily_halt'] is True
    assert result['metrics']['daily_pnl'] == pytest.approx(-205.11)
    assert result['metrics']['daily_pnl_basis'] == 'EQUITY_CHANGE'
    assert result['metrics']['broker_daily_pnl'] == 0
    trigger = result['trigger_snapshot']['metrics']
    assert trigger['opening_equity'] == 96133.79
    assert trigger['latest_equity'] == 95928.68
    assert trigger['daily_pnl_date'] == '2026-10-19'
    assert trigger['daily_pnl_timezone'] == 'America/New_York'
    assert trigger['daily_pnl_first_observed_at'] == first['updated_at']
    assert trigger['daily_pnl_last_observed_at'] == last['updated_at']
    assert trigger['daily_pnl_basis'] == 'EQUITY_CHANGE'
    # Subsequent observations can change the live metric, never the captured
    # evidence explaining a previously issued halt notification.
    await actor._cache.record_daily_equity(date_key='2026-10-19', equity=96133.79,
        observed_at=actor._coerce_timestamp('2026-10-19T14:00:00Z'), broker_daily_pnl=0)
    current = await actor.describe_halt_status(_preserve_bound_scope=True)
    assert current['metrics']['daily_pnl'] == 0
    assert current['trigger_snapshot']['metrics'] == trigger


@pytest.mark.asyncio
async def test_metadata_distinguishes_missing_pnl_from_zero_and_preserves_broker_fallback():
    actor = runtime()
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='paper', broker_account_id='logical')
    assert (await actor._daily_pnl_details())['daily_pnl_basis'] == 'UNAVAILABLE'
    assert await actor._calculate_daily_pnl() == 0
    actor._cache.get_day_broker_pnl = AsyncMock(return_value=0)
    assert (await actor._daily_pnl_details())['daily_pnl_basis'] == 'BROKER_DAILY_PNL'
    assert await actor._calculate_daily_pnl() == 0
    actor._cache.get_day_equity_change = AsyncMock(return_value=-209.72)
    details = await actor._daily_pnl_details(daily_pnl=-205.11)
    assert details['daily_pnl_basis'] == 'UNAVAILABLE'
    assert details['opening_equity'] is None and details['equity_change'] is None
