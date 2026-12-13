import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
from datetime import datetime, timezone

import pytest

from src.orders.cash_callback_settlement import CashCallbackSettlement
from src.orders.service import OrderExecutionService
from src.orders.config import OrdersServiceSettings
from tests.orders.test_status_event_dedupe import _build_record
from tests.orders.test_options_journal_push import Signals, until


def actor():
    signals = Signals()
    service = N(_exposure_admission=N(repository=N(sessions=None)), _guarded_runner_client=N(), _change_signals=signals)
    return CashCallbackSettlement(service), signals


@pytest.mark.asyncio
async def test_cash_reconciliation_waits_for_actual_commands_native_facts_and_context():
    worker, signals = actor()
    worker.tick = AsyncMock()
    task = asyncio.create_task(worker.run())
    try:
        await until(lambda: worker.tick.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert worker.tick.await_count == 1
        signals.queue.put_nowait([('options.account', 'account'), ('orders.options.state', 'account')])
        for _ in range(20):
            await asyncio.sleep(0)
        assert worker.tick.await_count == 1
        for index, topic in enumerate(('orders.cash.command', 'orders.cash.native', 'runner.options.financial', 'runner.options.context'), 2):
            signals.queue.put_nowait([(topic, 'account')])
            await until(lambda: worker.tick.await_count == index)
            worker.tick.assert_awaited_with({'account'})
        worker.tick.side_effect = ConnectionError('native unavailable')
        signals.queue.put_nowait([('runtime.resync', '*')])
        await until(lambda: worker.tick.await_count == 6)
        for _ in range(20):
            await asyncio.sleep(0)
        assert worker.tick.await_count == 6
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('flat', [False, True])
async def test_cash_replay_finishes_every_page_through_one_captured_head(flat):
    worker, _ = actor()
    calls = []
    async def page(target, after=0, *, after_order_id=None, through_order_id):
        cursor = after if after_order_id is None else after_order_id
        calls.append((cursor, through_order_id))
        return list(range(cursor+1, min(cursor+101, through_order_id+1)))
    worker.repository.pending = page
    values = [value for batch in [batch async for batch in worker.pages('target', 201,
        flat=N(candidates=page) if flat else None)] for value in batch]
    assert values == list(range(1, 202))
    assert calls == [(0, 201), (100, 201), (200, 201)]


@pytest.mark.asyncio
async def test_native_reconciliation_signal_is_independent_of_ui_event_flags_and_deduplicated():
    signals = N(notify=Mock())
    service = OrderExecutionService(object(), OrdersServiceSettings(enable_status_events=False, enable_fill_events=False),
        change_signals=signals)
    previous = _build_record()
    previous.execution_target_id = 'frozen-account'
    current = service._snapshot_order(previous)
    now = datetime.now(timezone.utc)
    await service._maybe_publish_status(current, now, False, None, previous_record=previous)
    signals.notify.assert_not_called()
    current.filled_quantity = 1
    await service._maybe_publish_status(current, now, True, None, previous_record=previous)
    signals.notify.assert_called_once_with('orders.cash.native', 'frozen-account')
    signals.notify.reset_mock()
    await service._maybe_publish_fill(current, now, 1, None)
    signals.notify.assert_called_once_with('orders.cash.native', 'frozen-account')
