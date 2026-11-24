"""Market maintenance on native source changes and actual retained deadlines."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from time import monotonic

LOGGER = logging.getLogger(__name__)


class MarketDeadlines:
    def __init__(self, service):
        self.service = service
        self.changed = asyncio.Event()
        self.timers, self.pending, self.fired, self.origins = {}, {}, {}, {}
        self.retry = {}
        self.recovered_at = None

    def notify(self):
        self.changed.set()

    def reset(self):
        # A real connection recovery is a new transport opportunity; it does
        # not make any retained price newer or executable.
        self.fired.clear()
        self.origins.clear()
        self.recovered_at = datetime.now(timezone.utc)
        self.notify()

    def schedule(self, key, at, token, wanted):
        wanted.add(key)
        if self.fired.get(key) == token:
            return
        previous = self.timers.get(key)
        if previous is not None and previous[:2] == (at, token):
            return
        if previous is not None:
            previous[2].cancel()
        def reached():
            self.timers.pop(key, None)
            self.fired[key] = token
            self.pending[key] = token
            self.changed.set()
        self.timers[key] = (at, token, asyncio.get_running_loop().call_later(
            max(0, (at-datetime.now(timezone.utc)).total_seconds())+.001, reached))

    async def sync(self):
        from .service import _latest_price_effective_staleness_seconds
        now, wanted = datetime.now(timezone.utc), set()
        service = self.service
        async with service._subscriptions_lock:
            handles = dict(service._subscriptions)
            owners = {identity:{owner:list(state._references) for owner,state in values.items()}
                for identity,values in service._subscription_owners.items()}
            marks = {identity:dict(value) for identity,value in service._stream_push_marks.items()}
            passive = dict(service._passive_marks)
        ttl = max(0, float(getattr(service.settings, 'websocket_owner_ttl_seconds', 90) or 0))
        passive_ttl = max(0, float(getattr(service.settings, 'passive_config_ttl_seconds', 0) or 0))
        if ttl:
            for identity, values in owners.items():
                if identity not in handles:
                    continue
                for owner, attachments in values.items():
                    if owner.startswith('ws:'):
                        for index, attachment in enumerate(attachments):
                            at = attachment.last_seen_at+timedelta(seconds=ttl)
                            self.schedule(('owner',identity,owner,index), at, at, wanted)
        if passive_ttl:
            for identity, at in passive.items():
                if identity not in handles:
                    self.schedule(('passive',identity), at+timedelta(seconds=passive_ttl), at, wanted)
        for identity, handle in handles.items():
            states = service._subscription_owners.get(identity, {})
            if not states:
                continue
            for stream, enabled in service._monitored_streams_for_handle(handle, states).items():
                if not enabled:
                    continue
                paused, pause_seconds = service._live_market_data_paused(
                    symbol=handle.config.symbol, exchange=handle.config.exchange,
                    sec_type=handle.config.sec_type,
                    extended_hours=(stream in {'bars', 'latest_price'} and not handle.config.resolved_bar_use_rth(service.settings)),
                )
                bootstrap = service._bootstrap_tasks.get(identity)
                if (stream == 'bars' and bootstrap is not None and not bootstrap.done()
                        and handle.stream_started_at(stream) is None):
                    continue
                key = ('stream',identity,stream)
                origin = self.origins.get(key)
                if origin is None or origin[0] != id(handle):
                    started = handle.stream_started_at(stream)
                    initial = now-timedelta(seconds=max(0, monotonic()-started)) if started is not None else now
                    if self.recovered_at is not None:
                        initial = max(initial, self.recovered_at)
                    origin = self.origins[key] = (id(handle), initial)
                if paused:
                    next_open = now+timedelta(seconds=pause_seconds)
                    if next_open > origin[1]+timedelta(seconds=1):
                        origin = self.origins[key] = (id(handle), next_open)
                native_at = marks.get(identity, {}).get(stream)
                base = max(origin[1], native_at) if native_at is not None else origin[1]
                restarted_at = (
                    service._stream_restart_marks.get(identity, {}).get(stream)
                    if stream == 'bars' else None
                )
                if restarted_at is not None:
                    # Each actual recovery attempt gets its own native-data
                    # deadline, even when it reuses the same handle and no
                    # new push arrives. Do not consume the only deadline on
                    # the first failed attempt or immediately restart again.
                    base = max(base, restarted_at)
                payload = service._native_latest_price.get(identity) if stream == 'latest_price' else None
                timeout = service._stream_watchdog_timeout_seconds(handle, stream,
                    float(getattr(service.settings, 'stream_watchdog_timeout', 30) or 30), latest_price_payload=payload)
                # Source time, rather than cached publication/READ time, owns
                # the native price validity. The existing evaluator retains
                # warming and native calendar checks at the recovery boundary.
                age = _latest_price_effective_staleness_seconds(payload, now=now) if payload is not None else None
                at = base+timedelta(seconds=timeout)
                if age is not None and native_at is not None and native_at >= origin[1] and not paused and origin[1] <= now:
                    at = min(at, now+timedelta(seconds=timeout-age))
                token = (id(handle), native_at, origin[1], restarted_at)
                self.schedule(key, at, token, wanted)
        for key, (_, _, timer) in list(self.timers.items()):
            if key not in wanted:
                timer.cancel()
                self.timers.pop(key, None)
                self.pending.pop(key, None)
        for store in (self.fired, self.origins):
            for key in list(store):
                if key not in wanted:
                    store.pop(key, None)

    async def process(self):
        await self.sync()
        pending, self.pending = {**self.retry, **self.pending}, {}
        self.retry = {}
        try:
            if any(key[0] == 'owner' for key in pending):
                await self.service._cleanup_expired_websocket_owners()
            if any(key[0] == 'passive' for key in pending):
                await self.service._cleanup_passive_records()
            expired = {(key[1],key[2]) for key,token in pending.items()
                if key[0] == 'stream' and self.fired.get(key) == token and key not in self.timers
                and self.service._stream_push_marks.get(key[1],{}).get(key[2]) == token[1]}
            if expired:
                if self.service.change_signals is not None:
                    for identity, _ in expired:
                        for owner in self.service._subscription_owners.get(identity, {}):
                            self.service.change_signals.notify('market.subscription.lost', owner)
                await self.service._check_stream_activity(timeout_seconds=max(1,
                    float(getattr(self.service.settings, 'stream_watchdog_timeout',30) or 30)), allowed_streams=expired)
        except BaseException:
            self.retry.update(pending)
            raise
        if pending:
            await self.sync()

    async def run(self):
        self.notify()
        try:
            while not self.service._closing:
                await self.changed.wait()
                self.changed.clear()
                if self.service._closing:
                    return
                try:
                    await self.process()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception('Market deadline work awaits another actual source event')
        finally:
            for _, _, timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
