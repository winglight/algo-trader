import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.orders.options_group_service import OptionGroupService
from tests.orders.test_options_journal_push import Signals, until


@pytest.mark.asyncio
async def test_dispatcher_ignores_its_own_output_and_retries_only_on_independent_evidence():
    signals = Signals()
    service = OptionGroupService(N(sessions=None), guard=None, risk=None, signals=signals)
    service.run_once = AsyncMock()
    worker = asyncio.create_task(service.run())
    try:
        await until(lambda: service.run_once.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert service.run_once.await_count == 1
        signals.queue.put_nowait([('orders.options.state', 'account')])
        for _ in range(20):
            await asyncio.sleep(0)
        assert service.run_once.await_count == 1
        for i, topic in enumerate(('orders.options.dispatch', 'orders.options.facts', 'options.account'), 2):
            signals.queue.put_nowait([(topic, 'account')])
            await until(lambda: service.run_once.await_count == i)
            service.run_once.assert_awaited_with(account_keys={'account'}, drain=True)
        signals.queue.put_nowait([('runtime.resync', '*')])
        await until(lambda: service.run_once.await_count == 5)
        service.run_once.assert_awaited_with(account_keys=None, drain=True)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_recovery_preserves_cancel_first_order_and_drains_failed_command_pages_once():
    now = datetime(2026, 10, 16, 12)
    class Session:
        async def execute(self, *args):
            return N(mappings=lambda: N(first=lambda: {'now': now}))
    @asynccontextmanager
    async def sessions():
        yield Session()
    service = OptionGroupService(N(sessions=sessions), guard=None, risk=None)
    first = N(request=N(command_id='cancel-1'))
    second = N(request=N(command_id='cancel-2'))
    opening = N(order_group=N(order_group_id='opening'))
    cancel_cursor = (now, 'account', 'cancel-1')
    service.cancels.pending_page = AsyncMock(side_effect=[([(first, True)], cancel_cursor), ([(second, False)], None)])
    service.dispatches.pending_page = AsyncMock(return_value=([opening], None))
    seen = []
    async def cancel(command, *, recover):
        seen.append((command.request.command_id, recover))
        raise ConnectionError('native response unavailable')
    async def dispatch(command):
        seen.append(command.order_group.order_group_id)
    service.dispatch_cancel, service.dispatch = cancel, dispatch
    await service.run_once(account_keys={'account'}, drain=True)
    assert seen == [('cancel-1', True), ('cancel-2', False), 'opening']
    service.cancels.pending_page.assert_any_await(after=cancel_cursor, as_of=now, account_keys={'account'})
    assert service.cancels.pending_page.await_count == 2 and service.dispatches.pending_page.await_count == 1
