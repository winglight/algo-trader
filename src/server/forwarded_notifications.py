"""Durable delivery of already-persisted producer notifications.

The producer owns notification history. This outbox owns only channel delivery,
never creates a new notification ID, and never backfills old notification rows.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from uuid import uuid4

LOG = logging.getLogger(__name__)
PENDING = 'notifications:forwarded:pending'
MAX_PENDING = 1000
MAX_AGE_SECONDS = 900
MAX_ATTEMPTS = 5

COMMIT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  redis.call('set', KEYS[2], ARGV[2], 'EX', ARGV[3]);
  return 1
else return 0 end
"""
UNLOCK = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
else return 0 end
"""

async def enqueue(client, notification, ttl):
    occurrence = hashlib.sha256(f'{notification.id}\n{notification.created_at.isoformat()}'.encode()).hexdigest()
    key = f'notifications:forwarded:{occurrence}:payload'
    # Bound queue size and age atomically. Duplicates never extend payload age.
    admitted = await client.eval(
        "if redis.call('zscore', KEYS[1], ARGV[1]) then return 2 end; "
        "if redis.call('zcard', KEYS[1]) >= tonumber(ARGV[5]) then return 0 end; "
        "redis.call('set', KEYS[2], ARGV[2], 'EX', ARGV[3], 'NX'); "
        "redis.call('zadd', KEYS[1], 'NX', ARGV[4], ARGV[1]); return 1",
        2, PENDING, key, occurrence, json.dumps(notification.to_dict()),
        min(ttl, MAX_AGE_SECONDS), time.time(), MAX_PENDING,
    )
    if admitted == 2:
        return None  # Already scheduled, preserve its backoff and attempt budget.
    if not admitted:
        LOG.error('Forwarded notification queue full occurrence=%s; history retained', occurrence)
        return None
    return occurrence

async def deliver(client, dispatcher, notification, occurrence, ttl):
    requested = notification.metadata.get('deliveryChannels')
    channels = {'telegram', 'email'}
    if isinstance(requested, (list, tuple, set)):
        channels &= {str(channel).lower() for channel in requested}
    retry = False
    for channel in sorted(channels):
        state_key = f'notifications:forwarded:{occurrence}:{channel}:state'
        lease_key = f'notifications:forwarded:{occurrence}:{channel}:processing'
        if await client.get(state_key):
            continue  # SENT, disabled, or UNKNOWN requiring operator reconciliation.
        token = uuid4().hex
        if not await client.set(lease_key, token, nx=True, ex=30):
            retry = True
            continue
        try:
            if await client.get(state_key):
                continue
            attempts_key = f'notifications:forwarded:{occurrence}:{channel}:attempts'
            attempts = await client.incr(attempts_key)
            await client.expire(attempts_key, ttl)
            if attempts > MAX_ATTEMPTS:
                await client.eval(COMMIT, 2, lease_key, state_key, token, 'EXHAUSTED', ttl)
                LOG.error('Forwarded delivery exhausted occurrence=%s channel=%s', occurrence, channel)
                continue
            # Write an ambiguity marker before contacting an external provider.
            # If the process disappears or receipt persistence fails after send,
            # automatic replay must not risk sending the same channel twice.
            if not await client.eval(COMMIT, 2, lease_key, state_key, token, 'UNKNOWN', ttl):
                retry = True
                continue
            outcome = await asyncio.wait_for(dispatcher.dispatch_channel(notification, channel, classify_ambiguous=True), timeout=15)
            status = outcome.get('status')
            if status in {'SENT', 'BLOCKED', 'UNAVAILABLE'}:
                # Record each success before attempting the next channel.
                committed = await client.eval(COMMIT, 2, lease_key, state_key, token, status, ttl)
                if not committed:
                    raise RuntimeError('notification_delivery_receipt_lease_lost')
            elif status == 'UNKNOWN':
                LOG.error('Forwarded delivery UNKNOWN occurrence=%s channel=%s; reconciliation required', occurrence, channel)
            elif status == 'FAILED':
                # dispatch_channel explicitly reports FAILED: safe to retry it,
                # unlike a timeout/cancellation with unknown provider outcome.
                await client.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then "
                    "return redis.call('del', KEYS[2]) else return 0 end",
                    2, lease_key, state_key, token,
                )
                retry = True
            else:
                LOG.error('Unexpected delivery status occurrence=%s channel=%s; UNKNOWN retained', occurrence, channel)
        except asyncio.CancelledError:
            LOG.warning('Forwarded delivery UNKNOWN after cancellation occurrence=%s channel=%s', occurrence, channel)
            raise
        except Exception:
            retry = True
            LOG.exception('Forwarded delivery incomplete occurrence=%s channel=%s', occurrence, channel)
        finally:
            try:
                await client.eval(UNLOCK, 1, lease_key, token)
            except Exception:
                # Preserve cancellation even when Redis is unavailable during
                # shutdown. The short lease expires without an unsafe unlock.
                LOG.warning('Forwarded delivery lease release failed occurrence=%s channel=%s', occurrence, channel, exc_info=True)
    if retry:
        await client.zadd(PENDING, {occurrence: time.time() + 30})
    else:
        await client.zrem(PENDING, occurrence)

async def retry_pending(manager):
    """Only outbox entries, not historical notifications, are retried."""
    if manager._redis_manager is None or manager._dispatcher is None:
        return
    client = await manager._redis_manager.get_client()
    occurrences = await client.zrangebyscore(PENDING, '-inf', time.time(), start=0, num=20)
    for raw in occurrences:
        occurrence = raw.decode() if isinstance(raw, bytes) else str(raw)
        payload = await client.get(f'notifications:forwarded:{occurrence}:payload')
        if payload is None:
            LOG.warning('Forwarded notification expired occurrence=%s; history retained', occurrence)
            await client.zrem(PENDING, occurrence)
            continue
        notification = manager._notification_from_payload(json.loads(payload))
        await deliver(client, manager._dispatcher, notification, occurrence, manager._system_ttl_seconds)

async def retry_worker(app):
    while True:
        try:
            await retry_pending(app.state.notifications)
        except Exception:
            LOG.exception('Forwarded notification retry unavailable')
        await asyncio.sleep(5)
