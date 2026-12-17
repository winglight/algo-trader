"""Guardian driven by committed facts, native quote streams and actual deadlines."""

import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.plan_streams import plan_market_changes
from ati_shared_sdk.common.options.schedule import NY, entry_window, ny_date

from .options_protection import quote_rule_eligible
from .options_exit_session import EXIT_EXPIRY_SETTLEMENT_PENDING, EXIT_SESSION_UNAVAILABLE, owned_option_legs

LOGGER = logging.getLogger(__name__)
# Renew early enough to survive a busy account transaction. Orders still
# enforces the existing lease expiration and requires a new epoch after it.
LEASE_RENEWAL_LEAD = timedelta(seconds=9)
# An outage can outlast both normal deadlines while the quote stream is also
# down. Give an exposed session a bounded chance to recover its Orders fence.
LEASE_RECOVERY_DELAYS = (1, 2, 4, 8, 16, 30)
MARKET_TIMERS = {'lease_renewal', 'lease_expiry', 'lease_recovery', 'quote_expiry',
                 'due', 'exit_session', 'expiry_exit', 'carry_checkpoint', 'carry_deadline'}
MARKET_SOURCE_REFUSALS = {'EXECUTION_TARGET_CHANGED', 'CONTRACT_BINDING_CHANGED'}


