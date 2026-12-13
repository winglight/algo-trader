"""Replay broker events already retained by the Runner."""

import asyncio
import logging
from datetime import datetime, timezone
from hashlib import sha256
from zoneinfo import ZoneInfo

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerCapabilityError, BrokerConnectionError
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_calendar import OptionCalendar
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require

from .options_journal import _payload, _row

LOGGER = logging.getLogger(__name__)
NY = ZoneInfo('America/New_York')


class RunnerOptionActivityWorker:
    def __init__(self, runtime, journal):
        self.runtime, self.journal = runtime, journal
        self.replay_scope = None
        self.signals = getattr(getattr(runtime, 'journal', None), 'signals', None)
        self.timers, self.fired = {}, set()
        self.calendar_versions = {}

    async def run_once(self, *, drain=False, keys=None, restore_schedule=False):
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
        progress = {}
        if restore_schedule:
            await self.restore_calendar(target)
        await self._replay(target, adapter, progress, drain=drain)
        if drain:
            self.replay_scope = (account_key(target), target.profile_id, adapter.adapter_id)
        return progress

    async def _replay(self, target, adapter, progress, *, drain=False):
        scope = self.runtime.scope(target)
        await self.runtime.guard(scope)
        normalizer = self.runtime.normalizer
        if normalizer is not None and drain:
            async with self.journal.sessions() as session:
                raw_head = await _row(session, 'SELECT event_sequence AS head FROM broker_option_journal_account WHERE account_key=:key', {'key':account_key(target)})
            if raw_head is not None:
                reset = True
                while True:
                    count = await normalizer.replay(adapter, target, limit=100, through=raw_head['head'], reset=reset)
                    progress['normalized'] = count
                    reset = False
                    if count < 100:
                        break
        elif normalizer is not None:
            progress['normalized'] = await normalizer.replay(adapter, target, limit=100)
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
        async with self.journal.sessions() as session:
            through = (await _row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now']
        while True:
            async with self.journal.sessions() as session:
                values = (await session.execute("""SELECT raw_hash,observed_scope,raw_payload FROM broker_option_lifecycle_evidence
                    WHERE account_key=:key AND raw_hash>:after AND received_at<=:through
                    AND JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(raw_payload),raw_payload,'{}'),'$.source'))='REVIEWED_OPTION_CALENDAR'
                    AND JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(raw_payload),raw_payload,'{}'),'$.result.trade_date'))>=:day ORDER BY raw_hash LIMIT 100""",
                    dict(key=account_key(target), after=after, through=through,
                        day=datetime.now(NY).date().isoformat()))).mappings().all()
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
                await self.notified(restore_schedule=True)
                failures = 0
                while True:
                    hints = await changes.wait()
                    reset = any(topic == 'runtime.resync' or topic == 'runner.options.context' for topic, _ in hints)
                    keys = {subject for topic, subject in hints if topic in {'runner.options.native', 'runner.options.deadline', 'runner.options.interpret'}}
                    if reset or keys:
                        if reset:
                            self.replay_scope = None
                        await self.notified(keys=None if reset or '*' in keys else keys, restore_schedule=reset)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.replay_scope = None
                LOGGER.exception('Option activity subscription awaits source recovery')
                await asyncio.sleep(min(30, .5*2**min(failures,6)))
                failures += 1
