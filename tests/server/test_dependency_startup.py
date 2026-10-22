import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import httpx
import pytest

from src.server.dependency_events import wait_for_dependency


@pytest.mark.asyncio
async def test_registration_before_http_listener_does_not_require_another_registration():
    read=AsyncMock(side_effect=[httpx.ConnectError('starting'),httpx.ConnectError('starting'),{'ready':True}])
    assert await wait_for_dependency(read,lambda v:v['ready'],timeout=2,startup_connect_grace=1)=={'ready':True}
    assert read.await_count==3


@pytest.mark.asyncio
async def test_reachable_unready_service_never_uses_connect_grace_to_pass_gate():
    read=AsyncMock(return_value={'ready':False})
    async def wait():
        await asyncio.sleep(1)
        return []
    cursor=N(wait=AsyncMock(side_effect=wait))
    signals=N(open=AsyncMock(return_value=cursor))
    with pytest.raises(TimeoutError):
        await wait_for_dependency(read,lambda v:v['ready'],signals=signals,timeout=.05,startup_connect_grace=1)
    assert read.await_count==1


@pytest.mark.asyncio
async def test_broker_refresh_handles_listener_binding_after_ten_seconds_without_another_registration():
    from src.server.broker_switch import HttpBrokerSwitchControl
    control = HttpBrokerSwitchControl(broker_runner_url='http://runner',watchdog_url='http://watchdog',service_urls={})
    loop = asyncio.get_running_loop()
    ready_at = loop.time()+10.1
    async def health(service):
        if loop.time()<ready_at:
            raise httpx.ConnectError('ASGI initialization has not bound its listener')
        return []
    control._health_blockers=health
    await control._wait_for_healthy('risk')
