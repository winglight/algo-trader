import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
import httpx
from fastapi import FastAPI

from src.risk_service.global_state import GlobalRiskRuntime
from src.risk_service.config import RiskServiceSettings
from src.orders.models import OrderQuery
from src.orders.repository import OrderRepository
from src.orders.routes.orders import router
from tests.orders.test_options_journal_push import until
from tests.risk_service.test_options_runtime_events import Signals


def runtime():
    return GlobalRiskRuntime(RiskServiceSettings(), N(), N(), N(), signals=Signals())


@pytest.mark.asyncio
async def test_global_risk_only_reads_orders_after_actual_financial_settings_or_dependency_events():
    actor = runtime()
    actor._evaluate_loss_streak_trades, actor._arm_weekend_close = AsyncMock(), AsyncMock()
    task = asyncio.create_task(actor._global_inputs())
    try:
        await until(lambda: actor.signals.reads == 1)
        for _ in range(20): await asyncio.sleep(0)
        actor._evaluate_loss_streak_trades.assert_awaited_once()
        actor.signals.notify('risk.global.progress')
        actor.signals.notify('options.account')
        await until(lambda: actor.signals.reads == 3)
        assert actor._evaluate_loss_streak_trades.await_count == 1
        for index, topic in enumerate(('orders.cash.native', 'orders.options.facts', 'risk.global.settings', 'risk.global.scope'), 2):
            actor.signals.notify(topic)
            await until(lambda: actor._evaluate_loss_streak_trades.await_count == index)
        actor._evaluate_loss_streak_trades.side_effect = ConnectionError('unavailable')
        actor.signals.notify('risk.global.dependency')
        await until(lambda: actor._evaluate_loss_streak_trades.await_count == 6)
        for _ in range(20): await asyncio.sleep(0)
        assert actor._evaluate_loss_streak_trades.await_count == 6
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await actor.stop()


@pytest.mark.asyncio
async def test_loss_streak_drains_a_captured_account_scope_and_discards_results_if_connection_scope_changes():
    actor = runtime()
    actor._account_identity = ('opaque-adapter', 'one-account')
    actor._cache = N(active_scope=AsyncMock(return_value='account:canonical'), set_loss_streak_trades=AsyncMock())
    actor._evaluate_daily_halt = AsyncMock()
    pages = [[{'realized_pnl':-1}]*100, [{'realized_pnl':-2}, {'realized_pnl':1}]]
    actor._orders_client.list_orders = AsyncMock(side_effect=[{'items':page} for page in pages])
    await actor._evaluate_loss_streak_trades()
    actor._cache.set_loss_streak_trades.assert_awaited_once_with(101)
    calls = actor._orders_client.list_orders.await_args_list
    assert [call.args[0]['page'] for call in calls] == [1,2]
    assert all(call.args[0]['account']=='one-account' for call in calls)
    assert len({call.args[0]['end'] for call in calls}) == 1
    async def switched(*args):
        actor._account_identity = ('opaque-adapter','another-account')
        return {'items':[{'realized_pnl':-3}]}
    actor._orders_client.list_orders.side_effect = switched
    actor._cache.set_loss_streak_trades.reset_mock()
    await actor._evaluate_loss_streak_trades()
    actor._cache.set_loss_streak_trades.assert_not_awaited()


@pytest.mark.asyncio
async def test_weekend_close_arms_one_policy_deadline_and_disabling_policy_cancels_it(monkeypatch):
    actor = runtime()
    from src.risk_service import global_state as module
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026,10,16,19,tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(module, 'datetime', Clock)
    settings = N(weekend_force_close=True)
    actor._cache = N(load_settings=AsyncMock(return_value=settings), active_scope=AsyncMock(return_value='account:a'),
        get_weekend_force_close_token=AsyncMock(return_value=None))
    try:
        await actor._arm_weekend_close()
        timer = actor._weekend_timer
        await actor._arm_weekend_close()
        assert actor._weekend_timer is timer
        assert actor._weekend_deadline[1] == datetime(2026,10,16,19,30,tzinfo=timezone.utc)
        settings.weekend_force_close = False
        await actor._arm_weekend_close()
        assert timer.cancelled() and actor._weekend_timer is None
    finally:
        await actor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('available', [True, False])
async def test_orders_list_enforces_exact_account_or_returns_no_rows_when_old_schema_lacks_scope(available):
    repo = OrderRepository(lambda: None)
    repo._get_available_columns = AsyncMock(return_value={'account'} if available else set())
    sql, params = await repo._build_filters(OrderQuery(account='one-account'))
    if available:
        assert 'account = ?' in sql and 'one-account' in params
    else:
        assert '1=0' in sql


@pytest.mark.asyncio
async def test_orders_http_passes_exact_account_filter_to_repository():
    repo = N(list=AsyncMock(return_value=[]), count=AsyncMock(return_value=0))
    app = FastAPI()
    app.state.order_repository = repo
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://orders') as client:
        result = await client.get('/orders', params={'account':'one-account'})
    assert result.status_code == 200
    assert repo.list.await_args.args[0].account == 'one-account'
