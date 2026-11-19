"""Independent Risk Guardian lease recovery; never depends on Options liveness."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from contextlib import asynccontextmanager
from time import perf_counter

from ati_shared_sdk.common.options.schedule import within_entry_window
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.allocation_reconciliation import ALLOCATION_CHANGED
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim, WriterLeaseRenew
from ati_shared_sdk.common.options.protection import (
    ProtectionOrdersQuery, ProtectionTerminalRequest, ProtectionReplacementRequest,
    confirmed_orders_round, require_current_round_orders,
)
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.cancel import OptionCancelRequest
from ati_shared_sdk.common.options.residual import close_selection
from src.copilot_notifications import CopilotNotifications

LOGGER = logging.getLogger(__name__)
ACCOUNT_READ = object()
EXIT_INPUT_REFRESH = frozenset({
    'ACCOUNT_SNAPSHOT_STALE', 'ACCOUNT_CAPABILITIES_EXPIRED', 'OWNERSHIP_STALE',
    'POSITION_SNAPSHOT_STALE', 'QUOTE_EXPIRED',
})


class OptionGuardian:
    def __init__(self, repository, *, orders=None, account=None, market=None, instance_id=None, new_entry_enabled=True,
                 require_worker_readiness=False, signals=None, pubsub=None):
        self.repository, self.orders, self.account, self.market = repository, orders, account, market
        self.new_entry_enabled = new_entry_enabled
        # The production application requires both independent workers. Pure
        # domain fixtures can still drive the same operations explicitly.
        self.require_worker_readiness = require_worker_readiness
        self.instance_id = instance_id or "guardian-" + str(uuid4())
        self._task = None
        self._input_task = None
        self.entry_policy_provider = None
        self.signals, self.pubsub, self._runtime = signals, pubsub, None
        self.copilot_notifications = CopilotNotifications(pubsub)
        self._exit_locks = {}
        self._exit_input_locks = {}

    def require_new_entry(self):
        if not self.new_entry_enabled:
            raise OptionDomainError("OPTIONS_NEW_ENTRY_DISABLED", "New option entries are paused; protection and exits remain available.", status=503)
        if self.require_worker_readiness and not self.workers_ready:
            raise OptionDomainError("GUARDIAN_NOT_RUNNING", "New option entries require running Guardian heartbeat and input workers.", status=503)

    @property
    def workers_ready(self):
        return all(task is not None and not task.done() and not task.cancelling()
                   for task in (self._task, self._input_task)) and self._runtime is not None and self._runtime.ready.is_set()

    @asynccontextmanager
    async def preparation_quotes(self, request):
        runtime = self._runtime
        if runtime is None:
            yield
            return
        identity = self.repository.session_id(request.context, request.round_id)
        try:
            try:
                await runtime.warm(identity, request.spec, model=request.model_policy is not None)
            except asyncio.TimeoutError:
                raise OptionDomainError('GUARDIAN_MARKET_NOT_READY', 'Waiting for fresh native protection subscriptions.') from None
            yield
        finally:
            await runtime.release_warm(identity, request.context)

    def _orders(self):
        require(self.orders is not None, "GUARDIAN_ORDERS_UNAVAILABLE", "Guardian needs the authenticated Orders client.")
        return self.orders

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
        orders = await self._orders().protection_snapshot(scope)
        group = next((item.order_group for item in orders.groups if item.order_group.order_group_id == request.order_id+'_open'), None)
        require(group is not None and group.model_copy(update={'status':'PENDING'}) == request.command(group.guardian_epoch).order_group,
                'PROTECTION_SCOPE_CONFLICT', 'Risk can only track an exact opening already accepted by Orders.')
        lease = await self._orders().claim_writer(scope.protection_session_id, WriterLeaseClaim(context=scope.context,
            guardian_instance_id=self.instance_id, command_id="track-" + str(uuid4())))
        return await self.repository.track_confirmed_open(request, orders, lease)

    async def prepare(self, estimate, spec, *, orders_checkpoint, entry_authorization=None, account_evidence=None):
        self.require_new_entry()
        identity = self.repository.session_id(spec.execution_target, estimate.owner_id)
        lease = await self._orders().claim_writer(identity, WriterLeaseClaim(context=spec.execution_target,
            guardian_instance_id=self.instance_id, command_id="prepare-" + str(uuid4())))
        return await self.repository.prepare(estimate, spec, orders_checkpoint=orders_checkpoint, lease=lease,
            entry_authorization=entry_authorization, account_evidence=account_evidence)

    async def entry_authority(self, command, *, expected_version=None):
        from .options_entry import entry_authority
        from .options_entry_diagnostics import log_source_timing
        started = perf_counter()
        phase = 'CLAIM' if expected_version is not None else 'SEND'
        self.require_new_entry()
        if self.require_worker_readiness:
            require(self._runtime is not None and self._runtime.has_quotes(command.order_group.protection_session_id),
                'GUARDIAN_MARKET_NOT_READY', 'Opening requires current native protection quote subscriptions.')
        require(self.account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Opening needs independent Account evidence.")
        details = await self.repository.get(command.order_group.protection_session_id, command.order_group.execution_target)
        evidence = details.entry_authorization.risk_evidence if details.entry_authorization else None
        if evidence is not None:
            require(self.entry_policy_provider is not None, "EXPOSURE_POLICY_UNAVAILABLE", "Current entry policy is unavailable.")
            validate = getattr(self.entry_policy_provider, 'validate_current', None)
            if validate is not None:
                # Dynamic native observations are immutable for this prepared
                # command; claim/send validate them, never refresh their clock.
                await validate(evidence.request, evidence.policy)
            else:
                current = await self.entry_policy_provider.policy(evidence.request)
                require(current == evidence.policy, "EXPOSURE_POLICY_CHANGED", "The prepared policy was changed or withdrawn.")
        if evidence is not None and evidence.model is not None:
            from .options_model_entry import model_implementation_sha256
            require(evidence.model.implementation_sha256 == model_implementation_sha256(),
                "MODEL_IMPLEMENTATION_CHANGED", "Recalculate the prepared price after model code changes.")
        # Claim before SENDING uses new native funds. Runner's final authority
        # reads that same independently checked cache within its original 5s
        # limit; its own SENDING marker must not trigger another collection.
        try:
            if expected_version is None:
                account = await self.account.snapshot(command.order_group.execution_target, refresh=False)
            else:
                state = details.session
                reads = await asyncio.gather(
                    self.account.snapshot(command.order_group.execution_target, refresh=True),
                    self._orders().protection_snapshot(ProtectionOrdersQuery(
                        context=state.execution_target, protection_session_id=state.protection_session_id,
                        basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)),
                    return_exceptions=True)
                for result in reads:
                    if isinstance(result, BaseException):
                        raise result
                account, observed = reads
        except OptionDomainError as exc:
            log_source_timing(None, details, command, phase=phase, stage='ACCOUNT_REQUEST_REFUSED', started=started, code=exc.code)
            raise
        log_source_timing(account, details, command, phase=phase, stage='ACCOUNT_RETURNED', started=started)
        if expected_version is not None:
            # A quote worker may have marked the previous cached Account stale
            # while this native refresh was running. Reconcile fresh Orders
            # facts joined with that refresh before checking PREPARED. If a
            # newer native observation won the recording race, read its current
            # scoped proof once; never overwrite it with the earlier snapshot.
            state = details.session
            log_source_timing(account, details, command, phase=phase, stage='ORDERS_RETURNED', started=started)
            try:
                details = await self.repository.record_inputs(observed, account,
                    owner=self.instance_id, epoch=state.guardian_epoch)
            except OptionDomainError as exc:
                if exc.code != 'PROTECTION_EVIDENCE_STALE':
                    raise
                observed = await self._orders().protection_snapshot(ProtectionOrdersQuery(
                    context=state.execution_target, protection_session_id=state.protection_session_id,
                    basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash))
                details = await self.repository.record_inputs(observed, account,
                    owner=self.instance_id, epoch=state.guardian_epoch)
            log_source_timing(account, details, command, phase=phase, stage='INPUTS_RECORDED', started=started)
            admission_clock = getattr(getattr(self.repository, 'exposure', None), 'clock', None)
            handoff_now = admission_clock() if callable(admission_clock) else datetime.now(timezone.utc)
            try:
                account.require_fresh(handoff_now + timedelta(seconds=3))
            except OptionDomainError as exc:
                if exc.code not in {'ACCOUNT_SNAPSHOT_STALE', 'ACCOUNT_CAPABILITIES_EXPIRED'}:
                    raise
                # Retaining the protection observation can consume most of
                # the original funds window. Capture actual balances again
                # before claiming, without another protection write. Current
                # quantities must still agree; no old timestamp is renewed.
                refreshed = await self.account.snapshot(command.order_group.execution_target, refresh=True)
                require(refreshed.observation.execution_target == command.order_group.execution_target
                    and refreshed.ownership.lots == account.ownership.lots,
                    'ACCOUNT_CHECKPOINT_CHANGED', 'Owned quantities changed during the entry handoff.')
                refreshed.require_fresh(admission_clock() if callable(admission_clock) else datetime.now(timezone.utc))
                account = refreshed
                log_source_timing(account, details, command, phase=phase, stage='ACCOUNT_RETURNED', started=started)
        orders = None
        if evidence is not None and evidence.request.replacement is not None:
            orders = await self._orders().protection_snapshot(details.replacement_receipt.request.query)
        optional_gate=getattr(self,'assessment_gate',None)
        if optional_gate is not None and await optional_gate.covers('OPTIONS',required=True):
            from .copilot_assessment import subject
            from ati_shared_sdk.common.copilot_assessments import AssessmentError
            payload=subject(evidence.request,evidence,current_account=account) if evidence is not None else {}
            subject_id=evidence.request.command_id if evidence is not None else command.order_group.command_id
            try:
                receipt=await optional_gate.retained('OPTIONS',subject_id,payload)
                await optional_gate.validate('OPTIONS',subject_id,payload,receipt)
            except AssessmentError as error:
                self.copilot_notifications.interception(details.spec.legs[0].contract.underlying, None, error.code)
                raise OptionDomainError(error.code,'The optional native entry assessment is not valid.',status=409) from None
        try:
            result = await entry_authority(self.repository, command, account, expected_version=expected_version, orders=orders)
        except OptionDomainError as exc:
            log_source_timing(account, details, command, phase=phase, stage='AUTHORITY_REFUSED', started=started, code=exc.code)
            raise
        self.require_new_entry()
        return result

    async def heartbeat(self, details):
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
        await self._orders().sync_events(state.execution_target)
        query = ProtectionOrdersQuery(context=state.execution_target, protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
        orders = await self._orders().protection_snapshot(query)
        if ALLOCATION_CHANGED in orders.ownership.quality_reasons:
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
        if confirmed_orders_round(orders):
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
        except OptionDomainError as exc:
            LOGGER.warning('Guardian underlying observation unavailable: %s', exc.code)
            return None

    async def evaluate(self, details, *, observation_only=False):
        state, spec = details.session, details.spec
        market = None
        actual={leg.leg_id:leg.signed_contracts for leg in state.actual_legs} if getattr(details,'managed_leg_exits',False) else None
        legs=[leg.model_copy(update={'ratio':1 if leg.ratio>0 else -1}) for leg in spec.legs if actual.get(leg.leg_id)] if actual is not None else spec.legs
        bindings=[b for b in spec.bindings if b.leg_id in {l.leg_id for l in legs}]
        if self.market is not None and legs:
            try:
                market = await self.market.snapshot(OptionMarketQuery(context=state.execution_target, legs=legs,
                    bindings=bindings, purpose="PROTECTION", max_age_ms=spec.entry_policy.max_quote_age_ms,
                    max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms))
            except OptionDomainError as exc:
                LOGGER.warning("Guardian market observation unavailable: %s", exc.code)
        current = await self.repository.evaluate(state.protection_session_id, state.execution_target,
            owner=self.instance_id, epoch=state.guardian_epoch, market=market, underlying=await self.underlying_input(details),
            observation_only=observation_only)
        return current

    async def exit_inputs(self, details, *, reconciled_account=None, reconciled_orders=None, persist=True):
        state = details.session
        native_quote_renewal = (getattr(state.execution_target, 'broker', None) == 'IBKR'
                                and state.execution_target.environment == 'PAPER' and not persist)
        # The Risk transaction still checks an unexpired quote at issuance.
        # This route checks the quote again at native send, after durable I/O.
        quote_headroom = 0 if native_quote_renewal else 2
        require(self.market is not None,
                'EXIT_BLOCKED_PRICE', 'Closing is pending executable native limit quotes.')
        query = ProtectionOrdersQuery(context=state.execution_target, protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
        selected_legs=close_selection(details,residual=details.residual_exit)[0] if getattr(details,'selected_leg_ids',None) or getattr(details,'managed_leg_exits',False) else details.spec.legs
        contract_ids = {leg.contract.contract_id for leg in selected_legs}
        market_query = OptionMarketQuery(context=state.execution_target, legs=selected_legs,
            bindings=[b for b in details.spec.bindings if b.leg_id in {l.leg_id for l in selected_legs}], purpose='PROTECTION',
            max_age_ms=details.spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=details.spec.entry_policy.max_leg_skew_ms)

        retained_orders = getattr(details, 'orders_evidence', None)
        if retained_orders is not None and confirmed_orders_round(retained_orders):
            await self._renew_exit_writer(state)
            orders, market = await asyncio.gather(self._orders().protection_snapshot(query),
                                                  self.market.snapshot(market_query))
            if utc_datetime(market.expires_at) <= datetime.now(timezone.utc):
                market = await self.market.snapshot(market_query)
            require(market.executable and utc_datetime(market.expires_at) > datetime.now(timezone.utc),
                    'EXIT_BLOCKED_PRICE', 'Closing needs current executable quotes for this order.')
            require_current_round_orders(orders, now=datetime.now(timezone.utc))
            if not persist:
                return (orders, None), market
            observed = await self.repository.record_inputs(orders, None, owner=self.instance_id, epoch=state.guardian_epoch)
            return observed, market

        require(self.account is not None, 'EXIT_INPUTS_UNAVAILABLE', 'Closing needs native account evidence.')

        async def account_input(reuse):
            if reuse and reconciled_account is not None:
                try:
                    reconciled_account.require_fresh(datetime.now(timezone.utc) + timedelta(seconds=quote_headroom),
                                                     contract_ids=contract_ids)
                except OptionDomainError as exc:
                    if exc.code not in EXIT_INPUT_REFRESH:
                        raise
                else:
                    return reconciled_account
            return await self.account.snapshot(state.execution_target, refresh=True)

        async def orders_input(reuse):
            if native_quote_renewal and reuse and reconciled_orders is not None:
                age = (datetime.now(timezone.utc) - utc_datetime(reconciled_orders.ownership.as_of)).total_seconds()
                if 0 <= age < 2 and reconciled_orders.query == query:
                    return reconciled_orders
            return await self._orders().protection_snapshot(query)

        # The three sources are independent. Reconciliation checks their
        # agreement after collection, with the original clocks intact.
        for retry in (True, False):
            try:
                if native_quote_renewal:
                    await self._renew_exit_writer(state)
                results = await asyncio.gather(
                    account_input(retry),
                    self.market.snapshot(market_query), orders_input(retry),
                    return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                account, market, orders = results
                # A slow/unavailable quote must remain a pricing wait, rather
                # than reporting that independently collected funds are stale.
                require(market.executable, 'EXIT_BLOCKED_PRICE',
                        'Closing needs executable native quotes: ' + ', '.join(market.quality_reasons))
                try:
                    account.require_fresh(contract_ids=contract_ids)
                except OptionDomainError as exc:
                    if not retry or exc.code not in EXIT_INPUT_REFRESH:
                        raise
                    # Do not repeat the same concurrent collection that aged
                    # funds behind slow BBO I/O. Capture actual funds after
                    # that wait, then acquire the short-lived sources last.
                    account = await account_input(False)
                    market, orders = await asyncio.gather(self.market.snapshot(market_query),
                                                         self._orders().protection_snapshot(query))
                    require(market.executable, 'EXIT_BLOCKED_PRICE',
                            'Closing needs executable native quotes: ' + ', '.join(market.quality_reasons))
                    account.require_fresh(contract_ids=contract_ids)
                now = datetime.now(timezone.utc)
                quote_short = (utc_datetime(market.expires_at)-now).total_seconds() <= quote_headroom
                orders_old = (now-utc_datetime(orders.ownership.as_of)).total_seconds() >= 2
                # Account can finish a long collection with fresh balances
                # after the faster quote or ownership read has already aged out.
                if native_quote_renewal:
                    if orders_old:
                        orders = await self._orders().protection_snapshot(query)
                    if datetime.now(timezone.utc) >= utc_datetime(market.expires_at):
                        market = await self.market.snapshot(market_query)
                elif quote_short and orders_old:
                    market, orders = await asyncio.gather(self.market.snapshot(market_query),
                                                         self._orders().protection_snapshot(query))
                elif quote_short:
                    market = await self.market.snapshot(market_query)
                elif orders_old:
                    orders = await self._orders().protection_snapshot(query)
                now = datetime.now(timezone.utc)
                account.require_fresh(now, contract_ids=contract_ids)
                require((utc_datetime(market.expires_at)-now).total_seconds() > quote_headroom,
                        'QUOTE_EXPIRED', 'Closing needs a current native quote.')
                require(0 <= (now-utc_datetime(orders.ownership.as_of)).total_seconds() < 5,
                        'OWNERSHIP_STALE', 'Closing needs a current Orders snapshot.')
                if not persist:
                    return (orders, account), market
                acquired = perf_counter()
                observed = await self.repository.record_inputs(orders, account, owner=self.instance_id, epoch=state.guardian_epoch)
                record_ms = int((perf_counter()-acquired)*1000)
                now = datetime.now(timezone.utc)
                funds_age = int((now-utc_datetime(account.observation.as_of)).total_seconds()*1000)
                quote_remaining = int((utc_datetime(market.expires_at)-now).total_seconds()*1000)
                if quote_remaining <= 2000:
                    # Durable input recording can itself consume the quote's
                    # short lifetime. Market is frozen only by authorize_close,
                    # so reacquire it now without changing a retained command.
                    market = await self.market.snapshot(market_query)
                    now = datetime.now(timezone.utc)
                    quote_remaining = int((utc_datetime(market.expires_at)-now).total_seconds()*1000)
                    funds_age = int((now-utc_datetime(account.observation.as_of)).total_seconds()*1000)
                    account.require_fresh(now, contract_ids=contract_ids)
                    require(0 <= (now-utc_datetime(orders.ownership.as_of)).total_seconds() < 5,
                            'OWNERSHIP_STALE', 'Closing needs current Orders after quote reacquisition.')
                if funds_age > 2000 or quote_remaining < 2000:
                    LOGGER.warning('Option exit input handoff short: session=%s funds_age_ms=%s quote_remaining_ms=%s record_ms=%s orders_age_ms=%s',
                        state.protection_session_id, funds_age, quote_remaining, record_ms,
                        int((now-utc_datetime(orders.ownership.as_of)).total_seconds()*1000))
                account.require_fresh(now, contract_ids=contract_ids)
                require(quote_remaining > 0, 'QUOTE_EXPIRED', 'Closing quote expired during input recording.')
            except OptionDomainError as exc:
                if retry and exc.code in EXIT_INPUT_REFRESH:
                    continue
                raise
            return observed, market

    async def _renew_exit_writer(self, state):
        require(state.guardian_owner == self.instance_id and state.lease_expires_at is not None,
                'WRITER_FENCED', 'Closing must keep the writer that verified the current round.')
        # Renew before grabbing short-lived quotes or balances. Otherwise
        # the lease may truncate the permit before Orders can receive it.
        if utc_datetime(state.lease_expires_at) - datetime.now(timezone.utc) >= timedelta(seconds=12):
            return
        lease = await self._orders().renew_writer(state.protection_session_id, WriterLeaseRenew(
            context=state.execution_target, guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch,
            command_id='close-lease-' + str(uuid4())))
        await self.repository.record_lease(lease)

    async def close(self, details):
        from ati_shared_sdk.common.options.account_evidence import account_key
        key = account_key(details.session.execution_target)
        async with self._exit_locks.setdefault(key, asyncio.Lock()):
            return await self._close_current(details)

    async def _close_current(self, details):
        details = await self.repository.get(details.session.protection_session_id,details.session.execution_target)
        market, inputs = None, None
        if details.close_authorization is None:
            inputs, market = await self.exit_inputs(details, persist=False)
        # Retry the retained command after an ambiguous intake response.
        # Orders checks an unaccepted command before dispatch and returns the
        # original receipt for an accepted one; do not create another permit.
        state = details.session
        authority = await self.repository.authorize_close(state.protection_session_id, state.execution_target,
            owner=self.instance_id, epoch=state.guardian_epoch, market=market, inputs=inputs)
        return await self._orders().submit_group(authority.command)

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

    async def _replace_close_current(self, details):
        state = details.session
        query = ProtectionOrdersQuery(context=state.execution_target, protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash)
        receipt = await self._orders().reconcile_replacement(ProtectionReplacementRequest(query=query,
            order_group_id=state.active_close_group_id, guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch))
        inputs, market = await self.exit_inputs(details, reconciled_account=receipt.account,
            reconciled_orders=receipt.orders, persist=False)
        authority = await self.repository.authorize_replacement(receipt, owner=self.instance_id,
            epoch=state.guardian_epoch, market=market, inputs=inputs)
        return await self._orders().submit_group(authority.command)

    async def complete_partial_close(self,details,group_id):
        state=details.session
        query=ProtectionOrdersQuery(context=state.execution_target,protection_session_id=state.protection_session_id,
            basket_id=details.spec.basket_id,round_id=state.round_id,plan_hash=state.plan_hash)
        receipt=await self._orders().reconcile_replacement(ProtectionReplacementRequest(query=query,
            order_group_id=group_id,purpose='PARTIAL_CLOSE',guardian_instance_id=self.instance_id,guardian_epoch=state.guardian_epoch))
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
        prior = next((item.order_group.order_group_id for item in current.orders_evidence.groups if item.active_close), None)
        if prior is None and current.recovery is not None:
            # A new recovery exit is anchored to its retained notice, not to
            # the already consumed replacement link of a historical group.
            legs, _, _ = close_selection(current, residual=True)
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

    async def advance(self, details, *, refresh_account=True, observe=True, observation_only=False, account_observed=None):
        kwargs = dict(refresh_account=refresh_account, observe=observe,
            observation_only=observation_only, account_observed=account_observed)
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

    async def _advance_current(self, details, *, refresh_account=True, observe=True, observation_only=False, account_observed=None):
        state = details.session
        if state.guardian_owner != self.instance_id or state.lease_expires_at is None or utc_datetime(state.lease_expires_at) <= datetime.now(timezone.utc):
            return
        try:
            if observe:
                kwargs = dict(refresh_account=refresh_account)
                if observation_only and not refresh_account:
                    from .options_protection import ACCOUNT_UNOBSERVED
                    kwargs['account_update'] = (ACCOUNT_READ if account_observed is True else
                        None if account_observed is False else ACCOUNT_UNOBSERVED)
                current = await self.observe(details, **kwargs)
            else:
                current = details
            if current.orders_evidence is None:
                return await self.evaluate(current, observation_only=observation_only)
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
            if (not owns_exposure and current.active_close_intent_id is None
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
            if (current.residual_exit or current.session.status == "RESIDUAL_EXPOSURE") and any(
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
            if not closing_all:
                current = await self.evaluate(current, observation_only=observation_only)
            previous_id=current.session.active_close_group_id or (current.close_authorization.command.order_group.order_group_id
                if current.close_authorization is not None else None)
            prior = next((item for item in current.orders_evidence.groups
                if item.order_group.order_group_id == previous_id), None) if current.orders_evidence else None
            if prior is not None and prior.order_group.action in {'CLOSE','REDUCE_RESIDUAL'} and prior.order_group.status=='FILLED':
                await self.complete_partial_close(current,previous_id)
                return
            if prior is not None and prior.order_group.action=='REDUCE_RESIDUAL' and getattr(current,'managed_leg_exits',False) and not getattr(current,'selected_leg_ids',None) and prior.order_group.status in {'CANCELED','REJECTED','EXPIRED'}:
                await self.reduce_residual(current)
                return
            if prior is not None and prior.order_group.action=='REDUCE_RESIDUAL' and getattr(current,'selected_leg_ids',None) and prior.order_group.status in {'CANCELED','REJECTED','EXPIRED'}:
                if current.selected_close_retry:
                    await self.replace_close(current)
                else:
                    await self.repository.input_failure(state.protection_session_id,state.execution_target,owner=self.instance_id,epoch=state.guardian_epoch,reason='SELECTED_CLOSE_REJECTED')
                return
            if prior is not None and prior.order_group.action == "CLOSE" and prior.order_group.status in {"CANCELED", "REJECTED", "EXPIRED"}:
                await self.replace_close(current)
                return
            if current.active_close_intent_id and current.session.active_close_group_id is None and any(
                    leg.signed_contracts for leg in current.session.actual_legs):
                await self.close(current)
        except OptionDomainError as exc:
            LOGGER.warning("Guardian inputs for %s unavailable: %s", state.protection_session_id, str(exc))
            try:
                await self.repository.input_failure(state.protection_session_id, state.execution_target,
                    owner=self.instance_id, epoch=state.guardian_epoch, reason=exc.code)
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

