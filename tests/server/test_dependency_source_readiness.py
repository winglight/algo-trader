import asyncio
from unittest.mock import AsyncMock

import pytest
from src.server.dependency_events import wait_for_dependency
from src.server.broker_switch import HttpBrokerSwitchControl
from tests.orders.test_options_journal_push import Signals, until


@pytest.mark.asyncio
@pytest.mark.parametrize('topic', ['service.registry', 'service.ready'])
async def test_gateway_observes_readiness_only_on_its_actual_dependency_changes(topic):
    signals,read = Signals(),AsyncMock(side_effect=[{'ready':False},{'ready':True}])
    task = asyncio.create_task(wait_for_dependency(read,lambda row:row['ready'],signals=signals,services={'orders'},timeout=.5))
    await until(lambda: read.await_count == 1)
    signals.queue.put_nowait([('service.registry','market-data'),('options.account','account')])
    await asyncio.sleep(.05)
    assert read.await_count == 1
    signals.queue.put_nowait([(topic,'orders')])
    assert await task == {'ready':True}
    assert read.await_count == 2 and signals.opens == 1


@pytest.mark.asyncio
async def test_readiness_deadline_and_missing_event_transport_never_requery():
    read = AsyncMock(return_value=False)
    with pytest.raises(TimeoutError):
        await wait_for_dependency(read,bool,signals=Signals(),services={'orders'},timeout=.03)
    assert read.await_count == 1
    with pytest.raises(TimeoutError):
        await wait_for_dependency(read,bool,timeout=30)
    assert read.await_count == 2


@pytest.mark.asyncio
async def test_adapter_selection_verifies_once_then_waits_for_actual_runner_restart():
    signals = Signals()
    control = HttpBrokerSwitchControl(broker_runner_url='http://runner',watchdog_url='http://watchdog',service_urls={},signals=signals)
    control._get = AsyncMock(side_effect=[{'profile_id':'previous'},{'profile_id':'selected'}])
    task = asyncio.create_task(control.verify_adapter('selected'))
    await until(lambda:control._get.await_count == 1)
    await asyncio.sleep(.05)
    control._get.assert_awaited_once()
    signals.queue.put_nowait([('runner.connection','*')])
    await task
    assert control._get.await_count == 2
