import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from src.account.service import AccountDataService, PositionSnapshot
from src.account.config import AccountServiceSettings
from tests.test_account_service_refresh_budget import _AlwaysReadyMarketDataHelper


@pytest.mark.asyncio
async def test_silent_price_expires_once_and_read_or_heartbeat_cannot_start_a_recovery_poll():
    helper = _AlwaysReadyMarketDataHelper()
    service = AccountDataService(AccountServiceSettings(market_data_stale_after_seconds=.1), ib_client_factory=None)
    service.configure_market_data_helper(helper, owner_id='account')
    service._market_data_subscription_open = lambda *args: (True, None)
    position = PositionSnapshot(account='a', contract_id=1, symbol='SPY', sec_type='STK', exchange='SMART', currency='USD',
        position=1, avg_cost=500, price_scale=1, price_scale_source='test', local_symbol='SPY')
    await service._sync_price_state((position,))
    service._start_market_data_resync_loop()
    try:
        await asyncio.sleep(.14)
        assert helper.ensure_calls == 2
        for kind in ('READ', 'CACHED'):
            await service._apply_price_update('SPY', dict(symbol='SPY', contract_id=1, price=501,
                observed_at=datetime.now(timezone.utc).isoformat(), delivery_kind=kind))
        await service._apply_price_update('SPY', dict(symbol='SPY', contract_id=1, price=501,
            observed_at=datetime.now(timezone.utc).isoformat(), heartbeat=True))
        await asyncio.sleep(.14)
        assert helper.ensure_calls == 2
        await service._apply_price_update('SPY', dict(symbol='SPY', contract_id=1, price=502,
            observed_at=datetime.now(timezone.utc).isoformat(), delivery_kind='PUSH'))
        await asyncio.sleep(.14)
        assert helper.ensure_calls == 3
        await asyncio.sleep(.14)
        assert helper.ensure_calls == 3
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_expired_request_is_obsolete_if_a_fresh_native_price_arrives_before_recovery():
    service = AccountDataService(AccountServiceSettings(market_data_stale_after_seconds=.1), ib_client_factory=None)
    position = PositionSnapshot(account='a', contract_id=1, symbol='SPY', sec_type='STK', exchange='SMART', currency='USD',
        position=1, avg_cost=500, price_scale=1, price_scale_source='test', local_symbol='SPY')
    service._price_deadlines.positions({'SPY':(position,)})
    try:
        await asyncio.sleep(.12)
        assert service._price_deadlines.pending
        service._price_deadlines.pushed(position, 'SPY', datetime.now(timezone.utc))
        assert not service._price_deadlines.pending and not service._price_deadlines.is_expired('SPY')
        service._price_deadlines.positions({})
        assert not service._price_deadlines.timers and not service._price_deadlines.sources
    finally:
        service._price_deadlines.close()


@pytest.mark.asyncio
async def test_failed_expiry_recovery_waits_for_an_actual_source_instead_of_a_retry_timer():
    helper = _AlwaysReadyMarketDataHelper()
    helper.ensure_subscription = AsyncMock(side_effect=ConnectionError('Unavailable Market source'))
    service = AccountDataService(AccountServiceSettings(market_data_stale_after_seconds=.1), ib_client_factory=None)
    service.configure_market_data_helper(helper, owner_id='account')
    service._market_data_subscription_open = lambda *args: (True, None)
    position = PositionSnapshot(account='a', contract_id=1, symbol='SPY', sec_type='STK', exchange='SMART', currency='USD',
        position=1, avg_cost=500, price_scale=1, price_scale_source='test', local_symbol='SPY')
    await service._sync_price_state((position,))
    service._start_market_data_resync_loop()
    try:
        await asyncio.sleep(.15)
        assert helper.ensure_subscription.await_count == 2
        await asyncio.sleep(1.1)
        assert helper.ensure_subscription.await_count == 2
        await service._sync_price_state((position,))  # A fresh native/explicit position source can retry once.
        assert helper.ensure_subscription.await_count == 3
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_actual_market_dependency_replacement_replays_owned_subscriptions_once():
    from tests.orders.test_options_journal_push import until
    service = AccountDataService(AccountServiceSettings(market_data_stale_after_seconds=5), ib_client_factory=None)
    first, second = _AlwaysReadyMarketDataHelper(), _AlwaysReadyMarketDataHelper()
    service.configure_market_data_helper(first, owner_id='account')
    service._market_data_subscription_open = lambda *args: (True, None)
    position = PositionSnapshot(account='a', contract_id=1, symbol='SPY', sec_type='STK', exchange='SMART', currency='USD',
        position=1, avg_cost=500, price_scale=1, price_scale_source='test', local_symbol='SPY')
    await service._sync_price_state((position,))
    service._start_market_data_resync_loop()
    try:
        service.configure_market_data_helper(second, owner_id='account')
        await until(lambda: second.ensure_calls == 1)
        service.configure_market_data_helper(second, owner_id='account')
        for _ in range(20): await asyncio.sleep(0)
        assert second.ensure_calls == 1 and first.ensure_calls == 1
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_market_ready_recovers_failed_mnq_subscription_on_same_endpoint_once():
    import httpx
    from tests.orders.test_options_journal_push import Signals, until

    signals = Signals()
    service = AccountDataService(AccountServiceSettings(market_data_stale_after_seconds=60), ib_client_factory=None)
    helper = _AlwaysReadyMarketDataHelper()
    service.configure_market_data_helper(helper, owner_id='account')
    service._market_data_subscription_open = lambda *args: (True, None)
    position = PositionSnapshot(account='a', contract_id=42, symbol='MNQ', sec_type='FUT', exchange='CME',
        currency='USD', position=1, avg_cost=100, price_scale=1, price_scale_source='test', local_symbol='MNQZ6')
    task = asyncio.create_task(service.recover_failed_market_sources(signals))
    service._start_market_data_resync_loop()
    try:
        await until(lambda: signals.opens == 1)
        original = helper.ensure_subscription
        request = httpx.Request('POST', 'http://market/market/subscriptions/ensure')
        helper.ensure_subscription = AsyncMock(side_effect=httpx.HTTPStatusError(
            'invalid subscription', request=request, response=httpx.Response(422, request=request)))
        await service._sync_price_state((position,))
        assert service._market_data_failure_state == {'MNQ': 1}
        helper.ensure_subscription = original
        signals.queue.put_nowait([('service.ready', 'orders')])
        await asyncio.sleep(.03)
        assert helper.ensure_calls == 0
        signals.queue.put_nowait([('service.ready', 'market-data')])
        await until(lambda: helper.ensure_calls == 1)
        args, kwargs = helper.ensure_requests[0]
        assert args[1] == 'MNQ' and kwargs['metadata']['contract_id'] == 42
        assert kwargs['metadata']['local_symbol'] == 'MNQZ6'
        assert service._market_data_failure_state == {}
        signals.queue.put_nowait([('service.ready', 'market-data')])
        await asyncio.sleep(.03)
        assert helper.ensure_calls == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.shutdown()
