"""Independent Risk Guardian lease recovery; never depends on Options liveness."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from weakref import WeakValueDictionary

from ati_shared_sdk.common.options.schedule import ny_date, within_entry_window
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, utc_datetime, utc_string
from ati_shared_sdk.common.options.allocation_reconciliation import ALLOCATION_CHANGED
from ati_shared_sdk.common.options.economics import conservative_limit, quote_value
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.latency import exit_trace, mark, order_attempt, record
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim, WriterLeaseRenew
from ati_shared_sdk.common.options.protection import (
    ProtectionOrdersQuery, ProtectionTerminalRequest, ProtectionReplacementRequest,
    protection_quotes_in_order, require_current_round_orders,
)
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.models import CommandAccepted
from ati_shared_sdk.common.options.cancel import OptionCancelRequest
from ati_shared_sdk.common.options.residual import close_selection
from src.copilot_notifications import CopilotNotifications
from .options_exit_session import (
    EXIT_EXPIRY_SETTLEMENT_PENDING, EXIT_SESSION_CLOSED, EXIT_SESSION_EXPIRED, EXIT_SESSION_WAIT,
    ExitCalendar, owned_option_legs,
)
from .options_protection import URGENT_CLOSE_REASONS, working_close

LOGGER = logging.getLogger(__name__)
ACCOUNT_READ = object()
EXIT_INPUT_EXPIRY = {'EXIT_BLOCKED_PRICE', 'ORDERS_EVIDENCE_STALE', 'QUOTE_EXPIRED'}


class OptionGuardian:
    def __init__(self, repository, *, orders=None, account=None, market=None, instance_id=None, new_entry_enabled=True,
                 require_worker_readiness=False, signals=None, pubsub=None):
        self.repository, self.orders, self.account = repository, orders, account
        self.new_entry_enabled = new_entry_enabled
        # The production application requires both independent workers. Pure
        # domain fixtures can still drive the same operations explicitly.
        self.require_worker_readiness = require_worker_readiness
        self.instance_id = instance_id or "guardian-" + str(uuid4())
        self._task = None
        self._input_task = None
        self.signals, self.pubsub, self._runtime = signals, pubsub, None
        self.copilot_notifications = CopilotNotifications(pubsub)
        self._exit_locks = {}
        self._exit_input_locks = {}
        self.exit_calendar = ExitCalendar(market)
        self._writer_locks = WeakValueDictionary()
        self._price_locks = WeakValueDictionary()

    @property
    def market(self):
        return self.exit_calendar.market

    @market.setter
    def market(self, client):
        # Service discovery binds and replaces Market after Guardian starts.
        if client is not self.exit_calendar.market:
            self.exit_calendar.market = client
            self.exit_calendar.windows.clear()

    def require_new_entry(self):
        if not self.new_entry_enabled:
            raise OptionDomainError("OPTIONS_NEW_ENTRY_DISABLED", "New option entries are paused; protection and exits remain available.", status=503)
        if self.require_worker_readiness and not self.workers_ready:
            raise OptionDomainError("GUARDIAN_NOT_RUNNING", "New option entries require running Guardian heartbeat and input workers.", status=503)

    @property
    def workers_ready(self):
        return all(task is not None and not task.done() and not task.cancelling()
                   for task in (self._task, self._input_task)) and self._runtime is not None and self._runtime.ready.is_set()

    def _orders(self):
        require(self.orders is not None, "GUARDIAN_ORDERS_UNAVAILABLE", "Guardian needs the authenticated Orders client.")
        return self.orders

    def wake_exit(self, details):
        if self._runtime is not None and details.active_close_intent_id is not None:
            self._runtime.wake_exit(details)

    async def track_confirmed_open(self, request):
        """Follow the Orders journal after acceptance; this grants no send authority."""
        scope = request.scope()
        try:
            existing = await self.repository.get(scope.protection_session_id, scope.context)
        except OptionDomainError as exc:
            if exc.code != 'PROTECTION_NOT_FOUND':
                raise
        else:
            require(existing.spec == request.spec and existing.reservation_id is None,
                    'PROTECTION_SCOPE_CONFLICT', 'The tracking session belongs to another opening.')
            return existing
        # Tracking needs the retained opening command. Live journal coverage
        # is checked separately when observing positions or authorizing an exit.
        orders = (await self._orders().research_snapshot(scope)).protection
        require(orders.query == scope, 'PROTECTION_SCOPE_CONFLICT',
                'Orders returned another tracking scope.')
        group = next((item.order_group for item in orders.groups if item.order_group.order_group_id == request.order_id+'_open'), None)
        require(group is not None and group.model_copy(update={'status':'PENDING'}) == request.command(group.guardian_epoch).order_group,
                'PROTECTION_SCOPE_CONFLICT', 'Risk can only track an exact opening already accepted by Orders.')
        lease = await self._orders().claim_writer(scope.protection_session_id, WriterLeaseClaim(context=scope.context,
            guardian_instance_id=self.instance_id, command_id="track-" + str(uuid4())))
        return await self.repository.track_confirmed_open(request, orders, lease)

    async def heartbeat(self, details):
        async with self._writer_locks.setdefault(details.session.protection_session_id, asyncio.Lock()):
            return await self._heartbeat(details)

    async def _heartbeat(self, details):
        state, orders = details.session, self._orders()
        renewal_failure = None
        if state.guardian_owner == self.instance_id and state.lease_expires_at is not None and utc_datetime(state.lease_expires_at) > datetime.now(timezone.utc):
            # Renewal itself checks the current Orders owner/epoch/emergency
            # fence. Do not poll emergency status before every lease keepalive.
            try:
                lease = await orders.renew_writer(state.protection_session_id, WriterLeaseRenew(context=state.execution_target,
                    guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch, command_id='renew-' + str(uuid4())))
                return await self.repository.record_lease(lease)
            except OptionDomainError as exc:
                if exc.code not in {'WRITER_FENCED', 'WRITER_LEASE_EXPIRED', 'EMERGENCY_WRITER_ACTIVE'}:
                    raise
                renewal_failure = exc
        # A returning Guardian must first observe Orders' emergency ownership.
        emergency = await orders.emergency_status(state.protection_session_id, state.execution_target)
        if emergency is not None:
            require(emergency.phase == "CLOSED", "EMERGENCY_WRITER_ACTIVE", "Orders is still reconciling the user-authorized emergency exit.")
            writer = await orders.writer_lease(state.protection_session_id, state.execution_target)
            if writer.guardian_instance_id != self.instance_id:
                lease = await orders.claim_writer(state.protection_session_id, WriterLeaseClaim(context=state.execution_target,
                    guardian_instance_id=self.instance_id, expected_epoch=writer.guardian_epoch, command_id="emergency-return-" + str(uuid4())))
                return await self.repository.record_lease(lease)
        if renewal_failure is not None:
            if renewal_failure.code in {'WRITER_FENCED', 'WRITER_LEASE_EXPIRED'}:
                writer = await orders.writer_lease(state.protection_session_id, state.execution_target)
                if (writer.guardian_instance_id == self.instance_id and
                        utc_datetime(writer.expires_at) > datetime.now(timezone.utc)):
                    return await self.repository.record_lease(writer)
            raise renewal_failure
        # Orders DB decides validity; a recovery reads the emergency state once.
        claim = WriterLeaseClaim(context=state.execution_target, guardian_instance_id=self.instance_id,
            expected_epoch=state.guardian_epoch, command_id="recover-" + str(uuid4()))
        try:
            lease = await orders.claim_writer(state.protection_session_id, claim)
        except OptionDomainError as exc:
            if exc.code != 'WRITER_EPOCH_CONFLICT':
                raise
            # Orders may have committed the prior claim while its response or
            # Risk's local receipt write failed. Re-read the authoritative fence.
            writer = await orders.writer_lease(state.protection_session_id, state.execution_target)
            claim = WriterLeaseClaim(context=state.execution_target, guardian_instance_id=self.instance_id,
                expected_epoch=writer.guardian_epoch, command_id="recover-" + str(uuid4()))
            lease = await orders.claim_writer(state.protection_session_id, claim)
        return await self.repository.record_lease(lease)

    async def run_once(self):
        after = ""
        while True:
            batch = await self.repository.active(after=after)
            for details in batch:
                try:
                    current = await self.heartbeat(details)
                    await self.repository.evaluate(current.session.protection_session_id, current.session.execution_target,
                        owner=self.instance_id, epoch=current.session.guardian_epoch, time_only=True)
                except OptionDomainError as exc:
                    LOGGER.warning("Option Guardian session %s unavailable: %s", details.session.protection_session_id, exc.code)
            if len(batch) < 100:
                return
            after = batch[-1].session.protection_session_id

    async def observe(self, details, *, refresh_account=True, account_update=ACCOUNT_READ):
        state = details.session
        # The scoped financial snapshot checks the native journal head and
        # catches up if needed. A separate sync can stall the writer lease
        # before the protection read has even started.
        query = ProtectionOrdersQuery(context=state.execution_target, protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
        orders = await self._orders().protection_snapshot(query)
        if any(ALLOCATION_CHANGED in group.progress_reasons for group in orders.groups):
            # Stop any successor before reconciling a changed predecessor fill.
            # The original release proof and quantities remain immutable.
            await self.repository.begin_residual(state.protection_session_id, state.execution_target,
                owner=self.instance_id, epoch=state.guardian_epoch)
            working = [item for item in orders.groups if item.order_group.status not in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}]
            for item in working:
                if item.order_group.status != "CANCEL_PENDING":
                    await self._orders().cancel_group(item.order_group.order_group_id, OptionCancelRequest(
                        context=state.execution_target, command_id="allocation-cancel-" + str(uuid4()),
                        expected_version=item.resource_version, reason="EXECUTION_CORRECTION"))
            if not working:
                await self._orders().reconcile_allocations(ProtectionTerminalRequest(query=query,
                    guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch))
                orders = await self._orders().protection_snapshot(query)
        from .options_protection import ACCOUNT_UNOBSERVED
        account = ACCOUNT_UNOBSERVED if account_update is ACCOUNT_UNOBSERVED else None
        settlement = EXIT_EXPIRY_SETTLEMENT_PENDING in getattr(details, 'health_reasons', ())
        if not settlement and (details.active_close_intent_id is not None or
                              (details.exit_policy_override or details.spec.exit_policy).overnight != 'REVIEW_DAILY'):
            account = None
        elif account_update is ACCOUNT_READ and self.account is not None:
            try:
                observed_account = await self.account.snapshot(state.execution_target, refresh=refresh_account)
                require(observed_account.observation.execution_target == state.execution_target,
                    'EXECUTION_TARGET_CHANGED', 'Cached Account evidence differs from this protection scope.')
                account = observed_account
                # Native account reads can take several seconds and deliver
                # executions. Observe the resulting journal after that read,
                # rather than submitting an already stale ownership view.
                orders = await self._orders().protection_snapshot(query)
            except OptionDomainError as exc:
                LOGGER.warning("Guardian Account observation unavailable: %s", exc.code)
        # Account unavailability cannot erase already committed Orders fills.
        return await self.repository.record_inputs(orders, account, owner=self.instance_id, epoch=state.guardian_epoch)

    async def underlying_input(self, details):
        policy = details.exit_policy_override or details.spec.exit_policy
        if self.market is None or policy.rule is None or policy.rule.mode != 'trailSpot':
            return None
        from ati_shared_sdk.common.options.underlying_market import UnderlyingScope
        try:
            return await self.market.underlying_snapshot(UnderlyingScope(context=details.session.execution_target,
                underlying=details.spec.legs[0].contract.underlying))
        except OptionDomainError:
            return None

    async def protection_quote(self, details):
        state, spec = details.session, details.spec
        actual={leg.leg_id:leg.signed_contracts for leg in state.actual_legs} if getattr(details,'managed_leg_exits',False) else None
        legs=[leg.model_copy(update={'ratio':1 if leg.ratio>0 else -1}) for leg in spec.legs if actual.get(leg.leg_id)] if actual is not None else spec.legs
        bindings=[b for b in spec.bindings if b.leg_id in {l.leg_id for l in legs}]
        if self.market is not None and legs:
            try:
                return await self.market.snapshot(OptionMarketQuery(context=state.execution_target, legs=legs,
                    bindings=bindings, purpose="PROTECTION", max_age_ms=spec.entry_policy.max_quote_age_ms,
                    max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms))
            except OptionDomainError:
                return None
        return None

    async def evaluate(self, details, *, observation_only=False, armed_only=False):
        state = details.session
        # Financial observations and dedicated price events may both wake a
        # session. Capture each price *after* its slot opens, so a preceding
        # evaluation cannot commit a newer trail before an older snapshot.
        async with self._price_locks.setdefault(state.protection_session_id, asyncio.Lock()):
            market, underlying = await asyncio.gather(self.protection_quote(details), self.underlying_input(details))
            return await self.repository.evaluate(state.protection_session_id, state.execution_target,
                owner=self.instance_id, epoch=state.guardian_epoch, market=market, underlying=underlying,
                observation_only=observation_only, armed_only=armed_only)

    def exit_quote_superseded(self, details, market):
        compare = getattr(self._runtime, 'option_book_superseded', None)
        return compare is not None and compare(details.session.protection_session_id, market.quotes)

    async def exit_inputs(self, details, *, reuse_observed_orders=True):
        state = details.session
        legs = self.exit_legs(details)
        await self.require_exit_window(details, legs)
        require(self.market is not None, 'EXIT_BLOCKED_PRICE', 'Closing needs executable native quotes.')
        query = ProtectionOrdersQuery(context=state.execution_target, protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
        market_query = OptionMarketQuery(context=state.execution_target, legs=legs,
            bindings=[b for b in details.spec.bindings if b.leg_id in {leg.leg_id for leg in legs}], purpose='PROTECTION',
            max_age_ms=details.spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=details.spec.entry_policy.max_leg_skew_ms)

        # Observe() may just have obtained this exact round's current Orders
        # proof. Its clock and journal checks still apply at both handoffs.
        retained = getattr(details, 'orders_evidence', None)
        now = datetime.now(timezone.utc)
        observed_market = getattr(details, 'market_evidence', None)

        async def current_market():
            if (observed_market is not None and observed_market.query == market_query and observed_market.executable
                    and utc_datetime(observed_market.expires_at) > now + timedelta(milliseconds=500)
                    and protection_quotes_in_order(details, observed_market.quotes)
                    and not self.exit_quote_superseded(details, observed_market)):
                return observed_market
            return await self.market.snapshot(market_query)

        async def current_orders():
            if (reuse_observed_orders and retained is not None and retained.query == query
                    and 0 <= (now - utc_datetime(retained.ownership.as_of)).total_seconds() < 1
                    and not {'BROKER_JOURNAL_UNAVAILABLE','BROKER_JOURNAL_LAG'}.intersection(retained.ownership.quality_reasons)):
                return retained
            return await self._orders().protection_snapshot(query)

        # These reads do not send a native order. Risk still checks the
        # current writer, complete Orders evidence and quote under its lock.
        results = await asyncio.gather(self._renew_exit_writer(state), current_orders(), current_market(),
            return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        _, orders, market = results
        # An Orders refresh can itself take longer than the whole BBO window.
        # Check the shorter-lived price *after* that refresh, then validate
        # both source clocks together. Never carry forward a later read time.
        if (datetime.now(timezone.utc) - utc_datetime(orders.ownership.as_of)).total_seconds() >= 4:
            orders = await self._orders().protection_snapshot(query)
        if utc_datetime(market.expires_at) <= datetime.now(timezone.utc) or self.exit_quote_superseded(details, market):
            market = await self.market.snapshot(market_query)
        now = datetime.now(timezone.utc)
        require(market.executable and now < utc_datetime(market.expires_at) and not self.exit_quote_superseded(details, market),
                'EXIT_BLOCKED_PRICE', 'Closing needs current executable quotes for this order.')
        require_current_round_orders(orders, now=now)
        return (orders, None), market

    @staticmethod
    def exit_legs(details):
        residual = getattr(details, 'residual_exit', False)
        if residual or details.selected_leg_ids or details.managed_leg_exits:
            return close_selection(details, residual=residual)[0]
        return details.spec.legs

    async def require_exit_window(self, details, legs, *, clear_wait=True):
        state = details.session
        now = datetime.now(timezone.utc)
        preloaded = getattr(self._runtime, 'schedule_calendar', None)
        if preloaded is not None:
            preloaded(details, legs, now=now)
        waiting = await self.exit_calendar.dispatch_wait(details, legs, now=now, cached_only=preloaded is not None)
        if waiting is not None:
            code, resume = waiting
            if self._runtime is not None:
                self._runtime.schedule(state.protection_session_id, 'exit_session', resume)
            message = ('The broker close window is not open.' if code == EXIT_SESSION_CLOSED
                       else 'The broker close window could not be verified.')
            raise OptionDomainError(code, message + ' The original exit remains pending.')
        if clear_wait and EXIT_SESSION_WAIT.intersection(getattr(details, 'health_reasons', ())):
            await self.repository.clear_exit_session_wait(state.protection_session_id, state.execution_target,
                owner=self.instance_id, epoch=state.guardian_epoch)

    async def enforce_expiry_deadline(self, details, *, market_closed=False):
        state = details.session
        if EXIT_EXPIRY_SETTLEMENT_PENDING in getattr(details, 'health_reasons', ()):
            return details
        legs = owned_option_legs(details)
        if not legs:
            return details
        now = datetime.now(timezone.utc)
        preload = getattr(self._runtime, 'schedule_calendar', None)
        due, cutoff = await self.exit_calendar.expiry_deadline(details, legs, now=now, cached_only=preload is not None)
        if preload is not None and cutoff is None and any(leg.contract.expiry == ny_date(now) for leg in legs):
            preload(details, legs, now=now)
        now = datetime.now(timezone.utc)
        if cutoff is not None:
            if now >= cutoff:
                return await self.repository.input_failure(state.protection_session_id, state.execution_target,
                    owner=self.instance_id, epoch=state.guardian_epoch, reason=EXIT_EXPIRY_SETTLEMENT_PENDING)
            if self._runtime is not None:
                self._runtime.schedule(state.protection_session_id, 'expiry_cutoff', cutoff)
        if market_closed:
            return details
        if details.active_close_intent_id is not None and details.close_reason not in {'USER', 'PROFIT_STAGE'}:
            return details
        if due is None:
            return details
        if now < due:
            if self._runtime is not None:
                self._runtime.schedule(state.protection_session_id, 'expiry_exit', due)
            return details
        return await self.repository.evaluate(state.protection_session_id, state.execution_target,
            owner=self.instance_id, epoch=state.guardian_epoch, time_only=True, expiry_due_at=utc_string(due))

    async def _renew_exit_writer(self, state):
        require(state.guardian_owner == self.instance_id and state.lease_expires_at is not None,
                'WRITER_FENCED', 'Closing must keep the writer that verified the current round.')
        # Renew before grabbing short-lived quotes or balances. Otherwise
        # the lease may truncate the permit before Orders can receive it.
        if utc_datetime(state.lease_expires_at) - datetime.now(timezone.utc) >= timedelta(seconds=12):
            return
        # The deadline heartbeat uses the same lock through its receipt write.
        # Otherwise two valid renewals can be persisted in reverse order.
        async with self._writer_locks.setdefault(state.protection_session_id, asyncio.Lock()):
            lease = await self._orders().renew_writer(state.protection_session_id, WriterLeaseRenew(
                context=state.execution_target, guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch,
                command_id='close-lease-' + str(uuid4())))
            return await self.repository.record_lease(lease)

    async def close(self, details):
        from ati_shared_sdk.common.options.account_evidence import account_key
        key = account_key(details.session.execution_target)
        async with self._exit_locks.setdefault(key, asyncio.Lock()):
            try:
                return await self._close_current(details)
            except (OptionDomainError, TimeoutError) as error:
                if details.active_close_intent_id:
                    record(LOGGER, exit_trace(details.active_close_intent_id), 'EXIT_ATTEMPT_FAILED', mark(),
                           lane='EXIT', environment=details.session.execution_target.environment,
                           outcome=getattr(error, 'code', 'EXIT_TIMEOUT'))
                raise

    async def submit_close(self, authority):
        command = authority.command
        group = command.order_group
        trace = exit_trace(group.intent_id)
        facts = {'attempt_id': order_attempt(group.order_group_id), 'lane': 'EXIT',
                 'environment': group.execution_target.environment}
        orders = self._orders()
        record(LOGGER, trace, 'EXIT_ORDERS_CALL_STARTED', mark(), **facts)
        try:
            receipt = await orders.submit_group(command)
        except (OptionDomainError, TimeoutError) as error:
            record(LOGGER, trace, 'EXIT_ORDERS_RESULT', mark(), **facts,
                   outcome=getattr(error, 'code', 'ORDERS_OUTCOME_UNKNOWN'))
            raise
        status = receipt.status if isinstance(receipt, CommandAccepted) else 'RECEIPT_STATUS_UNAVAILABLE'
        record(LOGGER, trace, 'EXIT_ORDERS_RESULT', mark(), **facts, outcome=status)
        return receipt

    async def _close_current(self, details):
        state = details.session
        for attempt in range(2):
            details = await self.repository.get(state.protection_session_id, state.execution_target)
            state = details.session
            market, inputs = None, None
            if details.close_authorization is None:
                inputs, market = await self.exit_inputs(details)
            else:
                retained = getattr(details.close_authorization, 'market', None)
                await self.require_exit_window(details, retained.query.legs if retained is not None else details.spec.legs)
            try:
                authority = await self.repository.authorize_close(state.protection_session_id, state.execution_target,
                    owner=self.instance_id, epoch=state.guardian_epoch, market=market, inputs=inputs)
            except OptionDomainError as exc:
                # The proof can expire while waiting for the shared account
                # transaction. This is a declined *local preparation*. Its
                # transaction rolled back, so reacquire both sources outside
                # the lock and re-read any concurrently committed permit.
                if attempt or inputs is None or exc.code not in EXIT_INPUT_EXPIRY:
                    raise
                continue
            break
        # An ambiguous Orders result retains the original command and permit.
        # Only the local preparation above may reacquire evidence.
        return await self.submit_close(authority)

    async def finalize(self, details, *, abort_unaccepted=False):
        state = details.session
        if state.status == "CLOSED":
            return details
        query = ProtectionOrdersQuery(context=state.execution_target, protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
        if abort_unaccepted:
            require(details.entry_authorization is not None, "ENTRY_COMMAND_MISSING", "Unaccepted cleanup needs the retained opening command.")
        receipt = await self._orders().reconcile_protection(ProtectionTerminalRequest(query=query,
            guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch,
            unaccepted_command=details.entry_authorization.command if abort_unaccepted else None))
        # The same locked Orders transaction now binds post-release slot
        # versions. A second full projection would consume the account window.
        return await self.repository.finalize(receipt, receipt.orders, receipt.account,
            owner=self.instance_id, epoch=state.guardian_epoch)

    async def replace_close(self, details):
        from ati_shared_sdk.common.options.account_evidence import account_key
        key = account_key(details.session.execution_target)
        async with self._exit_locks.setdefault(key, asyncio.Lock()):
            return await self._replace_close_current(details)

    async def cancel_stale_protective_close(self, details, prior):
        group, spec = prior.order_group, details.spec
        if sum(item.dispatch_attempted for item in details.orders_evidence.groups
                if item.order_group.intent_id == group.intent_id) >= spec.order_policy.max_attempts:
            return
        market = await self.protection_quote(details)
        now = datetime.now(timezone.utc)
        if (market is None or not market.executable or market.execution_shape is None
                or not utc_datetime(market.observed_at) <= now < utc_datetime(market.expires_at)
                or not protection_quotes_in_order(details, market.quotes)):
            return
        shape = market.execution_shape
        tick = shape.get('net_tick')
        if shape.get('route') != 'NATIVE' or tick is None:
            return
        quote = quote_value(spec.legs, market.quotes, now=now, purpose='CLOSE',
            max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
            allowed_sources=frozenset({(group.execution_target.broker, market.feed)}), execution_target=group.execution_target)
        if quote.value is None or quote.reasons:
            return
        crossing = conservative_limit(decimal_string(-quote.value), tick)
        if crossing == 0 and not shape.get('zero_net_price'):
            if len(spec.legs) == 1 or not shape.get('native_combo'):
                return
            # The existing close builder uses one favorable tick on venues
            # that cannot route a zero-priced combo.
            crossing = -decimal_value(tick)
        if crossing <= decimal_value(group.signed_limit):
            return
        await self.require_exit_window(details, spec.legs)
        if datetime.now(timezone.utc) >= utc_datetime(market.expires_at) or self.exit_quote_superseded(details, market):
            return
        # Orders fences cancellation by the current writer and native group
        # version. Only a later terminal receipt may authorize a successor.
        await self._orders().cancel_group(group.order_group_id, OptionCancelRequest(
            context=group.execution_target, command_id=f'protect-reprice-{group.order_group_id}-{prior.resource_version}',
            expected_version=prior.resource_version, reason='PROTECTION_REPRICE'))

    async def _replace_close_current(self, details):
        state = details.session
        legs = self.exit_legs(details)
        await self.require_exit_window(details, legs)
        predecessor = state.active_close_group_id
        intent_id = details.active_close_intent_id
        query = ProtectionOrdersQuery(context=state.execution_target, protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
        # Reconciliation itself verifies this writer after collecting the Orders journal.
        details = await self._renew_exit_writer(state) or details
        receipt = None
        for attempt in range(2):
            require(details.session.guardian_owner == self.instance_id and details.session.guardian_epoch == state.guardian_epoch,
                    'WRITER_FENCED', 'A replacement must retain the writer that observed its predecessor.')
            require(details.active_close_intent_id == intent_id and details.session.active_close_group_id == predecessor,
                    'REPLACEMENT_SCOPE_CONFLICT', 'The intent or the predecessor changed while preparing its replacement.')
            retained = details.close_authorization
            if retained is not None and retained.replaces_group_id == predecessor:
                # Revalidate the committed authority without repricing an ambiguous command.
                await self.repository.close_permit(intent_id, retained.permit.permit_id, state.execution_target)
                authority = retained
                break
            if receipt is None:
                receipt = await self._orders().reconcile_replacement(ProtectionReplacementRequest(query=query,
                    order_group_id=predecessor, guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch))
            try:
                # Reconciliation can release allocations and increments the predecessor version.
                # The current Orders proof must follow it, even when observe() ran moments ago.
                inputs, market = await self.exit_inputs(details, reuse_observed_orders=False)
                authority = await self.repository.authorize_replacement(receipt, owner=self.instance_id,
                    epoch=state.guardian_epoch, market=market, inputs=inputs)
                break
            except OptionDomainError as exc:
                if attempt or exc.code not in EXIT_INPUT_EXPIRY:
                    raise
                details = await self.repository.get(state.protection_session_id, state.execution_target)
        # An uncertain transport outcome belongs to this exact command.
        return await self.submit_close(authority)

    async def complete_partial_close(self,details,group_id,*,canceled=False):
        state=details.session
        query=ProtectionOrdersQuery(context=state.execution_target,protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id,round_id=state.round_id,plan_hash=state.plan_hash)
        receipt=await self._orders().reconcile_replacement(ProtectionReplacementRequest(query=query,
            order_group_id=group_id,purpose='CANCEL_CLOSE' if canceled else 'PARTIAL_CLOSE',
            guardian_instance_id=self.instance_id,guardian_epoch=state.guardian_epoch))
        released=await self._orders().protection_snapshot(query)
        return await self.repository.complete_partial_close(receipt,released,owner=self.instance_id,epoch=state.guardian_epoch)

    async def reduce_residual(self, details):
        state = details.session
        current = await self.repository.begin_residual(state.protection_session_id, state.execution_target,
            owner=self.instance_id, epoch=state.guardian_epoch)
        terminal = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
        working = [item for item in current.orders_evidence.groups if item.order_group.status not in terminal]
        if working:
            for item in working:
                if item.order_group.status == "CANCEL_PENDING":
                    continue
                await self._orders().cancel_group(item.order_group.order_group_id, OptionCancelRequest(
                    context=state.execution_target, command_id="residual-cancel-" + str(uuid4()),
                    expected_version=item.resource_version, reason="RESIDUAL"))
            return None
        legs, _, _ = close_selection(current, residual=True)
        await self.require_exit_window(current, legs)
        prior = next((item.order_group.order_group_id for item in current.orders_evidence.groups if item.active_close), None)
        if prior is None and current.recovery is not None:
            # A new recovery exit is anchored to its retained notice, not to
            # the already consumed replacement link of a historical group.
            require(self.market is not None, "EXIT_BLOCKED_PRICE", "Recovery needs current leg quotes.")
            market = await self.market.snapshot(OptionMarketQuery(context=state.execution_target, legs=legs,
                bindings=[item for item in current.spec.bindings if item.leg_id in {leg.leg_id for leg in legs}], purpose="PROTECTION",
                max_age_ms=current.spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=current.spec.entry_policy.max_leg_skew_ms))
            authority = await self.repository.authorize_close(state.protection_session_id, state.execution_target,
                owner=self.instance_id, epoch=state.guardian_epoch, market=market)
            return await self._orders().submit_group(authority.command)
        if prior is None:
            openings = [item.order_group.order_group_id for item in current.orders_evidence.groups if item.order_group.action == "OPEN"]
            require(bool(openings), "ORDER_RECONCILIATION_REQUIRED", "Residual reduction needs its original opening history.")
            prior = openings[-1]
        receipt = await self._orders().reconcile_replacement(ProtectionReplacementRequest(query=current.orders_evidence.query,
            order_group_id=prior, purpose="FLATTEN", guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch))
        current = await self.observe(current)
        legs, _, _ = close_selection(current, residual=True)
        await self.require_exit_window(current, legs)
        require(self.market is not None, "EXIT_BLOCKED_PRICE", "Residual reduction needs executable leg quotes.")
        market = await self.market.snapshot(OptionMarketQuery(context=state.execution_target, legs=legs,
            bindings=[item for item in current.spec.bindings if item.leg_id in {leg.leg_id for leg in legs}], purpose="PROTECTION",
            max_age_ms=current.spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=current.spec.entry_policy.max_leg_skew_ms))
        authority = await self.repository.authorize_replacement(receipt, owner=self.instance_id, epoch=state.guardian_epoch, market=market)
        return await self._orders().submit_group(authority.command)

    async def recover_once(self):
        from ati_shared_sdk.common.options.recovery import OptionRecoveryActivate
        after = ""
        while True:
            targets = await self.repository.recovery_targets(after=after)
            for _, target in targets:
                try:
                    notices = await self._orders().recoveries(target)
                    for notice in notices.items:
                        details = await self.repository.get(notice.protection_session_id, target)
                        if (notice.phase == "ACTIVE" and details.recovery is not None
                                and details.recovery.recovery_id == notice.recovery_id and details.session.status != "CLOSED"):
                            continue
                        lease = await self._orders().claim_writer(notice.protection_session_id, WriterLeaseClaim(context=target,
                            guardian_instance_id=self.instance_id, command_id="recover-exposure-" + str(uuid4())))
                        # Claiming an unexpired lease for the same owner does
                        # not extend it. Renew before the independent HTTP/DB
                        # recovery work, using exactly the returned fence.
                        lease = await self._orders().renew_writer(notice.protection_session_id, WriterLeaseRenew(context=target,
                            guardian_instance_id=self.instance_id, guardian_epoch=lease.guardian_epoch,
                            command_id="renew-recovery-" + str(uuid4())))
                        query = ProtectionOrdersQuery(context=target, protection_session_id=notice.protection_session_id,
                            basket_id=notice.basket_id, round_id=notice.round_id, plan_hash=notice.plan_hash)
                        orders = await self._orders().protection_snapshot(query)
                        details = await self.repository.restore_exposure(notice, orders, lease)
                        if details.session.guardian_owner != self.instance_id or details.session.guardian_epoch != lease.guardian_epoch:
                            details = await self.repository.record_lease(lease)
                        activated = await self._orders().activate_recovery(OptionRecoveryActivate(context=target, recovery_id=notice.recovery_id,
                            guardian_instance_id=self.instance_id, guardian_epoch=lease.guardian_epoch, close_intent_id=details.active_close_intent_id))
                        await self.repository.activate_recovery(activated, owner=self.instance_id, epoch=lease.guardian_epoch)
                except OptionDomainError as exc:
                    LOGGER.warning("Late option exposure remains fenced: %s", exc.code)
            if len(targets) < 100:
                return
            after = targets[-1][0]

    async def advance(self, details, *, refresh_account=True, observe=True, observation_only=False, account_observed=None,
                      market_closed=False):
        kwargs = dict(refresh_account=refresh_account, observe=observe,
            observation_only=observation_only, account_observed=account_observed, market_closed=market_closed)
        if details.active_close_intent_id is not None and any(leg.signed_contracts for leg in details.session.actual_legs):
            from ati_shared_sdk.common.options.account_evidence import account_key
            key = account_key(details.session.execution_target)
            # Queue before observation writes as well as source acquisition.
            # Otherwise other rounds keep rewriting the shared Risk account
            # while the current round's funds and three-second BBO age out.
            async with self._exit_input_locks.setdefault(key, asyncio.Lock()):
                details = await self.repository.get(details.session.protection_session_id,
                    details.session.execution_target)
                return await self._advance_current(details, **kwargs)
        return await self._advance_current(details, **kwargs)

    async def _advance_current(self, details, *, refresh_account=True, observe=True, observation_only=False, account_observed=None,
                               market_closed=False):
        state = details.session
        if state.guardian_owner != self.instance_id or state.lease_expires_at is None or utc_datetime(state.lease_expires_at) <= datetime.now(timezone.utc):
            return
        current = details
        try:
            if market_closed:
                reason = self.exit_calendar.closed_exit_reason(details, now=datetime.now(timezone.utc))
                if reason is not None:
                    current = await self.repository.input_failure(state.protection_session_id, state.execution_target,
                        owner=self.instance_id, epoch=state.guardian_epoch, reason=reason)
            # Publish a known wait before quote or Account reads can fail.
            # Continue processing genuine financial changes and cancellations.
            waiting_for_session = False
            if (not market_closed and details.active_close_intent_id is not None and details.close_authorization is None
                    and state.active_close_group_id is None and any(leg.signed_contracts for leg in state.actual_legs)):
                owned = {leg.leg_id for leg in state.actual_legs if leg.signed_contracts}
                legs = [leg for leg in details.spec.legs if leg.leg_id in owned]
                try:
                    await self.require_exit_window(details, legs, clear_wait=False)
                except OptionDomainError as exc:
                    if exc.code not in EXIT_SESSION_WAIT and exc.code != EXIT_SESSION_EXPIRED:
                        raise
                    waiting_for_session = True
                    if exc.code not in details.health_reasons:
                        current = await self.repository.input_failure(state.protection_session_id, state.execution_target,
                            owner=self.instance_id, epoch=state.guardian_epoch, reason=exc.code)
                    if not observe:
                        return current
            if observe:
                kwargs = dict(refresh_account=refresh_account)
                if observation_only and not refresh_account:
                    from .options_protection import ACCOUNT_UNOBSERVED
                    kwargs['account_update'] = (ACCOUNT_READ if account_observed is True else
                        None if account_observed is False else ACCOUNT_UNOBSERVED)
                current = await self.observe(current, **kwargs)
            if current.orders_evidence is None:
                return current if waiting_for_session or market_closed else await self.evaluate(current, observation_only=observation_only)
            current = await self.enforce_expiry_deadline(current, market_closed=market_closed)
            authority = current.close_authorization
            if (authority is not None and utc_datetime(authority.command.expires_at) <= datetime.now(timezone.utc)
                    and all(item.order_group.order_group_id != authority.command.order_group.order_group_id
                        for item in current.orders_evidence.groups)):
                proof = await self._orders().prove_unaccepted_close(authority.command)
                current = await self.repository.retire_unaccepted_close(proof, owner=self.instance_id,
                    epoch=current.session.guardian_epoch)
            expired_closes = [item for item in current.orders_evidence.groups
                if item.order_group.action != 'OPEN' and item.order_group.status == 'PENDING'
                and current.close_authorization is not None
                and current.close_authorization.command.order_group.order_group_id == item.order_group.order_group_id
                and utc_datetime(current.close_authorization.command.expires_at) <= datetime.now(timezone.utc)]
            if expired_closes:
                for item in expired_closes:
                    await self._orders().cancel_group(item.order_group.order_group_id, OptionCancelRequest(
                        context=state.execution_target, command_id='unsent-close-'+str(uuid4()),
                        expected_version=item.resource_version, reason='EXPIRED_BEFORE_SEND'))
                return
            openings = [item for item in current.orders_evidence.groups
                if item.order_group.action == "OPEN" and item.order_group.status not in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}]
            owns_exposure = any(leg.signed_contracts for leg in current.session.actual_legs)
            if (current.reservation_id is None and not owns_exposure and current.active_close_intent_id is None
                    and datetime.now(timezone.utc) < utc_datetime(current.spec.entry_policy.entry_deadline)
                    and any(item.reprice_request is not None for item in current.orders_evidence.groups)):
                # A terminal predecessor with a user price instruction is
                # not the end of this round. Orders owns the successor.
                return
            cancel_openings = bool(openings) and (current.active_close_intent_id is not None
                and (current.reservation_id is not None or owns_exposure))
            entry_window_closed = bool(openings) and not within_entry_window(current.spec, utc_datetime(current.orders_evidence.ownership.as_of))
            cancel_requested = False
            for item in openings:
                # The command expiry fences a native send, not the lifetime
                # of an already-sent DAY order. SENDING/UNKNOWN must recover
                # their original receipt; a proved-unsent attempt returns to
                # PENDING in Orders before it can be retired here. Never use
                # a predecessor's expired credential to cancel its successor.
                authority = current.entry_authorization
                unsent_expired = (item.order_group.status == 'PENDING' and authority is not None
                    and authority.command.order_group.order_group_id == item.order_group.order_group_id
                    and utc_datetime(authority.command.expires_at) <= utc_datetime(current.orders_evidence.ownership.as_of))
                if cancel_openings or entry_window_closed or unsent_expired:
                    cancel_requested = True
                    if item.order_group.status != 'CANCEL_PENDING':
                        await self._orders().cancel_group(item.order_group.order_group_id, OptionCancelRequest(
                            context=state.execution_target, command_id="entry-cancel-" + str(uuid4()),
                            expected_version=item.resource_version, reason=current.close_reason or
                                ('ENTRY_DEADLINE' if entry_window_closed else 'EXPIRED_BEFORE_SEND')))
            if cancel_requested:
                return
            if (current.orders_evidence.groups and not any(leg.signed_contracts for leg in current.session.actual_legs)
                    and all(item.order_group.status in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
                            for item in current.orders_evidence.groups)):
                await self.finalize(current)
                return
            if (current.entry_authorization is not None and current.orders_evidence is not None
                    and not current.orders_evidence.groups and not any(leg.signed_contracts for leg in current.session.actual_legs)
                    and (current.active_close_intent_id is not None
                        or utc_datetime(current.entry_authorization.command.expires_at) <= utc_datetime(current.orders_evidence.ownership.as_of))):
                await self.finalize(current, abort_unaccepted=True)
                return
            if current.session.status == "FLAT_PENDING_RECONCILE":
                await self.finalize(current)
                return
            canceled_group = getattr(current, 'close_cancel_group_id', None)
            if canceled_group is not None:
                prior = next((item for item in current.orders_evidence.groups
                              if item.order_group.order_group_id == canceled_group), None)
                if prior is None or prior.order_group.status in {'CANCEL_PENDING', 'SUBMISSION_UNKNOWN'}:
                    return
                if prior.order_group.status in {'CANCELED','REJECTED','EXPIRED','FILLED'}:
                    await self.complete_partial_close(current, canceled_group, canceled=prior.order_group.status != 'FILLED')
                else:
                    await self._orders().cancel_group(canceled_group, OptionCancelRequest(context=state.execution_target,
                        command_id=f'close-cancel-{canceled_group}-{prior.resource_version}',
                        expected_version=prior.resource_version, reason='USER'))
                return
            if waiting_for_session:
                return current
            settling = EXIT_EXPIRY_SETTLEMENT_PENDING in getattr(current, 'health_reasons', ())
            if not market_closed and not settling and (current.residual_exit or current.session.status == "RESIDUAL_EXPOSURE") and any(
                    leg.signed_contracts for leg in current.session.actual_legs):
                await self.reduce_residual(current)
                return
            closing_all = (owns_exposure and current.active_close_intent_id is not None
                and current.close_reason != 'PROFIT_STAGE'
                and not getattr(current, 'selected_leg_ids', None)
                and not getattr(current, 'managed_leg_exits', False)
                and getattr(current, 'requested_groups', None) in {None, current.spec.groups})
            # A durable full-exit intent is already irreversible by later
            # trigger evaluation. Observe fills above, then spend the short
            # quote window on the actual close/replacement input checks below.
            # Partial/managed exits still evaluate every remaining leg's rules.
            if not market_closed and not closing_all and not settling:
                current = await self.evaluate(current, observation_only=observation_only)
            previous_id=current.session.active_close_group_id or (current.close_authorization.command.order_group.order_group_id
                if current.close_authorization is not None else None)
            prior = next((item for item in current.orders_evidence.groups
                if item.order_group.order_group_id == previous_id), None) if current.orders_evidence else None
            if prior is not None and prior.order_group.action in {'CLOSE','REDUCE_RESIDUAL'} and prior.order_group.status=='FILLED':
                await self.complete_partial_close(current,previous_id)
                return
            if market_closed or settling:
                return
            if prior is not None and prior.order_group.action=='REDUCE_RESIDUAL' and getattr(current,'managed_leg_exits',False) and not getattr(current,'selected_leg_ids',None) and prior.order_group.status in {'CANCELED','REJECTED','EXPIRED'}:
                await self.reduce_residual(current)
                return
            if prior is not None and prior.order_group.action=='REDUCE_RESIDUAL' and getattr(current,'selected_leg_ids',None) and prior.order_group.status in {'CANCELED','REJECTED','EXPIRED'}:
                if current.selected_close_retry or prior.reprice_request is not None:
                    await self.replace_close(current)
                else:
                    await self.repository.input_failure(state.protection_session_id,state.execution_target,owner=self.instance_id,epoch=state.guardian_epoch,reason='SELECTED_CLOSE_REJECTED')
                return
            if prior is not None and prior.order_group.action == "CLOSE" and prior.order_group.status in {"CANCELED", "REJECTED", "EXPIRED"}:
                await self.replace_close(current)
                return
            if closing_all and current.close_reason in URGENT_CLOSE_REASONS:
                working = working_close(current)
                if working is not None:
                    await self.cancel_stale_protective_close(current, working)
                    return
            if current.active_close_intent_id and current.session.active_close_group_id is None and any(
                    leg.signed_contracts for leg in current.session.actual_legs):
                await self.close(current)
        except OptionDomainError as exc:
            try:
                observed_state = current.session
                await self.repository.input_failure(observed_state.protection_session_id, observed_state.execution_target,
                    owner=self.instance_id, epoch=observed_state.guardian_epoch, reason=exc.code)
            except OptionDomainError:
                # A replaced instance cannot publish a new health state.
                pass

    async def observe_once(self):
        await self.recover_once()
        after = ""
        while True:
            batch = await self.repository.active(after=after)
            for details in batch:
                await self.advance(details)
            if len(batch) < 100:
                return
            after = batch[-1].session.protection_session_id

    def start(self):
        if self._task is None:
            require(self.signals is not None, 'EVENT_TRANSPORT_UNAVAILABLE', 'Guardian requires committed change notifications.')
            from .options_runtime import GuardianRuntime
            self._runtime = GuardianRuntime(self, self.signals, self.pubsub)
            self._task = asyncio.create_task(self._runtime.changes(), name='option-guardian-events')
            self._input_task = asyncio.create_task(self._runtime.inputs(), name='option-guardian-inputs')

    async def stop(self):
        optional_gate=getattr(self,'assessment_gate',None)
        if optional_gate is not None:await optional_gate.close()
        tasks = [task for task in (self._task, self._input_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._runtime is not None:
            await self._runtime.close()
        await self.copilot_notifications.close()
        self._runtime = None
        self._task = self._input_task = None

