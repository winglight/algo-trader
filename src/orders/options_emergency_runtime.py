"""Emergency exits from committed orders, native quotes and exact deadlines."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.plan_streams import plan_market_changes, subscription_transport_failed
from ati_shared_sdk.common.options.residual import close_selection

from .options_emergency import retained, TERMINAL
from .options_ownership import rows
from .options_store import row

LOGGER = logging.getLogger(__name__)


class EmergencyRuntime:
    def __init__(self, service, signals, pubsub):
        self.service, self.signals, self.pubsub = service, signals, pubsub
        self.states, self.jobs, self.monitors, self.timers = {}, {}, {}, {}
        self.pending, self.fired = set(), set()
        self.queue = asyncio.Queue()
        self.tasks = set()
        self.lease_locks = {}

    def spawn(self, operation):
        task = asyncio.create_task(operation)
        self.tasks.add(task)
        def finished(done):
            self.tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                exc = done.exception()
                LOGGER.error('Emergency source task failed', exc_info=(type(exc), exc, exc.__traceback__))
        task.add_done_callback(finished)
        return task

    def enqueue(self, identity):
        if identity not in self.pending:
            self.pending.add(identity)
            if identity not in self.jobs:
                self.queue.put_nowait(identity)

    def schedule(self, identity, kind, at):
        key, token = (identity, kind), (identity, kind, at)
        existing = self.timers.get(key)
        if existing is not None and existing[0] == at:
            return
        if existing is not None:
            existing[1].cancel()
        if token in self.fired:
            self.timers.pop(key, None)
            return
        def reached():
            self.timers.pop(key, None)
            self.fired.add(token)
            if kind in {'lease_renewal','lease_expiry'}:
                self.spawn(self.renew(identity))
            else:
                self.enqueue(identity)
        self.timers[key] = (at, asyncio.get_running_loop().call_later(
            max(0, (at-datetime.now(timezone.utc)).total_seconds())+.001, reached))

    async def track(self, state):
        identity = state.lease.protection_session_id
        previous = self.states.get(identity)
        if previous is not None and previous.request.command_id == state.request.command_id and previous.resource_version > state.resource_version:
            return
        if previous is not None and previous.request.command_id != state.request.command_id:
            await self.drop(identity)
        if state.phase != 'ACTIVE':
            await self.drop(identity)
            return
        self.states[identity] = state
        expires = utc_datetime(state.lease.expires_at)
        self.schedule(identity, 'lease_renewal', expires-timedelta(seconds=5))
        self.schedule(identity, 'lease_expiry', expires+timedelta(microseconds=1))
        if state.details.close_authorization is not None:
            self.schedule(identity, 'command_expiry', utc_datetime(state.details.close_authorization.command.expires_at))
        details, desired, spec = state.details, None, None
        working = details.orders_evidence is not None and any(item.order_group.status not in TERMINAL for item in details.orders_evidence.groups)
        authority = details.close_authorization
        needs_price = authority is None or utc_datetime(authority.command.expires_at) <= datetime.now(timezone.utc)
        if not working and needs_price and any(item.signed_contracts for item in details.session.actual_legs):
            legs, _, _ = close_selection(details, residual=True)
            spec = details.spec.model_copy(update={'legs':legs, 'bindings':[item for item in details.spec.bindings
                if item.leg_id in {leg.leg_id for leg in legs}]})
            desired = digest([leg.model_dump(mode='json') for leg in legs])
        current = self.monitors.get(identity)
        if current is not None and (current[0] != desired or current[1].done()):
            current[1].cancel()
            await asyncio.gather(current[1], return_exceptions=True)
            self.monitors.pop(identity, None)
        if desired is not None and identity not in self.monitors:
            self.monitors[identity] = (desired, self.spawn(self.watch(identity, spec)))

    async def watch(self, identity, spec):
        failures = 0
        while identity in self.states:
            source = None
            try:
                source = plan_market_changes(self.service.market, spec, self.pubsub,
                    owner_id='emergency_'+uuid4().hex, purpose='PROTECTION')
                times = {}
                async for kind, quote in source:
                    at = utc_datetime(quote.quote_at)
                    if at >= times.get(quote.canonical_id, at):
                        times[quote.canonical_id] = at
                    if (set(times) == {leg.contract.contract_id for leg in spec.legs}
                        and all(0 <= (datetime.now(timezone.utc)-value).total_seconds()*1000 <= spec.entry_policy.max_quote_age_ms for value in times.values())
                        and (max(times.values())-min(times.values())).total_seconds()*1000 <= spec.entry_policy.max_leg_skew_ms):
                        self.enqueue(identity)
                    failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.warning('Emergency price source awaits recovery: %s', getattr(exc, 'code', type(exc).__name__))
                if not subscription_transport_failed(exc):
                    return
            finally:
                if source is not None:
                    await source.aclose()
            await asyncio.sleep(min(30, .5*2**min(failures,6)))
            failures += 1

    async def renew(self, identity):
        async with self.lease_locks.setdefault(identity, asyncio.Lock()):
            if identity not in self.states:
                return
            try:
                current = self.states[identity]
                expired = utc_datetime(current.lease.expires_at) <= datetime.now(timezone.utc)
                renewed = await self.service.heartbeat(current)
                await self.track(renewed)
                if expired or renewed.lease.guardian_epoch != current.lease.guardian_epoch:
                    self.enqueue(identity)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception('Emergency lease command awaits expiry or another source event')

    async def process(self, identity):
        try:
            while identity in self.pending and identity in self.states:
                self.pending.discard(identity)
                state = self.states[identity]
                try:
                    current = await self.service.get(identity, state.request.context)
                    if current is None or current.phase != 'ACTIVE':
                        await self.drop(identity)
                        return
                    try:
                        await self.service.advance(current)
                    except Exception as exc:
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        from ati_shared_sdk.common.options.errors import OptionDomainError
                        if isinstance(exc, OptionDomainError):
                            latest = await self.service.get(identity, current.request.context)
                            if latest is not None and latest.phase == 'ACTIVE':
                                await self.service.save(latest, latest.details, reason=exc.code)
                        else:
                            raise
                    latest = await self.service.get(identity, current.request.context)
                    if latest is not None:
                        await self.track(latest)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception('Emergency session awaits another committed source: %s', identity)
        finally:
            self.jobs.pop(identity, None)

    async def inputs(self):
        while True:
            identity = await self.queue.get()
            if identity in self.states and identity not in self.jobs:
                self.jobs[identity] = self.spawn(self.process(identity))

    async def sync(self, keys=None):
        after, found = '', set()
        async with self.service.sessions() as session:
            head = await row(session, "SELECT MAX(active_session_id) AS head FROM option_emergency_exit WHERE phase='ACTIVE'", {})
        through = head['head'] or ''
        while True:
            async with self.service.sessions() as session:
                values = await rows(session, """SELECT * FROM option_emergency_exit WHERE phase='ACTIVE'
                    AND active_session_id>:after AND active_session_id<=:through
                    ORDER BY active_session_id LIMIT 100""", dict(after=after, through=through))
            for record in values:
                try:
                    state = retained(record)
                    identity = state.lease.protection_session_id
                    if keys is None or account_key(state.request.context) in keys:
                        found.add(identity)
                        await self.track(state)
                        self.enqueue(identity)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception('Emergency record awaits corrected retained evidence: %s', record['active_session_id'])
            if len(values) < 100:
                break
            after = values[-1]['active_session_id']
        for identity, state in list(self.states.items()):
            if identity not in found and (keys is None or account_key(state.request.context) in keys):
                await self.drop(identity)

    async def drop(self, identity):
        self.states.pop(identity, None)
        self.pending.discard(identity)
        monitor = self.monitors.pop(identity, None)
        if monitor is not None:
            monitor[1].cancel()
            await asyncio.gather(monitor[1], return_exceptions=True)
        for key, (_, timer) in list(self.timers.items()):
            if key[0] == identity:
                timer.cancel()
                self.timers.pop(key, None)

    async def run(self):
        consumer = asyncio.create_task(self.inputs())
        try:
            await run_change_worker(self.signals, self.sync,
                topics={'orders.options.emergency.command','orders.options.facts','orders.options.state',
                        'orders.options.context','runner.options.context','runner.options.financial'},
                registry_services={'broker-runner','account','market-data'}, logger=LOGGER)
        finally:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            for _, timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
            tasks = list(self.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