class GuardianRuntime:
    def __init__(self, guardian, signals, pubsub):
        self.guardian, self.signals, self.pubsub = guardian, signals, pubsub
        self.ready = asyncio.Event()
        self.details, self.specs = {}, {}
        self.watchers, self.jobs, self.refreshes = {}, {}, {}
        self.dirty_accounts, self.pending, self.queued = set(), {}, set()
        self.account_pending = {}
        self.queue = asyncio.Queue()
        self.quote_times, self.spot_times, self.spot_required = {}, {}, {}
        self.latest_option_quotes = {}
        self.covered = set()
        self.timers, self.fired, self.tasks = {}, set(), set()
        self.lease_locks, self.lease_retries = {}, {}
        self.stopping = False
        self.transport_ready = False
        self.sync_lock = asyncio.Lock()
        self.review_tasks, self.review_dirty = {}, set()
        self.quote_deadlines, self.quote_expired = {}, set()
        self.price_tasks, self.price_dirty = {}, set()
        self.calendar_legs, self.calendar_pending = {}, set()
        self.calendar_source_wait, self.quote_source_wait = set(), set()
        self.market_source_versions = {}
        self.calendar_slots = asyncio.Semaphore(8)
        self.market_paused, self.market_checking, self.native_pending = set(), set(), set()

    def spawn(self, operation):
        task = asyncio.create_task(operation)
        self.tasks.add(task)
        def finished(completed):
            self.tasks.discard(completed)
            if not completed.cancelled() and completed.exception() is not None:
                error = completed.exception()
                LOGGER.error('Guardian event task failed', exc_info=(type(error), error, error.__traceback__))
        task.add_done_callback(finished)
        return task

    def has_quotes(self, identity):
        spec = self.specs.get(identity)
        if spec is None or identity not in self.watchers or self.watchers[identity].done():
            return False
        values = self.quote_times.get(identity, {})
        if set(values) != {leg.contract.contract_id for leg in spec.legs}:
            return False
        times = list(values.values())
        if self.spot_required.get(identity):
            if identity not in self.spot_times:
                return False
            times.append(self.spot_times[identity])
        now = datetime.now(timezone.utc)
        return all(0 <= (now-value).total_seconds()*1000 <= spec.entry_policy.max_quote_age_ms for value in times) and (
            max(values.values())-min(values.values())).total_seconds()*1000 <= spec.entry_policy.max_leg_skew_ms

    def option_book_superseded(self, identity, quotes):
        """Keep observed market changes across reconnects until the plan is removed."""
        latest = self.latest_option_quotes.get(identity, {})
        for quote in quotes:
            update = latest.get(quote.contract_id)
            if update is None:
                continue
            update_clock = (utc_datetime(update.quote_at), utc_datetime(update.received_at))
            quote_clock = (utc_datetime(quote.as_of), utc_datetime(quote.received_at))
            if update_clock >= quote_clock and (
                update.bid, update.ask, update.bid_size, update.ask_size, update.quality
            ) != (quote.bid, quote.ask, quote.bid_size, quote.ask_size, quote.quality):
                return True
        return False

    def watch(self, identity, spec, *, model=False):
        if identity in self.quote_source_wait:
            return
        policy = (self.details[identity].exit_policy_override or spec.exit_policy) if identity in self.details else spec.exit_policy
        spot = model or spec.entry_policy.underlying_trigger is not None or spec.entry_policy.closed_bar_trigger is not None or policy.rule is not None and policy.rule.mode == 'trailSpot'
        existing = self.specs.get(identity)
        require(existing is None or existing == spec, 'PROTECTION_SCOPE_CHANGED', 'Quote subscription cannot change its frozen plan.')
        task = self.watchers.get(identity)
        if task is not None and not task.done() and self.spot_required.get(identity) == spot:
            return
        if task is not None:
            task.cancel()
        self.specs[identity], self.spot_required[identity] = spec, spot
        self.quote_times[identity] = {}
        self.spot_times.pop(identity, None)
        self.covered.discard(identity)
        self.watchers[identity] = self.spawn(self._watch(identity, spec, spot))

    async def _watch(self, identity, spec, spot):
        failures = 0
        while not self.stopping:
            source = None
            version = self.market_source_versions.get(identity, 0)
            try:
                market = self.guardian.market
                require(market is not None and self.pubsub is not None, 'OPTION_STREAM_UNAVAILABLE', 'Guardian needs Market quote subscription transport.')
                owner = 'guardian_' + uuid4().hex
                source = plan_market_changes(market, spec, self.pubsub, owner_id=owner, underlying=spot)
                latest_quotes = self.latest_option_quotes.setdefault(identity, {})
                latest_spot = None
                async for kind, value in source:
                    failures = 0
                    if kind == 'OPTION':
                        observed = utc_datetime(value.quote_at)
                        previous = self.quote_times[identity].get(value.canonical_id)
                        latest = latest_quotes.get(value.canonical_id)
                        if latest is not None:
                            clock = (observed, utc_datetime(value.received_at))
                            previous_clock = (utc_datetime(latest.quote_at), utc_datetime(latest.received_at))
                            if clock < previous_clock or (previous is not None and value == latest):
                                continue
                        self.quote_times[identity][value.canonical_id] = observed
                        latest_quotes[value.canonical_id] = value
                    else:
                        observed = utc_datetime(value.as_of)
                        if observed < self.spot_times.get(identity, observed) or value == latest_spot:
                            continue
                        self.spot_times[identity] = observed
                        latest_spot = value
                    if self.has_quotes(identity):
                        self.quote_expired.discard(identity)
                        if identity not in self.covered:
                            self.covered.add(identity)
                            self.signals.notify('risk.options.authority', account_key(spec.execution_target))
                    times = list(self.quote_times[identity].values()) + ([self.spot_times[identity]] if identity in self.spot_times else [])
                    if times:
                        expiry = min(times)+timedelta(milliseconds=spec.entry_policy.max_quote_age_ms, microseconds=1)
                        self.schedule(identity, 'quote_expiry', expiry)
                    if identity in self.details:
                        self.quote_changed(identity)
                        self.request_review(identity)
                raise OptionDomainError('OPTION_STREAM_UNAVAILABLE', 'Native quote subscription ended.')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.covered.discard(identity)
                self.quote_times[identity].clear()
                self.spot_times.pop(identity, None)
                try:
                    await self.failure(identity, getattr(exc, 'code', 'OPTION_STREAM_UNAVAILABLE'))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception('Guardian quote failure could not be recorded; subscription recovery continues')
                code = getattr(exc, 'code', type(exc).__name__)
                LOGGER.warning('Guardian quote subscription awaits source recovery: %s', code)
                if (code in MARKET_SOURCE_REFUSALS and identity in self.details
                        and self.market_source_versions.get(identity, 0) == version):
                    self.quote_source_wait.add(identity)
                    return
            finally:
                if source is not None:
                    try:
                        await source.aclose()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        LOGGER.exception('Guardian quote subscription cleanup failed')
            await asyncio.sleep(min(30, 0.5*2**min(failures, 6)))
            failures += 1

    def quote_changed(self, identity):
        if self.market_blocked(identity):
            return
        details = self.details[identity]
        state = details.session
        if (identity, 'exit_session') in self.timers or EXIT_EXPIRY_SETTLEMENT_PENDING in getattr(details, 'health_reasons', ()):
            return
        if not self.has_quotes(identity):
            # An exit can price a subset of the frozen plan. Its normal lane
            # still validates the required legs with native execution evidence.
            if details.active_close_intent_id is not None or details.managed_leg_exits:
                self.enqueue(identity)
            return
        if (not quote_rule_eligible(details)
                or state.guardian_owner != self.guardian.instance_id or state.lease_expires_at is None
                or utc_datetime(state.lease_expires_at) <= datetime.now(timezone.utc)):
            self.enqueue(identity)
            return
        if details.active_close_intent_id is not None and state.active_close_group_id is None:
            # Preserve the original wake-up for a partial close awaiting price.
            # Its independent single-writer job still owns every financial send.
            self.enqueue(identity)
        # An already running Orders/Account observation must still finish.
        # A price trigger has its own Market proof and checks the latest
        # committed inventory/policy under the Risk writer fence.
        self.price_dirty.add(identity)
        if identity not in self.price_tasks:
            self.price_tasks[identity] = self.spawn(self.evaluate_prices(identity))

    async def evaluate_prices(self, identity):
        try:
            while identity in self.price_dirty and identity in self.details and not self.market_blocked(identity):
                self.price_dirty.discard(identity)
                details = self.details[identity]
                if not quote_rule_eligible(details):
                    self.enqueue(identity)
                    return
                if not self.has_quotes(identity):
                    return
                try:
                    # The subscription wakes evaluation. Its receipt time
                    # never substitutes for an executable PROTECTION snapshot.
                    current = await self.guardian.evaluate(details, observation_only=True, armed_only=True)
                except OptionDomainError as exc:
                    await self.failure(identity, exc.code, attempted_state=details.session)
                    self.enqueue(identity)
                    return
                if current.active_close_intent_id is not None:
                    latest = self.details.get(identity)
                    if latest is not None and latest.session.resource_version < current.session.resource_version:
                        self.details[identity] = current
                    if (details.active_close_intent_id != current.active_close_intent_id
                            or details.close_reason != current.close_reason
                            or details.requested_groups != current.requested_groups
                            or details.selected_leg_ids != current.selected_leg_ids):
                        self.enqueue(identity, observe=True)
                        return
        finally:
            self.price_dirty.discard(identity)
            self.price_tasks.pop(identity, None)

    def schedule(self, identity, kind, at):
        if kind in MARKET_TIMERS and self.market_blocked(identity):
            return
        key, token = (identity, kind), (identity, kind, at)
        existing = self.timers.get(key)
        if existing is not None and existing[0] == at:
            return
        if existing is not None:
            existing[1].cancel()
        if token in self.fired:
            self.timers.pop(key, None)
            return
        def fire():
            self.timers.pop(key, None)
            self.fired.add(token)
            if kind == 'quote_expiry':
                # A busy feed can deliver a new, already expired source clock
                # while the previous failure write waits for the account lock.
                # One stale condition needs one in-flight write, not an
                # unbounded database task for every tick. Current quote clocks
                # are still checked by deadline and every financial action.
                self.fired.difference_update(t for t in tuple(self.fired)
                    if t[:2] == key and t != token)
                if identity not in self.quote_deadlines:
                    async def expire():
                        try:
                            await self.deadline(identity, kind)
                        finally:
                            self.quote_deadlines.pop(identity, None)
                    self.quote_deadlines[identity] = self.spawn(expire())
            else:
                self.spawn(self.deadline(identity, kind))
        delay = max(0, (at-datetime.now(timezone.utc)).total_seconds())
        self.timers[key] = (at, asyncio.get_running_loop().call_later(delay, fire))

    def schedule_calendar(self, details, legs, *, now, retry_floor=None):
        if not legs:
            return
        identity = details.session.protection_session_id
        if self.market_blocked(identity) or identity in self.calendar_source_wait:
            return
        existing = self.calendar_legs.get(identity)
        self.calendar_legs[identity] = legs
        if identity in self.calendar_pending or (existing == legs and (identity, 'calendar_refresh') in self.timers):
            return
        at = self.guardian.exit_calendar.refresh_at(details, legs, now=now)
        self.schedule(identity, 'calendar_refresh', max(at,retry_floor) if retry_floor is not None else at)

    async def preload_calendar(self, identity, details, legs):
        version = self.market_source_versions.get(identity, 0)
        try:
            async with self.calendar_slots:
                await self.guardian.exit_calendar.preload(details, legs, now=datetime.now(timezone.utc))
        except OptionDomainError as exc:
            LOGGER.warning('Option calendar preload waits for broker source: %s', exc.code)
            if (exc.code in MARKET_SOURCE_REFUSALS and identity in self.details
                    and self.market_source_versions.get(identity, 0) == version):
                self.calendar_source_wait.add(identity)

    def market_source_changed(self, keys):
        if not keys:
            return
        now = datetime.now(timezone.utc)
        for identity, details in self.details.items():
            if '*' in keys or account_key(details.session.execution_target) in keys:
                self.market_source_versions[identity] = self.market_source_versions.get(identity, 0) + 1
                if identity in self.quote_source_wait:
                    self.quote_source_wait.remove(identity)
                    self.watchers.pop(identity, None)
                if identity in self.calendar_source_wait:
                    self.calendar_source_wait.remove(identity)
                    self.schedule(identity, 'market_session', now)
                    self.schedule_calendar(details, self.calendar_legs.get(identity, ()), now=now)

    def market_blocked(self, identity):
        return identity in self.market_paused or identity in self.market_checking

    def stop_market_work(self, identity):
        for kind in MARKET_TIMERS | {'calendar_refresh'}:
            timer = self.timers.pop((identity, kind), None)
            if timer is not None:
                timer[1].cancel()
        for tasks in (self.watchers, self.price_tasks, self.review_tasks, self.quote_deadlines):
            task = tasks.get(identity)
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self.watchers.pop(identity, None)
        self.price_dirty.discard(identity)
        self.review_dirty.discard(identity)
        self.covered.discard(identity)
        self.quote_expired.discard(identity)
        self.lease_retries.pop(identity, None)
        self.fired.difference_update(token for token in tuple(self.fired)
                                     if token[0] == identity and token[1] in MARKET_TIMERS)

    async def check_market_session(self, identity):
        details = self.details[identity]
        calendar, legs = self.guardian.exit_calendar, details.spec.legs
        initial = identity in self.market_checking
        now = datetime.now(timezone.utc)
        closed, at = calendar.market_boundary(details, legs, now=now)
        if closed is None and at <= now and identity not in self.calendar_source_wait:
            try:
                await self.preload_calendar(identity, details, legs)
            except Exception:
                LOGGER.exception('Option market session could not read the broker calendar')
            details = self.details.get(identity)
            if details is None:
                return
            now = datetime.now(timezone.utc)
            closed, at = calendar.market_boundary(details, legs, now=now)
        self.market_checking.discard(identity)
        # Keep a verified closure through a temporary outage at day rollover.
        if closed is not None or identity not in self.calendar_source_wait:
            self.schedule(identity, 'market_session', max(at, now+timedelta(seconds=30)) if closed is None else at)
        was_paused = identity in self.market_paused
        if closed:
            self.market_paused.add(identity)
            self.stop_market_work(identity)
            if calendar.closed_exit_reason(details, now=now):
                self.enqueue(identity, observe=True, native=True)
        elif closed is False or not was_paused:
            self.market_paused.discard(identity)
            if initial or was_paused:
                await self.track(details)
                if (details.exit_policy_override or details.spec.exit_policy).overnight == 'REVIEW_DAILY':
                    self.refresh(details.session.execution_target)
                self.enqueue(identity, observe=True)

    async def track(self, details):
        state = details.session
        identity = state.protection_session_id
        previous = self.details.get(identity)
        if previous is not None:
            saved = previous.session
            if state.resource_version < saved.resource_version:
                return
            # Renewing an unchanged writer extends its lease without changing
            # resource_version. An older concurrent read must not cancel the
            # next heartbeat by scheduling the deadline that already fired.
            if (state.resource_version == saved.resource_version and saved.lease_expires_at is not None
                    and (state.lease_expires_at is None or
                         utc_datetime(state.lease_expires_at) < utc_datetime(saved.lease_expires_at))):
                return
        if state.status == 'CLOSED':
            await self.drop(identity)
            return
        if previous is not None and state.guardian_epoch != saved.guardian_epoch:
            self.quote_expired.discard(identity)
        self.details[identity] = details
        calendar = getattr(self.guardian, 'exit_calendar', None)
        if (calendar is not None and details.spec.legs and (identity, 'market_session') not in self.timers
                and identity not in self.calendar_source_wait):
            if identity not in self.market_checking:
                now = datetime.now(timezone.utc)
                self.market_checking.add(identity)
                self.schedule(identity, 'market_session', now)
        if details.entry_authorization is not None:
            self.schedule(identity, 'entry_expiry', utc_datetime(details.entry_authorization.command.expires_at))
        if details.close_authorization is not None:
            self.schedule(identity, 'close_expiry', utc_datetime(details.close_authorization.command.expires_at))
        held = owned_option_legs(details)
        if held:
            first_expiry = min(leg.contract.expiry for leg in held)
            expiry_day = datetime.combine(date.fromisoformat(first_expiry), time.min, NY).astimezone(timezone.utc)
            self.schedule(identity, 'expiry_exit_check', expiry_day)
        if (EXIT_EXPIRY_SETTLEMENT_PENDING in getattr(details, 'health_reasons', ())
                and EXIT_EXPIRY_SETTLEMENT_PENDING not in getattr(previous, 'health_reasons', ())):
            self.refresh(state.execution_target)
        if self.market_blocked(identity):
            return
        model = details.entry_authorization is not None and details.entry_authorization.risk_evidence is not None and details.entry_authorization.risk_evidence.model is not None
        approval = details.overnight_approval
        carry = bool(approval and not approval.get('revoked'))
        self.watch(identity, details.spec, model=model or carry)
        if carry:
            due = utc_datetime(approval['default_due_at'])
            self.schedule(identity, 'carry_checkpoint', due-timedelta(seconds=60))
            self.schedule(identity, 'carry_deadline', due)
        else:
            for kind in ('carry_checkpoint', 'carry_deadline'):
                entry = self.timers.pop((identity, kind), None)
                if entry is not None:
                    entry[1].cancel()
        if state.lease_expires_at is not None:
            expiry = utc_datetime(state.lease_expires_at)+timedelta(microseconds=1)
            self.schedule(identity, 'lease_expiry', expiry)
            if state.guardian_owner == self.guardian.instance_id:
                self.schedule(identity, 'lease_renewal', expiry-LEASE_RENEWAL_LEAD)
        else:
            self.spawn(self.renew(identity, due_only=True))
        due = utc_datetime(details.effective_due_at or details.spec.exit_policy.due_at)
        self.schedule(identity, 'due', due)
        if held:
            scheduled = self.calendar_legs.get(identity, held)
            legs = scheduled if all(leg in held for leg in scheduled) else held
            self.schedule_calendar(details, legs, now=datetime.now(timezone.utc))
        if details.entry_authorization is not None:
            calendar = details.entry_authorization.risk_evidence.calendar if details.entry_authorization.risk_evidence else None
            day = calendar.query.trade_date if calendar is not None else details.spec.entry_policy.trade_date
            self.schedule(identity, 'entry_window', entry_window(details.spec, day)[1])

    async def deadline(self, identity, kind):
        if identity not in self.details:
            return
        if kind == 'market_session':
            await self.check_market_session(identity)
        elif self.market_blocked(identity):
            details = self.details[identity]
            expired = kind == 'expiry_exit_check' and any(
                leg.contract.expiry < ny_date(datetime.now(timezone.utc)) for leg in details.spec.legs)
            if expired or kind in {'entry_expiry', 'close_expiry', 'expiry_cutoff'}:
                self.enqueue(identity, observe=True, native=True)
        elif kind in {'lease_renewal', 'lease_expiry', 'lease_recovery'}:
            await self.renew(identity, due_only=True)
        elif kind == 'carry_checkpoint':
            self.request_review(identity, immediate=True)
        elif kind == 'calendar_refresh':
            if identity in self.calendar_source_wait:
                return
            details = self.details[identity]
            legs = self.calendar_legs[identity]
            self.calendar_pending.add(identity)
            try:
                await self.preload_calendar(identity, details, legs)
            finally:
                self.calendar_pending.discard(identity)
                if identity in self.details:
                    now = datetime.now(timezone.utc)
                    self.schedule_calendar(self.details[identity], self.calendar_legs[identity], now=now,
                                           retry_floor=now+timedelta(seconds=2))
            current = self.details.get(identity)
            if current is not None:
                now = datetime.now(timezone.utc)
                due, cutoff = await self.guardian.exit_calendar.expiry_deadline(
                    current, owned_option_legs(current), now=now, cached_only=True)
                if due is not None:
                    self.schedule(identity, 'expiry_exit', due)
                if cutoff is not None:
                    self.schedule(identity, 'expiry_cutoff', cutoff)
                if EXIT_SESSION_UNAVAILABLE in current.health_reasons:
                    self.enqueue(identity)
        elif kind == 'exit_session':
            details = self.details[identity]
            # Waiting for the exchange calendar does not require an Orders
            # refresh. Once it opens, the ordinary lane reconciles any live
            # order and rechecks the window before preparing a new send.
            try:
                await self.guardian.require_exit_window(details, self.guardian.exit_legs(details), clear_wait=False)
            except OptionDomainError as exc:
                await self.failure(identity, exc.code, attempted_state=details.session)
            else:
                self.enqueue(identity, observe=True)
        elif kind in {'expiry_exit_check', 'expiry_exit', 'expiry_cutoff'}:
            self.enqueue(identity, observe=True)
        elif kind == 'quote_expiry':
            if not self.has_quotes(identity) and identity not in self.quote_expired:
                self.quote_expired.add(identity)
                self.covered.discard(identity)
                try:
                    await self.failure(identity, 'QUOTE_EXPIRED')
                except Exception:
                    self.quote_expired.discard(identity)
                    raise
        else:
            details = self.details[identity]
            state = details.session
            try:
                await self.guardian.repository.evaluate(identity, state.execution_target, owner=self.guardian.instance_id,
                    epoch=state.guardian_epoch, time_only=True)
            except OptionDomainError as exc:
                await self.failure(identity, exc.code, attempted_state=state)
            self.enqueue(identity, observe=True)

    def request_review(self, identity, *, immediate=False):
        details = self.details.get(identity)
        if details is None or self.market_blocked(identity):
            return
        approval = details.overnight_approval
        now = datetime.now(timezone.utc)
        if (not approval or approval.get('revoked') or details.session.status != 'ARMED'
                or details.active_close_intent_id or ny_date(now) != approval['from_day']
                or now >= utc_datetime(approval['default_due_at'])):
            return
        self.review_dirty.add(identity)
        if identity not in self.review_tasks:
            self.review_tasks[identity] = self.spawn(self.review_changes(identity, immediate=immediate))

    async def review_changes(self, identity, *, immediate=False):
        try:
            while identity in self.review_dirty and identity in self.details:
                # One bounded debounce after actual changed inputs; no idle
                # timer reads. Quotes received during computation coalesce to
                # one subsequent review of the newest inputs.
                if not immediate:
                    await asyncio.sleep(.25)
                self.review_dirty.discard(identity)
                details = self.details[identity]
                target = details.session.execution_target
                try:
                    from .options_overnight import review
                    current = await self.guardian.repository.get(identity, target)
                    approval = current.overnight_approval
                    if (not approval or approval.get('revoked') or datetime.now(timezone.utc) >= utc_datetime(approval['default_due_at'])):
                        return
                    current = await review(self.guardian, current)
                    await self.track(current)
                except OptionDomainError as exc:
                    # Changed inventory/policy is independently checked by
                    # the durable review CAS; no expired approval is extended.
                    current = await self.guardian.repository.revoke_overnight(identity, target, exc.code)
                    await self.track(current)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception('Carry review awaits another actual source or its closing checkpoint')
                self.enqueue(identity, observe=False)
                immediate = False
        finally:
            self.review_tasks.pop(identity, None)

    def retry_expired_writer(self, identity, attempted_state):
        current = self.details.get(identity)
        if current is None or self.market_blocked(identity) or current.session.guardian_epoch != attempted_state.guardian_epoch:
            return
        now = datetime.now(timezone.utc)
        state = current.session
        if state.lease_expires_at is not None and utc_datetime(state.lease_expires_at) > now:
            return
        if not current.active_close_intent_id and not any(leg.signed_contracts for leg in state.actual_legs):
            return
        attempt = self.lease_retries.get(identity, 0)
        if attempt < len(LEASE_RECOVERY_DELAYS) and (identity, 'lease_recovery') not in self.timers:
            self.schedule(identity, 'lease_recovery', now + timedelta(seconds=LEASE_RECOVERY_DELAYS[attempt]))
            self.lease_retries[identity] = attempt + 1

    async def renew(self, identity, *, enqueue=True, due_only=False, native=False):
        async with self.lease_locks.setdefault(identity, asyncio.Lock()):
            if identity not in self.details or self.market_blocked(identity) and not native:
                return
            state = self.details[identity].session
            now = datetime.now(timezone.utc)
            expiry = utc_datetime(state.lease_expires_at) if state.lease_expires_at is not None else None
            ordinary_renewal = state.guardian_owner == self.guardian.instance_id and expiry is not None and expiry > now
            if due_only and ordinary_renewal and expiry > now + LEASE_RENEWAL_LEAD:
                # A renewal and an expiry callback can queue behind the same
                # writer lock. The first successful renewal supersedes both.
                return
            try:
                # Renewal is a fenced write command. The cached lease receipt
                # is sufficient; no periodic state/position/price reads.
                current = await self.guardian.heartbeat(self.details[identity])
                self.lease_retries.pop(identity, None)
                retry = self.timers.pop((identity, 'lease_recovery'), None)
                if retry is not None:
                    retry[1].cancel()
                await self.track(current)
                if enqueue and (not ordinary_renewal or current.session.guardian_epoch != state.guardian_epoch
                        or current.session.guardian_owner != state.guardian_owner):
                    self.enqueue(identity, observe=True)
            except OptionDomainError as exc:
                if exc.code in {'ORDERS_CONTROL_TRANSPORT_UNAVAILABLE', 'BROKER_OPTIONS_TRANSPORT_UNAVAILABLE',
                                'WRITER_LEASE_EXPIRED', 'WRITER_FENCED'}:
                    self.retry_expired_writer(identity, state)
                await self.failure(identity, exc.code, attempted_state=state)
            except (ConnectionError, TimeoutError):
                self.retry_expired_writer(identity, state)
                LOGGER.exception('Guardian writer heartbeat lost its transport')
            except Exception:
                LOGGER.exception('Guardian lease renewal awaits its expiry deadline or a connection event')

    async def failure(self, identity, reason, *, attempted_state=None):
        details = self.details.get(identity)
        if details is None:
            return
        state = details.session
        if attempted_state is not None:
            # Another callback may have installed a new writer while this
            # operation was awaiting its peer. An old failure cannot demote
            # the replacement to RECOVERING. Re-observe under its own fence.
            if state.guardian_epoch > attempted_state.guardian_epoch:
                self.enqueue(identity, observe=True)
                return
            state = attempted_state
        try:
            await self.guardian.repository.input_failure(identity, state.execution_target, owner=self.guardian.instance_id,
                epoch=state.guardian_epoch, reason=reason)
        except OptionDomainError:
            pass

    def enqueue(self, identity, *, observe=False, account_observed=None, native=False):
        if self.market_blocked(identity) and not native:
            return
        if native:
            self.native_pending.add(identity)
        self.pending[identity] = self.pending.get(identity, False) or observe
        if account_observed is not None:
            self.account_pending[identity] = account_observed
        if identity not in self.jobs and identity not in self.queued:
            self.queued.add(identity)
            self.queue.put_nowait(identity)

    def wake_exit(self, details):
        async def start():
            await self.track(details)
            identity = details.session.protection_session_id
            if identity in self.details:
                current = self.details[identity]
                if self.market_blocked(identity):
                    if self.guardian.exit_calendar.closed_exit_reason(current, now=datetime.now(timezone.utc)):
                        self.enqueue(identity, observe=True, native=True)
                else:
                    self.enqueue(identity, observe=current.orders_evidence is None)

        self.spawn(start())

    async def inputs(self):
        while True:
            identity = await self.queue.get()
            self.queued.discard(identity)
            if identity not in self.jobs:
                self.jobs[identity] = self.spawn(self.process(identity))

    async def process(self, identity):
        try:
            while identity in self.pending and identity in self.details:
                observe = self.pending.pop(identity)
                account_observed = self.account_pending.pop(identity, None)
                native = identity in self.native_pending
                self.native_pending.discard(identity)
                if self.market_blocked(identity) and not native:
                    continue
                state = self.details[identity].session
                try:
                    current = await self.guardian.repository.get(identity, state.execution_target)
                    state = current.session
                    if (state.guardian_owner != self.guardian.instance_id or state.lease_expires_at is None
                            or utc_datetime(state.lease_expires_at) <= datetime.now(timezone.utc)):
                        # A dependency can remain down through both lease
                        # deadlines. Retry only on this actual source event,
                        # through the ordinary serialized Orders writer CAS.
                        if native:
                            await self.renew(identity, enqueue=False, native=True)
                        else:
                            await self.renew(identity, enqueue=False)
                        if identity not in self.details:
                            return
                        state = self.details[identity].session
                        current = await self.guardian.repository.get(identity, state.execution_target)
                        state = current.session
                    closed = self.market_blocked(identity)
                    if closed and not native:
                        continue
                    await self.guardian.advance(current, refresh_account=False, observe=observe, observation_only=True,
                        account_observed=account_observed, **({'market_closed': True} if closed else {}))
                    current = await self.guardian.repository.get(identity, state.execution_target)
                    await self.track(current)
                except OptionDomainError as exc:
                    await self.failure(identity, exc.code, attempted_state=state)
                except Exception:
                    LOGGER.exception('Guardian input awaits another source event: %s', identity)
        finally:
            self.jobs.pop(identity, None)

    def refresh(self, target):
        key = account_key(target)
        self.dirty_accounts.add(key)
        if key not in self.refreshes:
            async def collect():
                try:
                    while key in self.dirty_accounts:
                        self.dirty_accounts.discard(key)
                        sessions = [(identity, details) for identity, details in self.details.items()
                                    if details.session.execution_target == target and
                                    (not self.market_blocked(identity) or
                                     EXIT_EXPIRY_SETTLEMENT_PENDING in getattr(details, 'health_reasons', ()))]
                        if not sessions:
                            continue
                        observed_account = False
                        try:
                            if self.guardian.account is not None:
                                await self.guardian.account.snapshot(target, refresh=True)
                                observed_account = True
                        except Exception as exc:
                            if isinstance(exc, asyncio.CancelledError):
                                raise
                            LOGGER.warning('Guardian account collection awaits new evidence: %s', getattr(exc, 'code', type(exc).__name__))
                        for identity, details in sessions:
                            if identity in self.details:
                                self.enqueue(identity, observe=True, account_observed=observed_account,
                                             native=EXIT_EXPIRY_SETTLEMENT_PENDING in getattr(details, 'health_reasons', ()))
                finally:
                    self.refreshes.pop(key, None)
            self.refreshes[key] = self.spawn(collect())

    async def sync(self, keys=None, *, refresh=False, recover=False, renew_fences=False, review_changed=False,
                   account_changed=False, financial_keys=()):
        async with self.sync_lock:
            await self._sync(keys, refresh=refresh, recover=recover, renew_fences=renew_fences, review_changed=review_changed,
                account_changed=account_changed, financial_keys=financial_keys)

    async def _sync(self, keys=None, *, refresh=False, recover=False, renew_fences=False, review_changed=False,
                    account_changed=False, financial_keys=()):
        if recover:
            await self.guardian.recover_once()
        found, targets, after = set(), {}, ''
        while True:
            batch = await self.guardian.repository.active(after=after, account_keys=keys)
            for details in batch:
                state = details.session
                identity = state.protection_session_id
                found.add(identity)
                key = account_key(state.execution_target)
                previous = self.details.get(identity)
                await self.track(details)
                if self.market_blocked(identity):
                    cancel = getattr(details, 'close_cancel_group_id', None)
                    settlement = EXIT_EXPIRY_SETTLEMENT_PENDING in details.health_reasons
                    calendar = getattr(self.guardian, 'exit_calendar', None)
                    expired = calendar and calendar.closed_exit_reason(details, now=datetime.now(timezone.utc))
                    if (key in financial_keys or '*' in financial_keys or account_changed and settlement
                            or expired or cancel is not None and cancel != getattr(previous, 'close_cancel_group_id', None)):
                        self.enqueue(identity, observe=True, native=True,
                                     account_observed=True if account_changed and settlement else None)
                    continue
                if details.active_close_intent_id is None and (details.exit_policy_override or details.spec.exit_policy).overnight == 'REVIEW_DAILY':
                    targets[key] = state.execution_target
                if renew_fences:
                    await self.renew(identity)
                if review_changed:
                    self.request_review(identity)
                self.enqueue(identity, observe=True, account_observed=True if account_changed else None)
            if len(batch) < 100:
                break
            after = batch[-1].session.protection_session_id
        for identity, details in list(self.details.items()):
            if identity not in found and (keys is None or account_key(details.session.execution_target) in keys):
                await self.drop(identity)
        if refresh:
            for target in targets.values():
                self.refresh(target)

    async def sync_notified(self, keys=None, *, refresh=False, recover=False, renew_fences=False, review_changed=False,
                            account_changed=False, financial_keys=()):
        try:
            await self.sync(keys, refresh=refresh, recover=recover, renew_fences=renew_fences, review_changed=review_changed,
                account_changed=account_changed, financial_keys=financial_keys)
            self.ready.set()
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            self.ready.clear()
            LOGGER.exception('Guardian projection could not resume from committed state')
            return False

    async def changes(self):
        failures = 0
        while True:
            try:
                changes = await self.signals.open()
                self.transport_ready = True
                require(await self.sync_notified(refresh=True, recover=True, renew_fences=True, review_changed=True),
                        'GUARDIAN_RECOVERY_PENDING', 'Retry loading retained protections before observing new changes.')
                failures = 0
                while True:
                    hints = await changes.wait()
                    reset = any(topic == 'runtime.resync' or topic == 'service.registry' and subject in {'orders', 'account', 'market-data', 'broker-runner'}
                                for topic, subject in hints)
                    relevant = {'risk.options.command', 'risk.options.schedule', 'risk.options.budget',
                                'orders.options.state', 'orders.options.facts', 'orders.options.context',
                                'orders.options.emergency.progress', 'runner.options.journal', 'runner.options.context', 'runner.options.financial', 'options.account'}
                    keys = {subject for topic, subject in hints if topic in relevant}
                    if reset or keys:
                        self.market_source_changed({'*'} if reset else {
                            subject for topic, subject in hints if topic in {'runner.options.context', 'orders.options.context'}
                        })
                        refresh = reset or any(topic in {'orders.options.facts', 'runner.options.context'} for topic, _ in hints)
                        recovered = await self.sync_notified(None if reset or '*' in keys else keys, refresh=refresh,
                            recover=reset or any(topic in {'orders.options.facts', 'runner.options.financial'} for topic, _ in hints),
                            renew_fences=reset or any(topic in {'orders.options.emergency.progress', 'runner.options.context'}
                                for topic, _ in hints),
                            review_changed=reset or any(topic in {'risk.options.command', 'risk.options.budget',
                                'orders.options.facts', 'runner.options.financial', 'runner.options.context'} for topic, _ in hints),
                            account_changed=any(topic == 'options.account' for topic, _ in hints),
                            financial_keys={subject for topic, subject in hints if topic == 'orders.options.facts'})
                        require(recovered, 'GUARDIAN_RECOVERY_PENDING', 'Resume protection from committed state.')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ready.clear()
                self.transport_ready = False
                LOGGER.exception('Guardian event subscription awaits source recovery')
                await asyncio.sleep(min(30, 0.5*2**min(failures, 6)))
                failures += 1

    async def drop(self, identity):
        self.details.pop(identity, None)
        self.calendar_source_wait.discard(identity)
        self.quote_source_wait.discard(identity)
        self.market_source_versions.pop(identity, None)
        self.market_paused.discard(identity)
        self.market_checking.discard(identity)
        self.native_pending.discard(identity)
        self.price_dirty.discard(identity)
        price = self.price_tasks.get(identity)
        if price is not None:
            price.cancel()
            await asyncio.gather(price, return_exceptions=True)
        self.review_dirty.discard(identity)
        review = self.review_tasks.pop(identity, None)
        if review is not None and review is not asyncio.current_task():
            review.cancel()
            await asyncio.gather(review, return_exceptions=True)
        task = self.watchers.pop(identity, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for key, (_, timer) in list(self.timers.items()):
            if key[0] == identity:
                timer.cancel()
                self.timers.pop(key, None)
        for store in (self.specs, self.quote_times, self.latest_option_quotes, self.spot_times, self.spot_required, self.pending,
                      self.account_pending, self.lease_retries, self.calendar_legs):
            store.pop(identity, None)
        self.covered.discard(identity)
        self.quote_expired.discard(identity)
        self.fired = {token for token in self.fired if token[0] != identity}

    async def close(self):
        self.stopping = True
        for _, timer in self.timers.values():
            timer.cancel()
        self.timers.clear()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
