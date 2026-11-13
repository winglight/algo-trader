"""Producer Redis write -> actual gateway hook -> shared notification manager."""
import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest
from src.server.notifications import NotificationManager

# The app factory imports all trading services. Isolate the unchanged hook body
# without starting services or replacing its manager/identity implementation.
source = Path(__file__).parents[1] / 'src/server/application.py'
node = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_persist_forwarded_notification')
namespace = dict(FastAPI=Any, Any=Any, Mapping=Mapping, LOGGER=logging.getLogger(__name__))
exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), namespace)
forward = namespace['_persist_forwarded_notification']

class Redis:
    def __init__(self, events=()):
        self.rows = [json.dumps(e) for e in events]
        self.values = {}; self.pending = {}; self.writes = 0
        self.fail = False; self.fail_sent = False
    async def get_client(self): return self
    async def lrange(self, key, start, end):
        if self.fail: raise RuntimeError('unavailable')
        return self.rows[start:] if end == -1 else self.rows[start:end+1]
    async def get(self, key): return self.values.get(key)
    async def set(self, key, value, **kwargs):
        if kwargs.get('nx') and key in self.values: return False
        self.values[key] = value
        return True
    async def zadd(self, key, values, **kwargs):
        for k, v in values.items():
            if not kwargs.get('nx') or k not in self.pending: self.pending[k] = v
    async def zrem(self, key, member): self.pending.pop(member, None)
    async def zrangebyscore(self, key, minimum, maximum, **kwargs):
        return [k for k,v in self.pending.items() if v <= float(maximum)][:kwargs['num']]
    async def incr(self, key):
        self.values[key] = int(self.values.get(key, 0)) + 1
        return self.values[key]
    async def expire(self, key, ttl): return True
    async def eval(self, script, numkeys, *args):
        keys = args[:numkeys]; argv = args[numkeys:]
        if "redis.call('zscore'" in script:
            if argv[0] in self.pending: return 2
            if len(self.pending) >= argv[4]: return 0
            self.values.setdefault(keys[1], argv[1]); self.pending.setdefault(argv[0], argv[3])
            return 1
        if self.values.get(keys[0]) != argv[0]: return 0
        if "redis.call('set'" in script:
            if self.fail_sent and argv[1] == 'SENT': raise RuntimeError('receipt unavailable')
            self.values[keys[1]] = argv[1]
        else:
            self.values.pop(keys[1] if numkeys == 2 else keys[0], None)
        return 1
    def pipeline(self, **kwargs): return Pipeline(self)

class Pipeline:
    def __init__(self, redis): self.redis = redis; self.ops = []
    def set(self, *args, **kw): self.ops.append(('set', args, kw))
    def zadd(self, *args, **kw): self.ops.append(('zadd', args, kw))
    def lpush(self, key, value): self.redis.rows.insert(0, value); self.redis.writes += 1
    def ltrim(self, *args): pass
    def expire(self, *args): pass
    async def execute(self):
        for method, args, kw in self.ops: await getattr(self.redis, method)(*args, **kw)

class Dispatcher:
    def __init__(self): self.sent = []; self.calls = []; self.fail_channel = None
    async def dispatch(self, item): self.sent.append(item); return {}
    async def dispatch_channel(self, item, channel, **kwargs):
        self.calls.append(channel)
        if channel == self.fail_channel: return {'status': 'FAILED'}
        self.sent.append(item)
        return {'status': 'SENT'}

def event(id='sys:market-data:stale:MNQ', at='2026-11-13T04:45:04.123456+00:00'):
    return dict(id=id, created_at=at, message='MNQ latest price delayed 5.004 seconds', title='Latest price stale', category='system', level='warning', metadata={'subscription_id':'MNQ', 'deliveryChannels':['email']})

def app(redis, dispatcher):
    return SimpleNamespace(state=SimpleNamespace(notifications=NotificationManager(redis_manager=redis, dispatcher=dispatcher)))

@pytest.mark.asyncio
async def test_producer_persist_then_broadcast_does_not_insert_again():
    payload = event(); redis = Redis([payload]); dispatcher = Dispatcher()
    await forward(app(redis, dispatcher), 'notifications', payload)
    assert redis.writes == 0 and len(redis.rows) == 1
    assert dispatcher.sent[0].id == payload['id']
    assert dispatcher.sent[0].created_at.isoformat() == payload['created_at']

@pytest.mark.asyncio
async def test_repeated_event_multiple_gateway_replicas_dispatch_once():
    payload = event(); redis = Redis([payload]); dispatcher = Dispatcher()
    await asyncio.gather(*(forward(app(redis, dispatcher), 'notifications', payload) for _ in range(5)))
    assert redis.writes == 0 and len(dispatcher.sent) == 1

@pytest.mark.asyncio
async def test_distinct_events_same_text_same_time_remain_distinct():
    events = [event(id='sys:one'), event(id='sys:two')]
    redis = Redis(events); dispatcher = Dispatcher()
    for payload in events: await forward(app(redis, dispatcher), 'notifications', payload)
    assert len(redis.rows) == 2 and len(dispatcher.sent) == 2

