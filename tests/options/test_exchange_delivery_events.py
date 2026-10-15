import asyncio
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.options_service.exchange_runtime import LocalExchangeRuntime
from src.options_service.events import financial_round_state
from tests.options_change_fixture import MemoryChangeSignals
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_idle_outgoing_delivery_waits_for_commands_financial_facts_and_reconnect():
    signals = MemoryChangeSignals()
    service = N(repository=N(events=N(signals=signals)), delivery=N(run_once=AsyncMock()), research=N(run_once=AsyncMock(return_value=None)))
    actor = LocalExchangeRuntime(service)
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: service.research.run_once.await_count == 1)
        for topic in ('options.local', 'options.workspace', 'risk.options.state', 'research.delivery'):
            signals.notify(topic, 'unrelated')
        await asyncio.sleep(.03)
        assert service.research.run_once.await_count == 1
        signals.notify('options.exchange', 'owner')
        await until(lambda: service.research.run_once.await_count == 2)
        signals.notify('orders.options.facts', 'account')
        await until(lambda: service.research.run_once.await_count == 3)
        signals.notify('runtime.resync')
        await until(lambda: service.research.run_once.await_count == 4)
        assert service.delivery.run_once.await_count == 4
        service.delivery.run_once.assert_awaited_with(drain=True)
        service.research.run_once.assert_awaited_with(drain=True)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_quote_and_lease_observations_do_not_invalidate_financial_projections():
    initial = dict(state='ARMED', entry_counted=True, protection=dict(session=dict(status='ARMED',
        actual_legs=[dict(leg_id='L1', signed_contracts=1)], active_close_group_id=None,
        lease_expires_at='old'), last_evaluation=dict(evaluated_at='old', liquidation_value='1')))
    changed = deepcopy(initial)
    changed['protection']['session']['lease_expires_at'] = 'renewed'
    changed['protection']['last_evaluation'] = dict(evaluated_at='new', liquidation_value='2')
    assert financial_round_state(initial) == financial_round_state(changed)
    changed['protection']['session']['actual_legs'][0]['signed_contracts'] = 0
    assert financial_round_state(initial) != financial_round_state(changed)
