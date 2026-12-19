import asyncio
from unittest.mock import AsyncMock
import pytest
from src.server.service_status_events import run_service_status_events
from tests.orders.test_options_journal_push import Signals,until


@pytest.mark.asyncio
async def test_status_refresh_waits_for_actual_topology_or_connection_and_ignores_price_outputs():
    signals,refresh = Signals(),AsyncMock()
    task = asyncio.create_task(run_service_status_events(None,refresh,signals=signals))
    try:
        await until(lambda:refresh.await_count == 1)
        signals.queue.put_nowait([('options.account','account'),('orders.cash.record','1')])
        await asyncio.sleep(.04)
        assert refresh.await_count == 1
        for expected,topic in enumerate(('service.registry','service.ready','runner.connection','runtime.resync'),2):
            signals.queue.put_nowait([(topic,'*')])
            await until(lambda:refresh.await_count == expected)
        await asyncio.sleep(.04)
        assert refresh.await_count == 5
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_orders_health_recovers_selected_page_after_early_registration():
    from types import SimpleNamespace
    from fastapi import FastAPI
    import httpx
    from src.orders.routes.system import router
    from tests.test_server_orders_query_stream import setup

    broadcaster, client, hub = setup()
    broadcaster.set_client_query('one', {'scope': 'active', 'page': 2, 'query_id': 'selected'})
    read = client.list_orders.side_effect
    client.list_orders.side_effect = ConnectionError('Orders starting')
    with pytest.raises(ConnectionError):
        await broadcaster.publish_snapshot_to_client('one')
    signals, refresh = Signals(), AsyncMock()
    app = FastAPI()
    app.include_router(router)
    app.state.resources = SimpleNamespace(redis_manager=object(), database_factory=None)
    app.state.readiness_signals = SimpleNamespace(
        notify=lambda topic, subject: signals.queue.put_nowait([(topic, subject)]))
    task = asyncio.create_task(run_service_status_events(
        None, refresh, signals=signals, orders_ready=broadcaster.orders_ready))
    try:
        await until(lambda: refresh.await_count == 1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://orders') as api:
            assert (await api.get('/healthz')).json()['status'] == 'degraded'
            signals.queue.put_nowait([('service.ready', 'risk')])
            await until(lambda: refresh.await_count == 2)
            assert not broadcaster._refresh_trigger.is_set()
            app.state.redis_client = object()
            client.list_orders.side_effect = read
            for _ in range(2):
                assert (await api.get('/healthz')).json()['status'] == 'ok'
            await until(lambda: refresh.await_count == 3)
            assert broadcaster._refresh_trigger.is_set()
            await broadcaster._publish_snapshot({})
            assert hub.send_direct.call_args.args[1]['payload']['orders'][0]['id'] == 'active-2'
            assert signals.queue.empty()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