@pytest.mark.asyncio
async def test_reused_recovery_id_later_occurrence_remains_distinct():
    events = [event(), event(at='2026-11-13T05:45:04.123456+00:00')]
    redis = Redis(events); dispatcher = Dispatcher()
    for payload in events: await forward(app(redis, dispatcher), 'notifications', payload)
    assert len(dispatcher.sent) == 2 and redis.writes == 0

@pytest.mark.asyncio
async def test_nonpersisted_legacy_event_still_creates_notification():
    redis = Redis(); dispatcher = Dispatcher()
    await forward(app(redis, dispatcher), 'notifications', event())
    assert redis.writes == 1 and len(dispatcher.sent) == 1

@pytest.mark.asyncio
async def test_identity_lookup_failure_does_not_create_duplicate():
    redis = Redis([event()]); redis.fail = True; dispatcher = Dispatcher()
    await forward(app(redis, dispatcher), 'notifications', event())
    assert redis.writes == 0 and not dispatcher.sent

@pytest.mark.asyncio
async def test_failed_channel_retried_by_outbox_not_successful_channel():
    from src.server.forwarded_notifications import retry_pending
    payload = event(); payload['metadata']['deliveryChannels'] = ['email', 'telegram']
    redis = Redis([payload]); dispatcher = Dispatcher(); dispatcher.fail_channel = 'telegram'
    instance = app(redis, dispatcher)
    await forward(instance, 'notifications', payload)
    assert dispatcher.calls == ['email', 'telegram'] and len(redis.pending) == 1
    redis.pending = {key: 0 for key in redis.pending}
    dispatcher.fail_channel = None
    await retry_pending(instance.state.notifications)
    assert dispatcher.calls == ['email', 'telegram', 'telegram']
    assert not redis.pending and redis.writes == 0

@pytest.mark.asyncio
async def test_claim_crash_before_send_recovers_after_lease_expiry():
    from src.server.forwarded_notifications import enqueue, retry_pending
    payload = event(); redis = Redis([payload]); dispatcher = Dispatcher()
    instance = app(redis, dispatcher); manager = instance.state.notifications
    occurrence = await enqueue(redis, manager._notification_from_payload(payload), 86400)
    key = f'notifications:forwarded:{occurrence}:email:processing'
    redis.values[key] = 'crashed-worker'
    await retry_pending(manager)
    assert not dispatcher.calls
    del redis.values[key]  # Redis lease expiry.
    redis.pending = {key: 0 for key in redis.pending}
    await retry_pending(manager)
    assert dispatcher.calls == ['email'] and not redis.pending

@pytest.mark.asyncio
async def test_sent_receipt_write_failure_retains_unknown_without_blind_resend():
    from src.server.forwarded_notifications import retry_pending
    payload = event(); redis = Redis([payload]); redis.fail_sent = True
    dispatcher = Dispatcher(); instance = app(redis, dispatcher)
    await forward(instance, 'notifications', payload)
    assert dispatcher.calls == ['email']
    assert 'UNKNOWN' in redis.values.values()
    redis.fail_sent = False; redis.pending = {key: 0 for key in redis.pending}
    await retry_pending(instance.state.notifications)
    assert dispatcher.calls == ['email']

@pytest.mark.asyncio
async def test_cancelled_inflight_send_releases_lease_but_preserves_unknown():
    started = asyncio.Event()
    class CancelDispatcher(Dispatcher):
        async def dispatch_channel(self, item, channel, **kwargs):
            started.set(); await asyncio.Event().wait()
    payload = event(); redis = Redis([payload]); instance = app(redis, CancelDispatcher())
    task = asyncio.create_task(forward(instance, 'notifications', payload))
    await started.wait(); task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert not any(key.endswith(':processing') for key in redis.values)
    assert 'UNKNOWN' in redis.values.values() and redis.pending

@pytest.mark.asyncio
async def test_broadcast_cannot_expand_persisted_delivery_channels():
    payload = event(); redis = Redis([payload]); dispatcher = Dispatcher()
    broadcast = {**payload, 'metadata': {'deliveryChannels': ['email', 'telegram']}}
    await forward(app(redis, dispatcher), 'notifications', broadcast)
    assert dispatcher.calls == ['email']

@pytest.mark.asyncio
async def test_retries_stop_at_attempt_limit_and_leave_diagnostic():
    from src.server.forwarded_notifications import retry_pending, MAX_ATTEMPTS
    payload = event(); redis = Redis([payload]); dispatcher = Dispatcher(); dispatcher.fail_channel = 'email'
    instance = app(redis, dispatcher)
    await forward(instance, 'notifications', payload)
    for _ in range(MAX_ATTEMPTS + 2):
        redis.pending = {key: 0 for key in redis.pending}
        await retry_pending(instance.state.notifications)
    assert len(dispatcher.calls) == MAX_ATTEMPTS and not redis.pending
    assert 'EXHAUSTED' in redis.values.values()

