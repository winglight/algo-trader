"""Risk-owned PAPER funding from one exact native OPEN observation.

No executable order or reverse CLOSE what-if is sent. Fees retain the broker's
reported OPEN estimate or unknown; local fee schedules are backtest-only.
Read-only PLAN_REVIEW evidence cannot authorize ENTRY.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import localcontext

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (
    OptionContract, OptionContractKey, OptionExecutionRequest, OptionLegIntent,
    QualificationRequest,
)
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.economics import execution_legs
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.native_open_evidence import build_native_open_policy, NATIVE_OPEN_METHOD
from ati_shared_sdk.common.options.schedule import entry_day, matches_holding_window, ny_date
from ati_shared_sdk.common.options.semantics import structure_family, execution_status_available


class PaperNativeEntryPolicies:
    """Bounded immutable request cache; claim/send never reruns a what-if."""

    def __init__(self, guardian, *, clock=None, fee_sources=None):
        # Legacy constructor compatibility only; local fee schedules are backtest-only.
        self.guardian = guardian
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._cache = {}
        self._lock = asyncio.Lock()
        self._pending = {}
        self._closed = False

    async def validate_current(self, request, retained):
        checked = OptionEntryPolicyEvidence.model_validate(retained.model_dump(mode='json'))
        require(checked.method == NATIVE_OPEN_METHOD and checked.native_open_model is not None,
            'LOCAL_FEE_MODEL_BACKTEST_ONLY', 'Trading fees must come directly from the broker OPEN observation.')
        require(request.model_policy is None and checked.context == request.context
                and checked.plan_hash == content_hash('OptionExecutionSpec', request.spec.model_dump(mode='json'))
                and checked.native_open_model.purpose == request.assessment_phase,
            'EXPOSURE_POLICY_CHANGED', 'The retained broker OPEN proof differs from this exact request or purpose.')
        self._validate_native_entry_scope(request)
        self._validate_native_entry_calendar(request, checked.native_open_model.calendar,
            review=request.assessment_phase == 'PLAN_REVIEW')
        require(utc_datetime(checked.as_of) <= self.clock() < utc_datetime(checked.expires_at),
            'EXPOSURE_ESTIMATE_EXPIRED', 'The original broker OPEN observation expired; it was not renewed.')
        require(getattr(getattr(self.guardian, 'admission_activation', None), 'runner', None) is not None,
            'BROKER_PREVIEW_UNAVAILABLE', 'The native broker OPEN source is no longer configured.')

    async def policy(self, request):
        require(request.context == request.spec.execution_target, 'EXECUTION_TARGET_CHANGED',
            'Native cost observations must use the confirmed execution context.')
        self._validate_native_entry_scope(request)
        require(request.assessment_phase in {'ENTRY', 'PLAN_REVIEW'}
                and (request.assessment_phase != 'PLAN_REVIEW' or request.replacement is None),
            'PLAN_PREPARATION_SCOPE_INVALID', 'Broker OPEN preparation preserves its explicit execution phase.')
        key = digest(request.model_dump(mode='json'))
        async with self._lock:
            require(not self._closed, 'RISK_SERVICE_STOPPING', 'Native broker cost observations are shutting down.')
            now = self.clock()
            self._cache = {k: value for k, value in self._cache.items()
                if utc_datetime(value.expires_at) > now and now - utc_datetime(value.as_of) < timedelta(seconds=5)}
            cached = self._cache.get(key)
            task = self._pending.get(key)
            if cached is None and task is None:
                task = asyncio.create_task(self._produce(key, request), name='native-open-cost-' + key[:16])
                # A cancelled waiter must not leave an unobserved producer failure.
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                self._pending[key] = task
        if cached is not None:
            await self.validate_current(request, cached)
            return cached
        return await asyncio.shield(task)

    async def _produce(self, key, request):
        try:
            result = await self._collect(request, native_entry=request.assessment_phase == 'ENTRY',
                native_review=request.assessment_phase == 'PLAN_REVIEW')
            async with self._lock:
                if not self._closed:
                    if len(self._cache) >= 256:
                        self._cache.pop(next(iter(self._cache)))
                    self._cache[key] = result
            return result
        finally:
            async with self._lock:
                if self._pending.get(key) is asyncio.current_task():
                    self._pending.pop(key)

    async def aclose(self):
        async with self._lock:
            self._closed = True
            pending = list(self._pending.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        async with self._lock:
            self._pending.clear()

    def _validate_native_entry_scope(self, request):
        require(request.context.broker == 'IBKR' and request.context.environment == 'PAPER',
            'PAPER_MODEL_SCOPE_UNSUPPORTED', 'Native PAPER entry observations require IBKR PAPER.')
        require(request.model_policy is None, 'PAPER_MODEL_SCOPE_UNSUPPORTED',
            'Native what-if funding does not certify numerical model entry prices.')

    def _validate_native_entry_calendar(self, request, calendar, *, review=False):
        spec, now = request.spec, self.clock()
        require(calendar.query.context == request.context and calendar.query.legs == spec.legs
                and calendar.query.bindings == spec.bindings
                and calendar.query.trade_date == entry_day(spec, now, review=review)
                and not calendar.reason_codes and calendar.due_at and calendar.entry_deadline
                and utc_datetime(calendar.calendar['observed_at']) <= now < utc_datetime(calendar.expires_at)
                and now < utc_datetime(calendar.entry_deadline)
                and (spec.entry_policy.schedule is not None
                     or matches_holding_window(spec, calendar))
                and all((review or utc_datetime(row['session_open_at']) <= now)
                        and now < utc_datetime(row['broker_entry_cutoff_at']) for row in calendar.calendar['sessions']),
            'NATIVE_REVIEW_CALENDAR_INVALID' if review else 'NATIVE_ENTRY_CALENDAR_INVALID',
            'Native option cost observations require the exact current session; executable entries require it to be open.')

    async def _collect(self, request, *, native_entry=False, native_review=False):
        target, spec = request.context, request.spec
        market = self.guardian.market
        runner = getattr(getattr(self.guardian, 'admission_activation', None), 'runner', None)
        require(runner is not None, 'BROKER_PREVIEW_UNAVAILABLE',
            'Native PAPER cost observations require the authenticated Runner client.')
        require(market is not None, 'ENTRY_INPUTS_UNAVAILABLE', 'Native qualification and calendar are required.')
        await runner.admission_fence(target, enforce=False)
        scope = dataclass_to_payload(market_scope(target))
        schedule = spec.entry_policy.schedule
        calendar = await market.calendar(OptionMarketCalendarQuery(
            **(dict(close_buffer_seconds=schedule.close_buffer_minutes * 60,
                    broker_buffer_seconds=schedule.close_buffer_minutes * 60, entry_buffer_seconds=60) if schedule else {}),
            context=target, legs=spec.legs, bindings=spec.bindings,
            trade_date=entry_day(spec, self.clock(), review=request.assessment_phase == 'PLAN_REVIEW')))
        self._validate_native_entry_calendar(request, calendar, review=native_review)
        if spec.exit_policy.overnight == 'HOLD_TO_DEADLINE':
            due = utc_datetime(spec.exit_policy.due_at)
            due_day = ny_date(due)
            holding_calendar = await market.calendar(OptionMarketCalendarQuery(context=target, legs=spec.legs,
                bindings=spec.bindings, trade_date=due_day))
            require(holding_calendar.query.context == target and holding_calendar.query.legs == spec.legs
                and holding_calendar.query.bindings == spec.bindings and holding_calendar.query.trade_date == due_day
                and not holding_calendar.reason_codes and holding_calendar.due_at is not None
                and self.clock() < utc_datetime(holding_calendar.expires_at)
                and due <= utc_datetime(holding_calendar.due_at)
                and all(utc_datetime(session['session_open_at']) < due for session in holding_calendar.calendar['sessions']),
                'HOLDING_CALENDAR_UNAVAILABLE', 'The planned exit needs a verified native closing session.')
        contracts = tuple(OptionContract(leg.contract.contract_id,
            OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})), None, None, None, 'UNKNOWN') for leg in spec.legs)
        qualified = await market.resolve(target, QualificationRequest(**scope, contracts=contracts))
        found = {row.canonical_id: row for row in qualified.results}
        require(len(qualified.results) == len(spec.legs) and set(found) == {leg.contract.contract_id for leg in spec.legs}
                and all(row.status == 'EXACT' and row.binding and row.contract for row in found.values()),
            'CONTRACT_QUALIFICATION_REQUIRED', 'Native cost observations require exact current contracts.')
        stored = {binding.contract_id: binding for binding in spec.bindings}
        for leg in spec.legs:
            binding = found[leg.contract.contract_id].binding
            require(binding.broker_contract_id == stored[leg.contract.contract_id].provider_contract_id
                    and binding.canonical_id == leg.contract.contract_id
                    and binding.account_scope == target.account_id and binding.environment == 'paper',
                'CONTRACT_QUALIFICATION_REQUIRED', 'The current native binding differs from the confirmed contract.')
        capabilities = await market.capabilities(target)
        family = structure_family([leg.model_dump(mode='json') for leg in spec.legs])
        require(capabilities.scope == market_scope(target)
                and utc_datetime(capabilities.observed_at) <= self.clock() < utc_datetime(capabilities.expires_at)
                and any(shape.structure == family and shape.route == 'NATIVE'
                        and execution_status_available(shape.capability.status, target)
                        and shape.net_tick is not None and len(spec.legs) <= shape.max_legs
                        and all(abs(leg.ratio) <= shape.max_ratio for leg in spec.legs)
                        and (len(spec.legs) == 1 or shape.native_combo) for shape in capabilities.shapes),
            'NATIVE_OPERATION_UNAVAILABLE', 'This exact option structure needs a current native route.')
        plan_hash = content_hash('OptionExecutionSpec', spec.model_dump(mode='json'))
        identity = digest([request.command_id, plan_hash, 'OPEN'])
        with localcontext() as context:
            context.prec = 160
            price = decimal_value(spec.order_policy.entry_signed_limit) + decimal_value(spec.order_policy.max_adverse_slippage)
        native = OptionExecutionRequest(**scope, command_id='cost-' + identity,
            client_order_id='cost_' + identity[:32], plan_hash=plan_hash,
            authorization_ref='BROKER_PREVIEW_NO_EXECUTION_AUTHORITY',
            quote_snapshot_ref='NO_EXECUTABLE_QUOTE_ASSERTED',
            valid_until=utc_string(self.clock() + timedelta(seconds=30)), capability_revision=capabilities.revision,
            groups=spec.groups, order_type='LMT', signed_limit=decimal_string(price), tif='DAY', max_slippage='0',
            legs=tuple(OptionLegIntent(leg.leg_id, found[leg.contract_id].binding,
                leg.side, 'OPEN', leg.ratio_qty) for leg in execution_legs(spec.legs, 'OPEN')))
        preview = await runner.preview_option_order(native)
        await runner.admission_fence(target, enforce=False)
        return build_native_open_policy(spec, dataclass_to_payload(native), dataclass_to_payload(preview),
            calendar, now=self.clock(), purpose=request.assessment_phase)
