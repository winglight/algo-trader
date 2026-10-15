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