@pytest.mark.asyncio
async def test_expired_outbox_is_not_delivered():
    from src.server.forwarded_notifications import enqueue, retry_pending
    payload = event(); redis = Redis([payload]); dispatcher = Dispatcher(); instance = app(redis, dispatcher)
    await enqueue(redis, instance.state.notifications._notification_from_payload(payload), 86400)
    redis.values = {}  # Redis expiry of the bounded-age payload.
    await retry_pending(instance.state.notifications)
    assert not dispatcher.calls and not redis.pending and len(redis.rows) == 1

@pytest.mark.asyncio
async def test_full_queue_never_deletes_history_or_sends_unqueued_event():
    from src.server.forwarded_notifications import MAX_PENDING
    payload = event(); redis = Redis([payload]); dispatcher = Dispatcher()
    redis.pending = {str(i): 0 for i in range(MAX_PENDING)}
    await forward(app(redis, dispatcher), 'notifications', payload)
    assert len(redis.pending) == MAX_PENDING and not dispatcher.calls and len(redis.rows) == 1

@pytest.mark.asyncio
async def test_real_redis_lua_outbox_atomic_enqueue_and_channel_receipts():
    pytest.importorskip('lupa')
    fake = pytest.importorskip('fakeredis.aioredis')
    from src.server.forwarded_notifications import retry_pending, PENDING
    redis = fake.FakeRedis()
    async def get_client(): return redis
    payload = event(); payload['metadata']['deliveryChannels'] = ['email', 'telegram']
    await redis.lpush('notifications:system', json.dumps(payload))
    dispatcher = Dispatcher(); dispatcher.fail_channel = 'telegram'
    manager = NotificationManager(redis_manager=SimpleNamespace(get_client=get_client), dispatcher=dispatcher)
    instance = SimpleNamespace(state=SimpleNamespace(notifications=manager))
    try:
        await asyncio.gather(*(forward(instance, 'notifications', payload) for _ in range(5)))
        assert dispatcher.calls.count('email') == 1
        assert await redis.llen('notifications:system') == 1
        dispatcher.fail_channel = None
        keys = await redis.zrange(PENDING, 0, -1)
        for key in keys: await redis.zadd(PENDING, {key: 0})
        await retry_pending(manager)
        assert await redis.zcard(PENDING) == 0
        assert dispatcher.calls.count('email') == 1
        assert all([await redis.get(key) == b'SENT' for key in await redis.keys('*:state')])
    finally: await redis.aclose()

@pytest.mark.asyncio
@pytest.mark.parametrize('exception,expected', [
    ('ConnectTimeout', 'FAILED'), ('PoolTimeout', 'FAILED'),
    ('ReadTimeout', 'UNKNOWN'), ('WriteError', 'UNKNOWN'),
])
async def test_dispatcher_distinguishes_definite_failure_from_ambiguous_provider_result(exception, expected):
    import httpx
    from src.server.notification_settings import NotificationDispatcher
    settings = SimpleNamespace(telegram_enabled=True, telegram_bot_token='test', telegram_chat_id='test',
                               get_preferences=lambda _: SimpleNamespace(telegram=True))
    async def get_settings(): return settings
    dispatcher = NotificationDispatcher(SimpleNamespace(get_settings=get_settings), http_client=SimpleNamespace())
    async def failed(*args): raise getattr(httpx, exception)('synthetic')
    dispatcher._send_telegram = failed
    notification = NotificationManager._notification_from_payload(event())
    assert (await dispatcher.dispatch_channel(notification, 'telegram', classify_ambiguous=True))['status'] == expected
    assert (await dispatcher.dispatch_channel(notification, 'telegram'))['status'] == 'FAILED', 'legacy callers unchanged'

@pytest.mark.asyncio
async def test_retry_rechecks_current_opt_out_without_new_channel():
    import httpx
    from src.server.notification_settings import NotificationDispatcher
    from src.server.forwarded_notifications import retry_pending
    settings = SimpleNamespace(telegram_enabled=True, telegram_bot_token='test', telegram_chat_id='test',
                               get_preferences=lambda _: SimpleNamespace(telegram=True))
    async def get_settings(): return settings
    dispatcher = NotificationDispatcher(SimpleNamespace(get_settings=get_settings), http_client=SimpleNamespace())
    sends = []
    async def failed(*args): sends.append('telegram'); raise httpx.ConnectTimeout('not connected')
    dispatcher._send_telegram = failed
    payload = event(); payload['metadata']['deliveryChannels'] = ['telegram']
    redis = Redis([payload]); instance = app(redis, dispatcher)
    await forward(instance, 'notifications', payload)
    assert sends == ['telegram'] and redis.pending
    settings.telegram_enabled = False
    redis.pending = {key: 0 for key in redis.pending}
    await retry_pending(instance.state.notifications)
    assert sends == ['telegram'] and not redis.pending
    assert 'BLOCKED' in redis.values.values() or 'UNAVAILABLE' in redis.values.values()
