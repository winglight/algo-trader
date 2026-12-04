"""Acquire and replay broker evidence independently of HTTP readers."""

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
from zoneinfo import ZoneInfo

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerCapabilityError, BrokerConnectionError
from algo_trader_broker_sdk.options import ReconcileOptionsRequest
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_calendar import OptionCalendar
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.activity_backfill import ActivityBackfillRequest, ActivityInterpretRequest
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require

from .options_journal import _payload, _row
from .options_recovery import recovery_policy

LOGGER = logging.getLogger(__name__)
SCAN_PREFIX = "runner-auto:"
NY = ZoneInfo('America/New_York')


@lru_cache(maxsize=32)
def next_activity_report_at(trade_date):
    import exchange_calendars

    calendar = exchange_calendars.get_calendar('XNYS')
    next_day = datetime.fromisoformat(trade_date).date() + timedelta(days=1)
    report_day = calendar.date_to_session(next_day.isoformat(), direction='next').date()
    # IBKR daily activity statements are generally available by 05:00 ET.
    # https://www.interactivebrokers.com/support/faq/articles/locate-download-statement-27279116
    return datetime.combine(report_day, time(5, 15), NY).astimezone(timezone.utc)


class RunnerOptionActivityWorker:
    def __init__(self, runtime, backfill, interpreter, dispatch_repository):
        self.runtime, self.backfill, self.interpreter = runtime, backfill, interpreter
        self.dispatch_repository = dispatch_repository
        self._recovered_target = None
        self.replay_scope = None
        self.signals = getattr(getattr(runtime, 'journal', None), 'signals', None)
        self.timers, self.fired = {}, set()
        self.calendar_versions = {}

    async def _activity_request(self, target, *, through=None):
        # Reuse the immutable scan and durable page cursor after a restart.
        # Initial/current reads overlap one day; a long outage is caught up in
        # bounded daily windows, without dropping the intervening interval.
        async with self.backfill.sessions() as session:
            await self.backfill.journal._lock(session, target)
            clock = await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
            now = through or clock["now"].replace(tzinfo=timezone.utc)
            scan = await _row(session, """SELECT scan_key FROM broker_option_activity_scan
                WHERE account_key=:key AND scan_id LIKE :prefix
                ORDER BY created_at DESC, scan_id DESC LIMIT 1""",
                {"key": account_key(target), "prefix": SCAN_PREFIX + "%"})
            if scan is not None:
                scan = await self.backfill._scan(session, scan["scan_key"])
                query = _payload(scan["query_payload"])
                if not scan["pagination_exhausted"]:
                    return ActivityBackfillRequest(context=target, scan_id=scan["scan_id"],
                        range_start=query["range_start"], range_end=query["range_end"], page_budget=2)
                previous_end = utc_datetime(query["range_end"])
                if now <= previous_end:
                    return None
                start = previous_end - timedelta(days=1)
                end = min(now, previous_end + timedelta(days=1))
            else:
                start, end = now - timedelta(days=1), now
        return ActivityBackfillRequest(context=target, scan_id=SCAN_PREFIX + utc_string(end),
            range_start=utc_string(start), range_end=utc_string(end), page_budget=2)

    async def run_once(self, *, drain=False, acquire=True, keys=None, restore_schedule=False):
        target = await self.runtime.current_target()
        if target is None:
            self.replay_scope = None
            return None
        if keys is not None and account_key(target) not in keys and '*' not in keys:
            self.replay_scope = None
            return None
        scope = self.runtime.scope(target)
        adapter, verified = await self.runtime.current_account(scope)
        adapter.bind_option_account(verified)
        policy = recovery_policy(adapter, target)
        progress = {}
        if restore_schedule:
            await self.restore_calendar(target)
        try:
            if acquire and policy.mode == "ACTIVITY_PAGES":
                if drain:
                    async with self.backfill.sessions() as session:
                        through = (await _row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now'].replace(tzinfo=timezone.utc)
                    while True:
                        request = await self._activity_request(target, through=through)
                        if request is None:
                            break
                        result = progress['backfill'] = await self.backfill.collect(request, self.runtime)
                        if not result.pagination_exhausted:
                            # A malformed/cyclic page waits for a new source,
                            # rather than retrying the same evidence forever.
                            if 'ACTIVITY_PAGE_PENDING' not in result.unresolved_refs:
                                break
                        elif utc_datetime(request.range_end) >= through:
                            break
                else:
                    request = await self._activity_request(target)
                    if request is not None:
                        progress["backfill"] = await self.backfill.collect(request, self.runtime)
            elif acquire and policy.mode == "CALLBACK_RECONCILIATION":
                if self._recovered_target != target:
                    async def resolve_order(reference):
                        return await self.dispatch_repository.native_request(scope, reference)
                    # Existing native recovery routes each downloaded callback
                    # into the captured durable sink; it never sends an order.
                    progress["reconciliation"] = await adapter.reconcile_options(
                        ReconcileOptionsRequest(**dataclass_to_payload(scope), since=None, cursor=None),
                        resolve_order=resolve_order)
                    await self.runtime.guard(scope)
                    # Recover once per connection. Live order/execution
                    # callbacks own subsequent changes; repeatedly downloading
                    # the same completed orders bloats the durable journal and
                    # competes with current account/entry reads.
                    self._recovered_target = target
        except Exception:
            # Failed acquisition must not strand saved evidence. Cancellation
            # propagates directly so shutdown does not start more broker reads.
            await self._replay(target, adapter, progress, drain=drain)
            raise
        await self._replay(target, adapter, progress, drain=drain)
        if drain:
            self.replay_scope = (account_key(target), target.profile_id, adapter.adapter_id)
        return progress

    async def _replay(self, target, adapter, progress, *, drain=False):
        scope = self.runtime.scope(target)
        await self.runtime.guard(scope)
        if drain:
            async with self.backfill.sessions() as session:
                work_head = await _row(session, 'SELECT COALESCE(MAX(work_id),0) AS head FROM broker_option_activity_work WHERE account_key=:key', {'key':account_key(target)})
                raw_head = await _row(session, 'SELECT event_sequence AS head FROM broker_option_journal_account WHERE account_key=:key', {'key':account_key(target)})
            if recovery_policy(adapter, target).mode == 'ACTIVITY_PAGES':
                reset = True
                while True:
                    result = await self.interpreter.replay(ActivityInterpretRequest(context=target, limit=10), self.runtime,
                        through=work_head['head'], reset=reset)
                    progress['interpretation'] = result
                    reset = False
                    if result.attempted < 10:
                        break
            if self.runtime.normalizer is not None and raw_head is not None:
                reset = True
                while True:
                    count = await self.runtime.normalizer.replay(adapter, target, limit=100, through=raw_head['head'], reset=reset)
                    progress['normalized'] = count
                    reset = False
                    if count < 100:
                        break
        elif recovery_policy(adapter, target).mode == "ACTIVITY_PAGES":
            progress["interpretation"] = await self.interpreter.replay(
                ActivityInterpretRequest(context=target, limit=10), self.runtime)
        if not drain and self.runtime.normalizer is not None:
            progress["normalized"] = await self.runtime.normalizer.replay(adapter, target, limit=100)
        await self.runtime.guard(scope)

    def calendar_changed(self, target, calendar):
        if self.signals is None:
            return
        scope = (account_key(target), target.profile_id, target.expected_generation, calendar.trade_date)
        observed = utc_datetime(calendar.observed_at)
        if observed < self.calendar_versions.get(scope, observed):
            return
        self.calendar_versions[scope] = observed
        wakes = {utc_datetime(value): 'runner.options.deadline' for session in calendar.sessions
                 for value in (session.session_open_at, session.session_close_at, session.exercise_cutoff_at) if value}
        if target.broker == 'IBKR' and any(session.session_close_at for session in calendar.sessions):
            wakes[next_activity_report_at(calendar.trade_date)] = 'runner.options.lifecycle'
        wanted = set()
        for at, topic in wakes.items():
            token = (*scope, at, topic)
            wanted.add(token)
            if at <= datetime.now(timezone.utc) or token in self.timers or token in self.fired:
                continue
            def reached(token=token):
                self.timers.pop(token, None)
                self.fired.add(token)
                self.signals.notify(token[-1], token[0])
            self.timers[token] = asyncio.get_running_loop().call_later(
                max(0, (at-datetime.now(timezone.utc)).total_seconds())+.001, reached)
        for token, timer in list(self.timers.items()):
            if token[:4] == scope and token not in wanted:
                timer.cancel()
                self.timers.pop(token, None)

    async def restore_calendar(self, target):
        after = ''
        async with self.backfill.sessions() as session:
            through = (await _row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now']
        while True:
            async with self.backfill.sessions() as session:
                values = (await session.execute("""SELECT raw_hash,observed_scope,raw_payload FROM broker_option_lifecycle_evidence
                    WHERE account_key=:key AND raw_hash>:after AND received_at<=:through
                    AND JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(raw_payload),raw_payload,'{}'),'$.source'))='REVIEWED_OPTION_CALENDAR'
                    AND JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(raw_payload),raw_payload,'{}'),'$.result.trade_date'))>=:day ORDER BY raw_hash LIMIT 100""",
                    dict(key=account_key(target), after=after, through=through,
                        day=(datetime.now(NY).date() - timedelta(days=7 if target.broker == 'IBKR' else 0)).isoformat()))).mappings().all()
            for record in values:
                try:
                    require(sha256(bytes(record['raw_payload'])).hexdigest() == record['raw_hash'],
                        'RAW_AUTHORITY_CONFLICT', 'Retained calendar bytes changed.')
                    payload = _payload(record['raw_payload'])
                    calendar = option_from_payload(OptionCalendar, payload['result'])
                    require(_payload(record['observed_scope']) == dataclass_to_payload(calendar.scope),
                        'BROKER_EVIDENCE_SCOPE_MISMATCH', 'Archived calendar differs from its captured account scope.')
                    if calendar.scope == self.runtime.scope(target):
                        self.calendar_changed(target, calendar)
                except Exception:
                    LOGGER.exception('Retained calendar awaits source correction')
            if len(values) < 100:
                break
            after = values[-1]['raw_hash']

    async def notified(self, **kwargs):
        normalizer = getattr(self.runtime, 'normalizer', None)
        if kwargs.get('restore_schedule') and normalizer is not None:
            await normalizer.replay_inactive_callbacks()
        try:
            await self.run_once(drain=True, **kwargs)
        except asyncio.CancelledError:
            raise
        except (OptionDomainError, BrokerCapabilityError, BrokerConnectionError) as exc:
            self.replay_scope = None
            LOGGER.debug('Option activity awaits another native fact or connection: %s', exc)
        except Exception:
            self.replay_scope = None
            LOGGER.exception('Option activity replay awaits another committed source event')

    async def run(self):
        require(self.signals is not None, 'EVENT_TRANSPORT_UNAVAILABLE', 'Option activity recovery needs source notifications.')
        self.runtime.activity_calendar_sink = self.calendar_changed
        try:
            await self.changes()
        finally:
            self.replay_scope = None
            self.runtime.activity_calendar_sink = None
            for timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
            self.calendar_versions.clear()
            self.fired.clear()

    async def changes(self):
        failures = 0
        while True:
            try:
                changes = await self.signals.open()
                self._recovered_target = None
                await self.notified(restore_schedule=True)
                failures = 0
                while True:
                    hints = await changes.wait()
                    reset = any(topic == 'runtime.resync' or topic == 'runner.options.context' for topic, _ in hints)
                    acquire = reset or any(topic in {'runner.options.native', 'runner.options.deadline'} for topic, _ in hints)
                    keys = {subject for topic, subject in hints if topic in {'runner.options.native', 'runner.options.deadline', 'runner.options.interpret'}}
                    if reset or keys:
                        if reset:
                            self.replay_scope = None
                            self._recovered_target = None
                        await self.notified(acquire=acquire, keys=None if reset or '*' in keys else keys, restore_schedule=reset)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.replay_scope = None
                LOGGER.exception('Option activity subscription awaits source recovery')
                await asyncio.sleep(min(30, .5*2**min(failures,6)))
                failures += 1
