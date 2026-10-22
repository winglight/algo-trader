"""Native lifecycle/config notifications and consumed, one-shot deadlines."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.common.event_consumers import transport_failure
from ati_shared_sdk.common.runtime_control import DockerRuntimeController

LOGGER = logging.getLogger(__name__)


def _studio_source_container():
    return (os.getenv('STRATEGY_STUDIO_WORKER_SOURCE_CONTAINER') or
            'cloud-strategy-studio-service').strip()


class WatchdogEvents:
    def __init__(self, *, clock=lambda: datetime.now(timezone.utc)):
        self.clock = clock
        self.pending = defaultdict(set)
        self.changed = asyncio.Event()
        self.deadlines = {}
        self.consumed = {}
        self.tasks = []
        self.clients = []
        self.loop = asyncio.get_running_loop()

    def notify(self, kind, subject='*'):
        self.pending[kind].add(subject)
        self.changed.set()

    def notify_threadsafe(self, kind='audit', subject='*'):
        self.loop.call_soon_threadsafe(self.notify, kind, subject)

    def at(self, name, at):
        if at is None:
            self.deadlines.pop(name, None)
        elif self.consumed.get(name) != at:
            self.deadlines[name] = at
        self.changed.set()

    async def next(self):
        while True:
            now = self.clock()
            for name, at in list(self.deadlines.items()):
                if at <= now:
                    self.deadlines.pop(name)
                    self.consumed[name] = at
                    self.pending['deadline'].add(name)
            if self.pending:
                pending, self.pending = dict(self.pending), defaultdict(set)
                self.changed.clear()
                return pending
            self.changed.clear()
            delay = max(0, (min(self.deadlines.values())-now).total_seconds()) if self.deadlines else None
            try:
                async with asyncio.timeout(delay):
                    await self.changed.wait()
            except TimeoutError:
                pass

    def start(self, targets, *, gateway=None, worker_pool=False, redis_url=''):
        by_host = defaultdict(dict)
        for target in targets:
            if target.docker_container:
                by_host[target.docker_host or ''][target.docker_container] = target.name
        if gateway is not None and gateway.enabled:
            by_host[gateway.docker_host][gateway.container] = '@gateway'
        if worker_pool:
            # The pool is a dependent of Studio, even when no service target
            # happens to subscribe to the Docker daemon hosting its containers.
            source_host = next((target.docker_host or '' for target in targets
                                if target.docker_container == _studio_source_container()), '')
            pool_host = (os.getenv('STRATEGY_STUDIO_WORKER_DOCKER_HOST') or source_host).strip()
            by_host.setdefault(pool_host, {})
        for host, names in by_host.items():
            self.tasks.append(asyncio.create_task(self._docker(host, names, worker_pool)))
        if redis_url:
            from redis import asyncio as redis_asyncio
            client = redis_asyncio.from_url(redis_url, decode_responses=True, socket_timeout=None)
            self.clients.append(client)
            async def get_client(): return client
            self.tasks.append(asyncio.create_task(self._redis(ChangeSignals(SimpleNamespace(get_client=get_client)), targets, worker_pool)))
            self.tasks.append(asyncio.create_task(self._schedules(client)))
        self.notify('startup')

    async def _docker(self, host, names, worker_pool):
        def connected():
            for name in names.values():
                self.notify('gateway' if name == '@gateway' else 'services', name)
            if worker_pool:
                self.notify('worker-pool')
        async def consume():
            controller = DockerRuntimeController(host=host)
            async for event in controller.stream_events(on_connected=connected):
                actor = event.get('Actor') or {}
                name = str((actor.get('Attributes') or {}).get('name') or '').lstrip('/')
                action = str(event.get('Action') or event.get('status') or '')
                if action not in {'start', 'stop', 'die', 'destroy', 'oom', 'health_status: healthy', 'health_status: unhealthy'}:
                    continue
                if name in names:
                    target = names[name]
                    self.notify('gateway' if target == '@gateway' else 'services', target)
                    if action in {'die', 'oom', 'health_status: unhealthy'}:
                        self.notify('failure', target)
                if worker_pool and name.startswith(os.getenv('STRATEGY_STUDIO_WORKER_CONTAINER_PREFIX', 'cloud-strategy-studio-worker')+'-'):
                    self.notify('worker-pool')
                if (worker_pool and name == _studio_source_container()
                        and action in {'start', 'health_status: healthy'}):
                    # A coordinator restart changes the live runtime/env even
                    # when desired capacity and the workflow contract do not.
                    self.notify('worker-pool')
            raise ConnectionError('Docker event transport ended')
        await self._recover_transport(consume)

    async def _redis(self, signals, targets, worker_pool=False):
        names = {target.name.replace('_', '-'): target.name for target in targets}
        async def consume():
            cursor = await signals.open()
            self.notify('license')
            self.notify('schedules')
            self.notify('services')
            if worker_pool:
                self.notify('worker-pool')
            while True:
                for topic, subject in await cursor.wait():
                    if topic == 'runtime.resync':
                        self.notify('license')
                        self.notify('schedules')
                        self.notify('services')
                        if worker_pool:
                            self.notify('worker-pool')
                    elif topic == 'license.state':
                        self.notify('license')
                    elif topic == 'service.registry' and subject.replace('_', '-') in names:
                        self.notify('services', names[subject.replace('_', '-')])
                        if subject.replace('_', '-') == 'audit': self.notify('audit')
                    elif topic in {'runner.connection', 'runner.options.context'}:
                        if 'broker-runner' in names: self.notify('services', names['broker-runner'])
                    elif topic == 'watchdog.config' and subject in {'schedules', 'worker-pool', 'maintenance'}:
                        self.notify(subject)
        await self._recover_transport(consume)

    async def _schedules(self, client):
        channel = os.getenv('CLOUD_STUDIO_MARKET_DATA_EVENT_CHANNEL', 'cloud.studio_market_data.events')
        async def consume():
            async with client.pubsub() as pubsub:
                await pubsub.subscribe(channel)
                self.notify('schedules')
                async for message in pubsub.listen():
                    if message.get('type') != 'message': continue
                    try:
                        payload = json.loads(message['data'])
                    except (ValueError, TypeError):
                        LOGGER.warning('Rejected schedule notification')
                        continue
                    if isinstance(payload, dict) and payload.get('type') == 'schedule.published':
                        self.notify('schedules')
            raise ConnectionError('Schedule notification transport ended')
        await self._recover_transport(consume)

    async def _recover_transport(self, consume):
        failures = 0
        while True:
            try:
                await consume()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not transport_failure(exc):
                    LOGGER.exception('Watchdog source rejected; awaiting explicit restart')
                    return
                LOGGER.warning('Watchdog event transport disconnected', exc_info=True)
                await asyncio.sleep(min(30, .5 * 2 ** min(failures, 6)))
                failures += 1

    async def close(self):
        for task in self.tasks: task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for client in self.clients: await client.aclose()
