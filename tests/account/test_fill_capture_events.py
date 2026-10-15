import asyncio
from unittest.mock import AsyncMock

import pytest

from src.account.service import AccountDataService
from src.account.config import AccountServiceSettings
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_new_fills_during_native_capture_coalesce_to_one_following_capture_without_cancelling_original():
    service = AccountDataService(AccountServiceSettings(fill_event_refresh_debounce_seconds=0), ib_client_factory=None)
    release = asyncio.Event()
    cancelled = []
    async def capture():
        try:
            await release.wait()
            return 'account', ()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
    service._refresh_with_timeout = AsyncMock(side_effect=capture)
    service._publish = AsyncMock()
    service._schedule_fill_refresh(symbol='MNQ')
    await until(lambda: service._refresh_with_timeout.await_count == 1)
    original = service._orders_fill_refresh_task
    try:
        for _ in range(20): service._schedule_fill_refresh(symbol='MES')
        assert service._orders_fill_refresh_task is original and not cancelled
        release.set()
        await original
        assert service._refresh_with_timeout.await_count == 2 and service._publish.await_count == 2
        assert not cancelled
    finally:
        await service._stop_orders_fill_listener()


@pytest.mark.asyncio
async def test_failed_fill_capture_never_retries_after_a_delay_and_new_fill_wakes_it():
    service = AccountDataService(AccountServiceSettings(fill_event_refresh_debounce_seconds=0), ib_client_factory=None)
    service._refresh_with_timeout = AsyncMock(return_value=None)
    service._schedule_fill_refresh(symbol='MNQ')
    await service._orders_fill_refresh_task
    await asyncio.sleep(.1)
    service._refresh_with_timeout.assert_awaited_once()
    service._schedule_fill_refresh(symbol='MNQ')
    await service._orders_fill_refresh_task
    assert service._refresh_with_timeout.await_count == 2
