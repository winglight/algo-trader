"""Committed deployment/position changes and the one-shot entry deadline."""
import asyncio
import weakref
from datetime import datetime, timezone


class DeploymentChanges:
    """In-process fallback for installations without the Redis event transport."""
    def __init__(self):
        self._cursors = weakref.WeakSet()

    async def open(self):
        cursor = _Cursor()
        self._cursors.add(cursor)
        return cursor

    def notify(self, topic, subject):
        for cursor in tuple(self._cursors):
            cursor.pending.add((topic, subject))
            cursor.changed.set()


class _Cursor:
    def __init__(self):
        self.pending = set()
        self.changed = asyncio.Event()

    async def wait(self):
        await self.changed.wait()
        hints, self.pending = self.pending, set()
        self.changed.clear()
        return hints


async def wait_for_deployment_change(cursor, deployment_id, *, deadline=None):
    timeout = None if deadline is None else max(0, (deadline - datetime.now(timezone.utc)).total_seconds())
    try:
        async with asyncio.timeout(timeout):
            while True:
                hints = await cursor.wait()
                if any(topic == 'runtime.resync' or topic == 'strategy_spec.deployment'
                       and subject in {str(deployment_id), '*'} for topic, subject in hints):
                    return True
    except TimeoutError:
        return False


def transport_failure(error):
    from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (OSError, TimeoutError, RedisConnectionError, RedisTimeoutError)):
            return True
        error = error.__cause__
    return False
