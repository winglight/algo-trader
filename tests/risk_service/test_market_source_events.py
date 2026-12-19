import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.market_runtime import MarketSubscriptionRuntime
from tests.orders.test_options_journal_push import Signals, until


@pytest.mark.asyncio
async def test_risk_waits_for_owned_loss_or_dependency_and_never_retries_business_failure():
    service = RiskService(RiskServiceSettings())
    service._market_data_owner_id = 'risk-service'
    service.recover_market_data_subscriptions = AsyncMock(side_effect=RuntimeError('unavailable'))
    signals = Signals()
    runtime = MarketSubscriptionRuntime(service, signals)
    task = asyncio.create_task(runtime.run())
    try:
        await until(lambda: service.recover_market_data_subscriptions.await_count == 1)
        signals.queue.put_nowait([('market.subscription.lost','account'), ('options.local','*')])
        await asyncio.sleep(.04)
        assert service.recover_market_data_subscriptions.await_count == 1
        for index, hints in enumerate((
            [('market.subscription.lost','risk-service')],
            [('service.registry','market-data')],
            [('service.ready','market-data')],
            [('runner.connection', '*')],
            [('runner.options.context','current-profile')],
            [('runtime.resync','*')],
        ),2):
            signals.queue.put_nowait(hints)
            await until(lambda: service.recover_market_data_subscriptions.await_count == index)
        await asyncio.sleep(.04)
        assert service.recover_market_data_subscriptions.await_count == 7
        assert signals.opens == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_risk_uses_one_real_market_open_deadline_without_a_background_health_scan():
    service = RiskService(RiskServiceSettings())
    service.recover_market_data_subscriptions = AsyncMock(return_value=True)
    configured = AsyncMock()
    service._market_closed_until['SPY'] = datetime.now(timezone.utc)+timedelta(milliseconds=30)
    runtime = MarketSubscriptionRuntime(service, None, configured=configured)
    task = asyncio.create_task(runtime.run())
    try:
        await until(lambda: service.recover_market_data_subscriptions.await_count == 2)
        await asyncio.sleep(.05)
        assert service.recover_market_data_subscriptions.await_count == 2
        assert configured.await_count == 2
        assert not runtime.timers
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_real_target_change_during_inflight_restore_is_not_lost():
    service = RiskService(RiskServiceSettings())
    entered, release = asyncio.Event(), asyncio.Event()
    async def capture(**kwargs):
        entered.set()
        await release.wait()
        return True
    service.recover_market_data_subscriptions = AsyncMock(side_effect=capture)
    service._subscription_refresh_requested = True
    task = asyncio.create_task(service._run_subscription_refresh_loop())
    await entered.wait()
    service._subscription_refresh_requested = True
    release.set()
    await task
    assert service.recover_market_data_subscriptions.await_count == 2


@pytest.mark.asyncio
async def test_market_readiness_only_announced_once_after_recovery():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from src.market_data.routes.system import health

    signals = Mock()
    service = SimpleNamespace(health_snapshot=AsyncMock(return_value={
        'ib_connected': True, 'ib_connection_required': True, 'stale_stream_count': 0}))
    state = SimpleNamespace(market_data_service=service, readiness_signals=signals)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    assert (await health(request)).status_code == 503
    signals.notify.assert_not_called()
    state.market_data_query = object()
    for _ in range(2):
        assert (await health(request)).status_code == 200
    signals.notify.assert_called_once_with('service.ready', 'market-data')
