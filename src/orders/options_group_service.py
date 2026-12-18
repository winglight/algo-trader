"""Accept confirmed openings or Guardian-authorized owned-position closes."""

import asyncio
import logging
from time import perf_counter
from datetime import datetime, timezone

from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.intraday_paper import copilot_paper_order
from ati_shared_sdk.common.options.models import CommandAccepted, OptionOrderGroupCommand
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchNoEffect
from .options_dispatch import OptionGroupDispatchRepository
from .options_cancel import OptionCancelRepository
from .options_lease_service import current_execution_target
from .options_store import row
from ati_shared_sdk.common.change_workers import run_change_worker

LOGGER = logging.getLogger(__name__)


async def _read_close_checks(*reads):
    """Join independent read-only gates and preserve their refusal priority."""
    results = await asyncio.gather(*reads, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


class OptionGroupService:
    def __init__(self, repository, *, guard, risk, runner=None, signals=None):
        self.repository, self.guard, self.risk = repository, guard, risk
        self.runner = runner
        self.emergency = None
        self.copilot = None
        self.paper_authority = None
        self.signals = signals
        self.dispatches = OptionGroupDispatchRepository(repository.sessions)
        self.cancels = OptionCancelRepository(repository.sessions)
        self._dispatch_slots = asyncio.Semaphore(4)
        self._account_dispatch_locks = {}

    async def _expire_recovered_dispatch(self, command, error, opening_refusal=None):
        if isinstance(error, OptionDispatchNoEffect):
            group = command.order_group
            if group.action == 'OPEN' and group.reservation_id is None:
                # A canceled native gate cannot use its reserved send again.
                # Its exact durable proof permits terminal retirement now.
                from ati_shared_sdk.common.options.cancel import OptionCancelRequest
                current = await self.repository.details(group.execution_target, group.order_group_id)
                return await self.cancels.request(group.order_group_id, OptionCancelRequest(
                    context=group.execution_target, command_id='retire-'+command.payload_hash,
                    expected_version=current['resource_version'],
                    reason=getattr(opening_refusal, 'code', 'RUNNER_PROVED_NOT_SENT')),
                    issuer='options', details=None, preflight_rejected=True,
                    entry_preflight=getattr(opening_refusal, 'evidence', None),
                    no_effect_snapshot_hash=error.snapshot_hash)
            return await self.dispatches.expire_not_started(command, no_effect_snapshot_hash=error.snapshot_hash)
        return await self.dispatches.expire_not_started(command)

    async def replace(self, group_id, request, *, issuer):
        from .options_reprice import OptionRepriceRepository
        reprices = OptionRepriceRepository(self.repository.sessions)
        prior = await reprices.prior(group_id, request, issuer)
        if prior is not None:
            return prior
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "Repricing needs the current broker connection.")
        current = await self.repository.details(request.context, group_id)
        group = current["order_group"]
        if issuer == "options" and group["action"] == "OPEN" and group["reservation_id"] is None:
            from .options_ownership import payload
            from ati_shared_sdk.common.options.models import OptionExecutionSpec
            from ati_shared_sdk.common.options.account_evidence import account_key
            async with self.repository.sessions() as session:
                stored = await row(session, "SELECT frozen_spec FROM option_order_group WHERE account_key=:key AND group_id=:id",
                    {"key": account_key(request.context), "id": group_id})
            spec = OptionExecutionSpec.model_validate(payload(stored["frozen_spec"]))
            await self._confirmed_price(spec, request.new_signed_limit)
            return await reprices.request(group_id, request, issuer=issuer, details=None)
        require(issuer == "risk" and group["action"] in {"CLOSE", "REDUCE_RESIDUAL"}, "REPRICE_AUTHORITY_UNAVAILABLE",
                "This route can reprice only a confirmed opening or an existing close.")
        require(self.risk is not None, "PROTECTION_UNAVAILABLE", "Close repricing needs the current Guardian.")
        await current_execution_target(self.guard, request.context)
        details = await self.risk.get(group["protection_session_id"], request.context)
        return await reprices.request(group_id, request, issuer=issuer, details=details)

    async def cancel(self, group_id, request, *, issuer):
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "Cancellation needs current context.")
        await current_execution_target(self.guard, request.context)
        current = await self.repository.details(request.context, group_id)
        group = current["order_group"]
        details = None
        if not (issuer == "options" and group["action"] == "OPEN" and group["reservation_id"] is None):
            require(self.risk is not None, "PROTECTION_UNAVAILABLE", "This cancellation needs the current Guardian.")
            details = await self.risk.get(group["protection_session_id"], request.context)
        try:
            return await self.cancels.request(group_id, request, issuer=issuer, details=details)
        except OptionDomainError as exc:
            # A final native guard can reject after local SENDING but before
            # Runner records any native attempt. Such an expired PAPER opening
            # has no broker parent to cancel. Resolve that exact attempt once;
            # never send again and never infer absence from a transport error.
            original = details.entry_authorization.command if details is not None and details.entry_authorization is not None else None
            if (exc.code != 'CANCEL_NATIVE_ORDER_UNRESOLVED' or self.runner is None or original is None
                    or original.order_group.order_group_id != group_id or original.order_group.action != 'OPEN'
                    or original.order_group.execution_target.environment != 'PAPER'
                    or datetime.now(timezone.utc) < utc_datetime(original.expires_at)):
                raise
            try:
                receipt = await self.runner.submit_option_group(original, recover=True)
            except OptionDomainError as recovery_error:
                if recovery_error.code not in {'OPTION_DISPATCH_NOT_FOUND', 'OPTION_DISPATCH_NOT_STARTED'}:
                    raise
                changed = await self._expire_recovered_dispatch(original, recovery_error)
                if not changed:
                    raise exc
            else:
                # A retained receipt is evidence of a possible native order,
                # never permission to use the local unsent-cancel path.
                await self.dispatches.finish(original, receipt)
            raise OptionDomainError('VERSION_CONFLICT',
                'The original native attempt was reconciled; refresh the group before cancellation.') from None

    async def authorize_cancel(self, command):
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "A current Runner guard is required.")
        await current_execution_target(self.guard, command.request.context)
        approval = await self.cancels.authorize(command)
        await current_execution_target(self.guard, command.request.context)
        return approval

    async def dispatch_cancel(self, command, *, recover=False):
        require(self.runner is not None, "OPTION_DISPATCH_UNAVAILABLE", "Cancellation needs the authenticated Runner.")
        try:
            receipt = await self.runner.cancel_option_group(command, recover=recover)
            await self.cancels.finish(command, receipt)
            return receipt
        except BaseException:
            await self.cancels.finish(command)
            raise

    async def _authority(self, command):
        group = command.order_group
        if self.emergency is not None:
            authority = await self.emergency.authority(command)
            if authority is not None:
                return *authority, "EMERGENCY"
        require(self.risk is not None, "PROTECTION_UNAVAILABLE", "Orders must independently query Risk authority.")
        started = perf_counter()
        read = getattr(self.risk, 'close_authority', self.risk.get)
        details = await read(group.protection_session_id, group.execution_target)
        if perf_counter()-started > .3:
            LOGGER.warning('Option close Risk read timing group=%s elapsed_ms=%s',
                group.order_group_id, int((perf_counter()-started)*1000))
        require(details.close_authorization is not None and details.close_authorization.command == command,
                "CLOSE_PERMIT_MISMATCH", "Risk has not authorized this exact closing command.")
        # The authenticated current ProtectionDetails already contains the
        # exact bound permit. Re-reading it by intent spends the same short
        # quote window on another network/database round trip. Apply the same
        # current-session checks to this single coherent source response;
        # Orders still fences the writer and reserved lots atomically during
        # acceptance/begin/final dispatch, with unchanged expiry checks.
        authority, state = details.close_authorization, details.session
        permit = authority.permit
        now = datetime.now(timezone.utc)
        require(details.active_close_intent_id == group.intent_id and permit.permit_id == group.close_permit_id,
                'CLOSE_PERMIT_NOT_FOUND', 'The current intent does not have this close permit.')
        require(state.guardian_owner == authority.guardian_instance_id
                and state.guardian_epoch == permit.guardian_epoch and state.lease_expires_at is not None
                and utc_datetime(state.lease_expires_at) > now,
                'WRITER_FENCED', 'Only the current Guardian may authorize a close.')
        require(state.status != 'CLOSED', 'PROTECTION_CLOSED', 'A closed session cannot authorize another close.')
        require(now < utc_datetime(permit.expires_at), 'CLOSE_PERMIT_EXPIRED', 'The close permit expired.')
        require(state.active_close_group_id in {None, group.order_group_id, authority.replaces_group_id},
                'ACTIVE_CLOSE_EXISTS', 'Another closing group holds this session.')
        return details, permit, "risk"

    async def authorize_dispatch(self, command):
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "A current Runner guard is required.")
        group = command.order_group
        target = group.execution_target
        if group.action == "OPEN":
            # Only the authenticated Runner calls this route. Its adapter gate
            # verifies the same account before and after this DB authorization.
            approval = await self.dispatches.authorize_confirmed_open(command)
            automatic = approval.spec.confirmation.manual_override_reason == 'LOCAL_PAPER_AUTOMATION_GRANT'
            scheduled = copilot_paper_order(group.round_id)
            require(not scheduled or automatic, 'PAPER_GRANT_REVOKED', 'Missing scheduled entry authority.')
            if automatic:
                require(group.round_id.startswith('auto_') and self.paper_authority is not None,
                        'PAPER_GRANT_REVOKED', 'Native paper dispatch needs the current local approval.')
                from ati_shared_sdk.common.options.canonical import utc_string
                if scheduled:
                    # authorize_confirmed_open validated this hash against the
                    # immutable execution spec. Do not allow another limit or
                    # a replacement to borrow the same grant and reservation.
                    require(group.groups == approval.spec.groups
                            and group.signed_limit == approval.spec.order_policy.entry_signed_limit
                            and group.order_group_id == group.round_id + '_open',
                            'PAPER_GRANT_REVOKED', 'The opening differs from the scheduled limit.')
                    permitted_until = await self.paper_authority.verify(group.round_id, target, plan_hash=group.plan_hash)
                else:
                    permitted_until = await self.paper_authority.verify(group.round_id, target)
                return approval.model_copy(update={'valid_until': utc_string(min(permitted_until, utc_datetime(approval.valid_until)))})
            return approval
        # This callback is only callable by the authenticated Runner, whose
        # submission gate verifies the same native account before and after
        # authorization and fences it again at send. Keep Risk's current permit
        # and the Orders transaction independent of that Runner round trip.
        details, permit, _ = await self._authority(command)
        return await self.dispatches.authorize(command, details, permit)

    async def dispatch(self, command):
        from ati_shared_sdk.common.options.account_evidence import account_key
        key = account_key(command.order_group.execution_target)
        # Preparation and protection remain concurrent. Within one financial
        # account, complete the native acknowledgement before marking another
        # group SENDING; otherwise each final guard can see the other's
        # unresolved send and both commands expire without reaching the broker.
        queued = perf_counter()
        async with self._account_dispatch_locks.setdefault(key, asyncio.Lock()):
            entered = perf_counter()
            result = 'RETURNED'
            try:
                return await self._dispatch_current(command)
            except BaseException as exc:
                result = getattr(exc, 'code', type(exc).__name__)
                raise
            finally:
                if perf_counter()-queued > 1 or result != 'RETURNED':
                    LOGGER.warning('Option dispatch timing group=%s lock_ms=%s active_ms=%s result=%s',
                        command.order_group.order_group_id,int((entered-queued)*1000),
                        int((perf_counter()-entered)*1000),result)

    async def _dispatch_current(self, command):
        started = perf_counter()
        require(self.runner is not None and self.guard is not None, "OPTION_DISPATCH_UNAVAILABLE", "An authenticated Runner transport is required.")
        group = command.order_group
        # This observation only routes work. begin() repeats all authoritative
        # command, writer, lot and expiry checks under the account lock.
        state = await self.repository.dispatch_state(command)
        status = state["status"]
        filled_paper = status in {'PARTIALLY_FILLED', 'FILLED'} and state["receipt_missing"] and (
            group.execution_target.broker, group.execution_target.environment) == ('IBKR', 'PAPER')
        recover = filled_paper or status in {"SENDING", "SUBMISSION_UNKNOWN", "CANCEL_PENDING", "CANCELED"}
        require(recover or (status == "PENDING" and state["admission_phase"] == "PENDING"),
                "DISPATCH_NOT_PENDING", "A canceled or terminal group cannot claim funds or start sending.")
        # Retained-receipt recovery cannot send. It must remain available when
        # the original connection generation has retired. A NOT_FOUND result
        # can expire an attempt only through the existing atomic no-send proof.
        if not recover:
            require(group.action != 'OPEN' or group.reservation_id is None,
                'RESERVED_ENTRY_RETIRED', 'Reserved option openings have been retired.')
            # A queued, expired command cannot start a send. Reject before
            # current broker/funding reads or a full financial projection;
            # SENDING/UNKNOWN attempts still take their read-only recovery.
            require(datetime.now(timezone.utc) < utc_datetime(command.expires_at),
                    'QUOTE_EXPIRED' if group.action == 'OPEN' else 'CLOSE_PERMIT_EXPIRED',
                    'The queued order command expired before dispatch.')
            await current_execution_target(self.guard, group.execution_target)
        if not recover:
            owner = None
            if group.action != "OPEN":
                owner = state["writer_owner"]
                require(owner is not None, "WRITER_LEASE_NOT_FOUND", "Closing dispatch requires its retained writer.")
            try:
                recover = not await self.dispatches.begin(command, owner)
            except OptionDomainError as exc:
                if (group.action != "OPEN" or group.reservation_id is not None
                        or exc.code not in {"QUOTE_EXPIRED", "REPLACEMENT_EVIDENCE_CHANGED", "ENTRY_REPLACEMENT_BLOCKED"}):
                    raise
                # This attempt did not enter SENDING. Retain a real no-send
                # proof instead of leaving an invalid opening in the queue.
                from ati_shared_sdk.common.options.cancel import OptionCancelRequest
                await self.cancels.request(group.order_group_id, OptionCancelRequest(
                    context=group.execution_target, command_id="retire-"+command.payload_hash,
                    expected_version=state["resource_version"], reason=exc.code), issuer="options", details=None)
                return None
        try:
            handoff_log = LOGGER.warning if perf_counter()-started > 1 else LOGGER.info
            handoff_log('Option dispatch native handoff group=%s pre_native_ms=%s remaining_ms=%s recover=%s',
                group.order_group_id,int((perf_counter()-started)*1000),
                int((utc_datetime(command.expires_at)-datetime.now(timezone.utc)).total_seconds()*1000),recover)
            receipt = await self.runner.submit_option_group(command, recover=recover)
            await self.dispatches.finish(command, receipt)
            if self.copilot is not None and not filled_paper:
                try:await self.copilot.changed(group.execution_target,group_id=group.order_group_id,event='SUBMITTED')
                except Exception:LOGGER.exception('copilot.options.post_assessment.unavailable')
            return receipt
        except BaseException as exc:
            if (recover and status in {'SENDING', 'SUBMISSION_UNKNOWN'}
                    and getattr(exc, 'code', None) in {'OPTION_DISPATCH_NOT_FOUND', 'OPTION_DISPATCH_NOT_STARTED'}):
                retired = await self._expire_recovered_dispatch(command, exc)
                if isinstance(retired, CommandAccepted):
                    return None
            if not recover:
                if (group.action == 'OPEN' and group.reservation_id is None
                        and getattr(exc, 'code', None) in {'BROKER_OPTIONS_CONTRACT_INVALID', 'ACCOUNT_HALTED',
                            'ACCOUNT_RISK_EXCEEDED', 'ACCOUNT_RISK_USAGE_UNAVAILABLE',
                            'ACCOUNT_RISK_NOT_CONFIGURED', 'ACCOUNT_RECOVERY_REQUIRED',
                            'ENTRY_QUOTE_UNAVAILABLE', 'ENTRY_PROTECTION_ALREADY_TRIGGERED', 'ENTRY_LIMIT_AWAY_FROM_BOOK',
                            'ENTRY_SESSION_CLOSED', 'ENTRY_SESSION_UNAVAILABLE', 'PAPER_GRANT_REVOKED'}):
                    from ati_shared_sdk.common.options.cancel import OptionCancelRequest
                    current = await self.repository.details(group.execution_target, group.order_group_id)
                    try:
                        await self.cancels.request(group.order_group_id, OptionCancelRequest(
                            context=group.execution_target, command_id='retire-'+command.payload_hash,
                            expected_version=current['resource_version'], reason=exc.code),
                            issuer='options', details=None, preflight_rejected=True,
                            entry_preflight=getattr(exc, 'evidence', None))
                    except OptionDomainError as retirement_error:
                        LOGGER.warning('Could not retain pre-send option refusal %s: %s',
                            group.order_group_id, retirement_error.code)
                    else:
                        return None
                await self.dispatches.finish(command)
                if not isinstance(exc, asyncio.CancelledError):
                    # A local send-start can outlive its quote before Runner
                    # ever records a native attempt. Our own state output is
                    # deliberately not a worker trigger, so resolve that exact
                    # attempt once now through Runner's read-only recovery.
                    # This never resubmits; expiry still needs durable proof.
                    try:
                        receipt = await self.runner.submit_option_group(command, recover=True)
                    except Exception as recovery_error:
                        if getattr(recovery_error, 'code', None) in {'OPTION_DISPATCH_NOT_FOUND', 'OPTION_DISPATCH_NOT_STARTED'}:
                            retired = await self._expire_recovered_dispatch(command, recovery_error, opening_refusal=exc)
                            if isinstance(retired, CommandAccepted):
                                return None
                    else:
                        await self.dispatches.finish(command, receipt)
                        return receipt
            raise

    async def _pending_batches(self, repository, *, drain, as_of, account_keys):
        if not drain:
            yield await repository.pending()
            return
        after = None
        while True:
            batch, after = await repository.pending_page(after=after, as_of=as_of, account_keys=account_keys)
            yield batch
            if after is None:
                return

    async def run_once(self, *, account_keys=None, drain=False):
        as_of = None
        if drain:
            async with self.repository.sessions() as session:
                as_of = (await row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now']
        async def cancel_one(command, recover):
            async with self._dispatch_slots:
                try:
                    await self.dispatch_cancel(command, recover=recover)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.warning("Option cancellation %s awaits reconciliation: %s", command.request.command_id,
                                   getattr(exc, 'code', type(exc).__name__))
        async def dispatch_one(command):
            async with self._dispatch_slots:
                try:
                    await self.dispatch(command)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.warning("Option group %s awaits dispatch/reconciliation: %s", command.order_group.order_group_id,
                                   getattr(exc, 'code', type(exc).__name__))
        # Retain cancellation-before-dispatch ordering, while an unrelated
        # slow broker response cannot consume every group's quote lifetime.
        # Per-account transactions and native attempt CAS remain authoritative.
        async for batch in self._pending_batches(self.cancels, drain=drain, as_of=as_of, account_keys=account_keys):
            await asyncio.gather(*(cancel_one(command, recover) for command, recover in batch))
        async for batch in self._pending_batches(self.dispatches, drain=drain, as_of=as_of, account_keys=account_keys):
            await asyncio.gather(*(dispatch_one(command) for command in batch))

    async def run(self):
        async def process(keys):
            await self.run_once(account_keys=keys, drain=True)
        await run_change_worker(self.signals, process, logger=LOGGER,
            topics={'orders.options.dispatch', 'orders.options.facts', 'orders.options.context',
                    'options.account', 'risk.options.authority', 'runner.options.context'},
            registry_services={'broker-runner', 'risk', 'account'})

    async def _capabilities(self, target):
        from ati_shared_sdk.common.options.market_reads import market_scope
        from ati_shared_sdk.common.options.canonical import utc_datetime
        from datetime import datetime, timezone
        runner = self.runner or getattr(self.guard, "client", None)
        require(runner is not None, "ORDERS_CONTEXT_UNAVAILABLE", "Current adapter identity requires authenticated Runner capabilities.")
        current = await current_execution_target(self.guard, target)
        capabilities = await runner.option_capabilities(market_scope(current))
        require(utc_datetime(capabilities.observed_at) <= datetime.now(timezone.utc) < utc_datetime(capabilities.expires_at),
                "CAPABILITY_EXPIRED", "Current adapter capabilities expired.")
        await current_execution_target(self.guard, target)
        return capabilities

    async def _adapter_identity(self, target):
        return (await self._capabilities(target)).adapter_id

    async def _confirmed_price(self, spec, signed_limit):
        from ati_shared_sdk.common.options.canonical import decimal_value
        from ati_shared_sdk.common.options.residual import execution_structure
        from ati_shared_sdk.common.options.semantics import execution_status_available
        target = spec.execution_target
        caps = await self._capabilities(target)
        family = execution_structure(spec.legs)
        shape = next((item for item in caps.shapes if item.route == "NATIVE" and item.structure == family), None)
        require(shape is not None and shape.net_tick is not None
            and execution_status_available(shape.capability.status, target)
            and len(spec.legs) <= shape.max_legs and max(abs(leg.ratio) for leg in spec.legs) <= shape.max_ratio
            and (len(spec.legs) == 1 or shape.native_combo),
            "NATIVE_OPERATION_UNAVAILABLE", "The broker does not support this option structure.")
        price = decimal_value(signed_limit)
        require(price % decimal_value(shape.net_tick) == 0, "PRICE_OFF_TICK", "The net limit is off the broker's tick.")
        require((price != 0 or shape.zero_net_price)
            and (len(spec.legs) != 1 or price * spec.legs[0].ratio >= 0),
            "PRICE_DIRECTION_INVALID", "The limit does not match the broker's supported debit or credit.")
        return caps.adapter_id

    async def accept_close(self, command):
        command = OptionOrderGroupCommand.model_validate(command.model_dump(mode="json"))
        group = command.order_group
        require(group.action != "OPEN", "SERVICE_SCOPE_DENIED", "Guardian may submit only closing commands.")
        receipt = await self.repository.accepted(command)
        if receipt is not None:
            return receipt
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "A current Runner guard is required.")
        target = group.execution_target
        _, (details, permit, issuer), adapter_id = await _read_close_checks(
            current_execution_target(self.guard, target), self._authority(command), self._adapter_identity(target))
        replacement = await self._closing_replacement(group, details)
        receipt = await self.repository.accept(command, details.spec, issuer=issuer,
            guardian_instance_id=details.close_authorization.guardian_instance_id, adapter_id=adapter_id,
            close_permit=permit, replacement_receipt=replacement)
        if self.runner is not None:
            try:
                # Intake is already durable. Use the same serialized dispatch
                # path now instead of spending BBO lifetime on event delivery.
                # Its native gates, unknown recovery and no-send proof remain
                # identical; the committed receipt survives any send failure.
                await self.dispatch(command)
            except Exception as exc:
                LOGGER.warning('Admitted option close awaits native recovery group=%s reason=%s',
                    group.order_group_id, getattr(exc, 'code', type(exc).__name__))
        # Every new send checks the current scope inside dispatch's account
        # lock. Check the binding again when returning the admission receipt.
        await current_execution_target(self.guard, target)
        return receipt

    async def _closing_replacement(self, group, details):
        authority = details.close_authorization
        if authority.replaces_group_id is None:
            return None
        replacement = details.replacement_receipt
        if replacement is None:
            # Risk's current permit binds this exact immutable receipt hash.
            # Orders already owns its full original reconciliation; loading
            # it locally avoids transmitting nested Account/history records
            # back from Risk during the three-second quote handoff.
            from ati_shared_sdk.common.options.account_evidence import account_key
            from .options_retained_reconciliation import retained_reconciliation
            async with self.repository.sessions() as session:
                stored = await row(session, '''SELECT payload FROM option_close_reconciliation
                    WHERE account_key=:key AND group_id=:id AND receipt_hash=:hash''',
                    dict(key=account_key(group.execution_target), id=authority.replaces_group_id,
                         hash=authority.reconciliation_hash))
            require(stored is not None, 'REPLACEMENT_EVIDENCE_INVALID', 'Orders has no exact retained reconciliation.')
            replacement = retained_reconciliation(stored['payload'])
        require(replacement.request.order_group_id == authority.replaces_group_id
                and replacement.receipt_hash == authority.reconciliation_hash
                and replacement.request.query.context == group.execution_target,
                'REPLACEMENT_EVIDENCE_INVALID', 'The current permit and retained reconciliation differ.')
        return replacement

    async def dispatch_admitted_open(self, command):
        if self.runner is None or self._dispatch_slots.locked():
            return
        async with self._dispatch_slots:
            try:
                await self.dispatch(command)
            except OptionDomainError as error:
                if error.code != 'DISPATCH_NOT_PENDING':
                    LOGGER.warning('Admitted option open awaits native recovery group=%s reason=%s',
                        command.order_group.order_group_id,error.code)
            except Exception:
                LOGGER.exception('Admitted option open awaits native recovery group=%s',command.order_group.order_group_id)

    async def accept_confirmed_open(self, request, *, background=None):
        from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim
        target = request.spec.execution_target
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "A current Runner guard is required.")
        scope = request.scope()
        # The claim id is stable through transport retries. It cannot produce
        # a second opening for the same durable Options order.
        lease = await self.repository.leases.claim(scope.protection_session_id,
            WriterLeaseClaim(context=target, guardian_instance_id="orders-confirmed-open",
                command_id="intake-"+request.order_id))
        command = request.command(lease.guardian_epoch)
        receipt = await self.repository.accepted(command)
        if receipt is not None:
            return receipt
        receipt = await self.repository.accept(command, request.spec, issuer="options",
            guardian_instance_id=lease.guardian_instance_id, adapter_id=await self._confirmed_price(request.spec, command.order_group.signed_limit),
            confirmed_open=True)
        if background is not None:
            background.add_task(self.dispatch_admitted_open,command)
        return receipt
