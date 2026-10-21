import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.options_service.application import create_app


class Changes:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.opened = False

    async def open(self):
        self.opened = True
        return self

    async def wait(self):
        return await self.queue.get()


def endpoint(feed, signals):
    events = SimpleNamespace(feed=feed, signals=signals)
    service = SimpleNamespace(repository=SimpleNamespace(events=events))
    app = create_app(service, jwt_secret='test-only', worker_enabled=False)
    return next(route.endpoint for route in app.routes if route.path == '/options-api/v1/events')


def user(seconds=60):
    return SimpleNamespace(username='alice', expires_at=datetime.now(timezone.utc)+timedelta(seconds=seconds))


@pytest.mark.asyncio
async def test_idle_and_other_subject_notifications_do_not_query_database():
    signals, reads = Changes(), []
    async def feed(subject, **query):
        assert signals.opened
        reads.append(query['cursor'])
        return {'items': [], 'next_cursor': query['cursor']}
    response = await endpoint(feed, signals)(cursor=0, limit=100, accept='text/event-stream',
        last_event_id=None, follow=True, user=user())
    pending = asyncio.create_task(anext(response.body_iterator))
    await asyncio.sleep(0)
    signals.queue.put_nowait([('options.local', 'bob')])
    signals.queue.put_nowait([('orders.fills', '*')])
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert reads == [0] and not pending.done()
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('topic', ['options.local', 'runtime.resync'])
async def test_commit_between_initial_read_and_blocking_wait_is_delivered(topic):
    signals, reads = Changes(), []
    async def feed(subject, **query):
        reads.append(query['cursor'])
        if len(reads) == 1:
            signals.queue.put_nowait([(topic, 'alice')])
            return {'items': [], 'next_cursor': 0}
        return {'items': [{'sequence': 1, 'event': {'event_type': 'command.start'}}], 'next_cursor': 1}
    response = await endpoint(feed, signals)(cursor=0, limit=100, accept='text/event-stream',
        last_event_id=None, follow=True, user=user())
    assert await asyncio.wait_for(anext(response.body_iterator), 1) == 'id: 1\nevent: option_event\ndata: {"event_type":"command.start"}\n\n'
    assert reads == [0, 0]
    await response.body_iterator.aclose()


@pytest.mark.asyncio
async def test_expired_authorization_closes_without_a_refresh_read():
    signals, reads = Changes(), []
    async def feed(subject, **query):
        reads.append(query['cursor'])
        return {'items': [], 'next_cursor': query['cursor']}
    response = await endpoint(feed, signals)(cursor=0, limit=100, accept='text/event-stream',
        last_event_id=None, follow=True, user=user(seconds=0.01))
    assert await asyncio.wait_for(anext(response.body_iterator), 1) == 'event: authorization_expired\ndata: {}\n\n'
    with pytest.raises(StopAsyncIteration):
        await anext(response.body_iterator)
    assert reads == [0]
