"""Risk-owned PAPER funding from exact native what-if observations.

This provider sends no executable orders and installs no account authority.
RTH entries retain current native margin and fee estimates. Read-only plans
outside the restricted paid-long model may collect the same exact what-if
costs before open, without executable quotes, entry authority or certification.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import localcontext

from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import (
    OptionContract, OptionContractKey, OptionExecutionRequest, OptionLegIntent,
    QualificationRequest,
)
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.economics import execution_legs, expiry_risk
from ati_shared_sdk.common.options.premium_income import cash_secured_put_collateral
from ati_shared_sdk.common.broker.options_validation import validate_read_response
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.paper_entry_model import (
    build_paper_entry_policy, validate_paper_model_scope, validate_paper_model_calendar,
)
from ati_shared_sdk.common.options.schedule import entry_day
from ati_shared_sdk.common.options.semantics import structure_family, execution_status_available


class PaperNativeEntryPolicies:
    """Bounded immutable request cache; claim/send never reruns a what-if."""

    def __init__(self, guardian, *, clock=None, fee_sources=None):
        self.fee_sources = fee_sources
        self.guardian = guardian
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._cache = {}
        self._lock = asyncio.Lock()

    async def validate_current(self, request, retained):
        # Retained Risk records survive restart. Their original source identity
        # and validity are checked without collecting or relabelling new costs.
        checked = OptionEntryPolicyEvidence.model_validate(retained.model_dump(mode='json'))
        if checked.method == 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE':
            from .profile_option_fees import validate_profile_fees
            runner = getattr(getattr(self.guardian, 'admission_activation', None), 'runner', None)
            require(runner is not None, 'BROKER_PREVIEW_UNAVAILABLE', 'Native OPEN source is no longer configured.')
            await validate_profile_fees(runner, request, checked, now=self.clock())
            return
        if checked.method == 'NATIVE_OPEN_REGISTERED_FEES':
            require(self.fee_sources is not None and checked.registered_fee_model is not None,
                'FEE_POLICY_UNAVAILABLE', 'The original independent fee source is unavailable.')
            self.fee_sources.validate_current(request.spec, checked.registered_fee_model.fee_policy, now=self.clock())
            require(request.model_policy is None and checked.context == request.context
                    and checked.plan_hash == content_hash('OptionExecutionSpec', request.spec.model_dump(mode='json'))
                    and utc_datetime(checked.as_of) <= self.clock() < utc_datetime(checked.expires_at),
                    'EXPOSURE_POLICY_CHANGED', 'The retained mixed-source proof differs or expired.')
            require(getattr(getattr(self.guardian, 'admission_activation', None), 'runner', None) is not None,
                'BROKER_PREVIEW_UNAVAILABLE', 'Native OPEN source is no longer configured.')
            return
        native_review = checked.method == 'BROKER_WHAT_IF' and checked.source_ref.startswith('native-review-')
        native_entry = checked.method == 'BROKER_WHAT_IF' and checked.source_ref.startswith('native-entry-')
        require(request.model_policy is None and (checked.method == 'PAPER_MODEL_ESTIMATE' or native_entry or native_review)
                and checked.context == request.context
                and checked.plan_hash == content_hash('OptionExecutionSpec', request.spec.model_dump(mode='json')),
            'EXPOSURE_POLICY_CHANGED', 'The retained PAPER funding evidence differs from this exact execution.')
        if native_review:
            require(request.assessment_phase == 'PLAN_REVIEW' and request.replacement is None,
                'PLAN_PREPARATION_SCOPE_INVALID', 'Native preparation cost evidence is read-only.')
        if native_entry or native_review:
            self._validate_native_entry_scope(request)
        else:
            validate_paper_model_scope(request.spec, now=self.clock())
        require(utc_datetime(checked.as_of) <= self.clock() < utc_datetime(checked.expires_at),
            'EXPOSURE_ESTIMATE_EXPIRED', 'The original native PAPER cost observations expired; they were not renewed.')
        require(getattr(getattr(self.guardian, 'admission_activation', None), 'runner', None) is not None,
            'BROKER_PREVIEW_UNAVAILABLE', 'The native PAPER cost source is no longer configured.')

    async def policy(self, request):
        require(request.context == request.spec.execution_target, 'EXECUTION_TARGET_CHANGED',
            'Native cost observations must use the confirmed execution context.')
        native_entry = request.assessment_phase == 'ENTRY'
        native_review = False
        if native_entry:
            self._validate_native_entry_scope(request)
        else:
            try:
                validate_paper_model_scope(request.spec, now=self.clock())
            except OptionDomainError as exc:
                if exc.code not in {'PAPER_MODEL_STRUCTURE_UNSUPPORTED', 'PAPER_MODEL_WINDOW_UNSUPPORTED',
                                    'PAPER_MODEL_PRICING_UNSUPPORTED'}:
                    raise
                require(request.assessment_phase == 'PLAN_REVIEW' and request.replacement is None,
                    'PLAN_PREPARATION_SCOPE_INVALID', 'Native preparation cost evidence is read-only.')
                self._validate_native_entry_scope(request)
                native_review = True
        require(request.model_policy is None, 'PAPER_MODEL_SCOPE_UNSUPPORTED',
            'Native paid-long funding does not supply numerical model-price certification.')
        key = digest(request.model_dump(mode='json'))
        async with self._lock:
            now = self.clock()
            self._cache = {key: value for key, value in self._cache.items()
                           if utc_datetime(value.expires_at) > now
                           and (value.method not in {'BROKER_WHAT_IF', 'NATIVE_OPEN_REGISTERED_FEES', 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE'}
                                or now - utc_datetime(value.as_of) < timedelta(seconds=5))}
            if key in self._cache:
                result = self._cache[key]
                await self.validate_current(request, result)
                return result
            result = await self._collect(request, native_entry=native_entry, native_review=native_review)
            if len(self._cache) >= 256:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = result
            return result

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
                     or utc_datetime(spec.exit_policy.due_at) <= utc_datetime(calendar.due_at))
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
        if native_entry or native_review:
            self._validate_native_entry_calendar(request, calendar, review=native_review)
        else:
            validate_paper_model_calendar(spec, calendar, now=self.clock())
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
        from .profile_option_fees import current_profile_source, collect_profile_fees
        profile_source = await current_profile_source(runner, target)
        profile_fees, profile_problem = None, None
        if profile_source is not None:
            try:
                if profile_source.config.routing == 'SMART':
                    # Unknown future venue is not an entry prohibition. Keep
                    # using genuine native fee observations where available,
                    # without adding a redundant slow quote collection.
                    raise OptionDomainError('PROFILE_FEE_ESTIMATE_INCOMPLETE',
                        'SMART execution venue and exchange charges remain unknown in the profile model.')
                profile_fees = await collect_profile_fees(runner, market, request, profile_source, now=self.clock())
            except OptionDomainError as exc:
                if exc.code not in {'PROFILE_FEE_ESTIMATE_INCOMPLETE', 'PROFILE_FEE_PREMIUM_UNAVAILABLE',
                                    'FEE_SOURCE_VERSION_UNSUPPORTED', 'IBKR_FEE_CONTRACT_SCOPE_UNSUPPORTED'}:
                    raise
                profile_problem, profile_source = exc, None
        fee_source = (self.fee_sources.resolve(spec, now=self.clock())
            if profile_source is None and self.fee_sources is not None else None)
        if fee_source is not None:
            # This first version is intentionally paid-long/intraday only.
            # Unsupported shapes cannot gain funding from an unrelated fee policy.
            validate_paper_model_scope(spec, now=self.clock())
            validate_paper_model_calendar(spec, calendar, now=self.clock())
        observed_requests, previews = {}, {}
        # Each observation has its own native request identity. CLOSE reverses
        # the actual leg vector, not merely the sign of a BAG parent summary.
        for action in (('OPEN',) if fee_source is not None or profile_source is not None else ('OPEN', 'CLOSE')):
            identity = digest([request.command_id, plan_hash, action])
            # Decimal strings support more precision than the process default.
            # Reserve the exact ceiling; unary minus would also round here.
            with localcontext() as ctx:
                ctx.prec = 160
                price = (decimal_value(spec.order_policy.entry_signed_limit)
                         + decimal_value(spec.order_policy.max_adverse_slippage) if action == 'OPEN'
                         else decimal_value(spec.exit_policy.initial_stop_value).copy_negate())
            native = OptionExecutionRequest(**scope, command_id='cost-' + identity,
                client_order_id='cost_' + identity[:32], plan_hash=plan_hash,
                authorization_ref='BROKER_PREVIEW_NO_EXECUTION_AUTHORITY',
                quote_snapshot_ref='NO_EXECUTABLE_QUOTE_ASSERTED',
                valid_until=utc_string(self.clock() + timedelta(seconds=30)), capability_revision=capabilities.revision,
                groups=spec.groups, order_type='LMT', signed_limit=decimal_string(price), tif='DAY', max_slippage='0',
                legs=tuple(OptionLegIntent(leg.leg_id, found[leg.contract_id].binding,
                    leg.side, action, leg.ratio_qty) for leg in execution_legs(spec.legs, action)))
            observed_requests[action] = native
            try:
                previews[action] = await runner.preview_option_order(native)
            except OptionDomainError as exc:
                if profile_problem is not None and action == 'CLOSE':
                    exc.next_action += ' Independent IB profile estimate: ' + profile_problem.message
                raise
        await runner.admission_fence(target, enforce=False)
        if profile_source is not None:
            from ati_shared_sdk.common.options.profile_fee_evidence import NativeOpenProfileFeeEvidence
            require(await current_profile_source(runner, target) == profile_source,
                'FEE_PROFILE_SOURCE_CHANGED', 'Profile fee assumptions changed during the native OPEN observation.')
            snapshot, opening_fee, closing_fee = profile_fees
            proof = NativeOpenProfileFeeEvidence(spec=spec, calendar=calendar, market=snapshot,
                purpose=request.assessment_phase,
                opening_request=dataclass_to_payload(observed_requests['OPEN']),
                opening_preview=dataclass_to_payload(previews['OPEN']), profile_source=profile_source,
                opening_fee_estimate=opening_fee, closing_fee_estimate=closing_fee,
                closing_price_basis='CURRENT_NATIVE_BBO')
            values = proof.replay()
            require(utc_datetime(values['as_of']) <= self.clock() < utc_datetime(values['expires_at']),
                'EXPOSURE_ESTIMATE_EXPIRED', 'Native OPEN and profile fee scenarios expired during acquisition.')
            if native_entry or native_review:
                self._validate_native_entry_calendar(request, calendar, review=native_review)
            return OptionEntryPolicyEvidence(**values, profile_fee_model=proof)
        if fee_source is not None:
            from ati_shared_sdk.common.options.registered_fee_policy import NativeOpenRegisteredFeeEvidence
            self.fee_sources.validate_current(spec, fee_source, now=self.clock())
            proof = NativeOpenRegisteredFeeEvidence(spec=spec, calendar=calendar,
                opening_request=dataclass_to_payload(observed_requests['OPEN']),
                opening_preview=dataclass_to_payload(previews['OPEN']), fee_policy=fee_source)
            values = proof.replay()
            require(utc_datetime(values['as_of']) <= self.clock() < utc_datetime(values['expires_at']),
                'EXPOSURE_ESTIMATE_EXPIRED', 'Mixed source evidence expired during acquisition.')
            if native_entry or native_review:
                self._validate_native_entry_calendar(request, calendar, review=native_review)
            return OptionEntryPolicyEvidence(**values, registered_fee_model=proof)
        if native_entry or native_review:
            self._validate_native_entry_calendar(request, calendar, review=native_review)
            return self._native_entry_policy(request, observed_requests, previews, calendar, review=native_review)
        return build_paper_entry_policy(spec, opening_request=observed_requests['OPEN'],
            opening_preview=previews['OPEN'], closing_request=observed_requests['CLOSE'],
            closing_preview=previews['CLOSE'], calendar=calendar, now=self.clock())

    def _native_entry_policy(self, request, observed_requests, previews, calendar, *, review=False):
        """Exact native estimates; never reinterpret a point fee as a maximum.

        Risk still independently checks the current executable quote/Greeks,
        funds, exact payoff, collateral, ownership and native order protection.
        This funding source does not use the premarket paid-long model.
        """
        spec, now = request.spec, self.clock()
        observations, fees = [], []
        for action in ('OPEN', 'CLOSE'):
            native, preview = observed_requests[action], previews[action]
            validate_read_response(native, preview, adapter_id='ibkr_paper')
            costs = preview.native_costs
            require(preview.source == 'BROKER_WHAT_IF' and costs is not None
                    and preview.currency == 'USD' and costs.currency in {'', 'USD'},
                'NATIVE_ENTRY_COST_INVALID', 'Both exact native USD what-if cost observations are required.')
            try:
                costs.require_request(native)
            except BrokerContractError as exc:
                raise OptionDomainError('NATIVE_ENTRY_COST_INVALID',
                    'Native fee evidence belongs to another exact order or expired request.') from exc
            # A native range may be returned without a point estimate (notably
            # for SMART BAGs). Reserve its verified USD upper observation,
            # retaining the point estimate as unknown in the original preview.
            # This remains an exact-order what-if observation, not a guarantee
            # of future fees or a replacement for actual fee reconciliation.
            fee_cash = costs.max_cash if costs.max_cash is not None else preview.estimated_fee_cash
            if fee_cash is None:
                # Fee-only native projection: no credentials, account values or
                # order payload. Preserve renamed TWS fields for diagnosis.
                logging.getLogger(__name__).warning(
                    'Native option fee unavailable phase=%s action=%s api=%s basis=%s fields=%s',
                    request.assessment_phase, action, costs.api_version, costs.field_basis,
                    json.loads(costs.raw_evidence_json)['native_fields'])
            require(fee_cash is not None,
                'FEE_ESTIMATE_UNAVAILABLE', 'Native opening and closing fee observations are unavailable.')
            require(utc_datetime(native.valid_until) > utc_datetime(preview.observed_at)
                    and all(utc_datetime(leg.binding.qualified_at) <= utc_datetime(preview.observed_at)
                            for leg in native.legs),
                'NATIVE_ENTRY_COST_INVALID', 'Native cost timestamps must match current exact requests and qualifications.')
            observations.append(utc_datetime(preview.observed_at))
            fees.append(decimal_value(fee_cash))
        oldest, newest = min(observations), max(observations)
        # Initial assessment still requires an observation acquired within 5s.
        # A fixed confirmed LMT then has a distinct bounded handoff lifetime:
        # its exact what-if request is valid for at most 30s, and Orders' writer
        # lease/entry window and fresh claim/send funds narrow it further.
        # This does not renew the original cost or market observation clocks.
        from .options_entry_service import fixed_quote_entry
        handoff_seconds = 30 if request.assessment_phase == 'ENTRY' and fixed_quote_entry(request) else 5
        expires = min(oldest + timedelta(seconds=handoff_seconds), utc_datetime(calendar.expires_at),
                      utc_datetime(calendar.entry_deadline),
                      *(utc_datetime(native.valid_until) for native in observed_requests.values()))
        require(newest <= now < min(expires, oldest + timedelta(seconds=5)), 'EXPOSURE_ESTIMATE_EXPIRED',
            'Native opening and closing estimates must share their original current five-second window.')
        margin = previews['OPEN'].required_buying_power_cash
        require(margin is not None or all(leg.ratio > 0 for leg in spec.legs),
            'NATIVE_MARGIN_UNAVAILABLE', 'A spread or short entry requires its native margin observation.')
        with localcontext() as context:
            context.prec = 160
            ceiling = decimal_value(observed_requests['OPEN'].signed_limit)
            total_fees = sum(fees)
            payoff = expiry_risk(spec.legs, entry_signed_price=decimal_string(ceiling), groups=spec.groups,
                                 total_fee_bound_cash=decimal_string(total_fees))
            require(not payoff.unbounded and payoff.max_loss_cash is not None,
                'UNBOUNDED_RISK', 'Native route funding does not permit unbounded economic exposure.')
            collateral = cash_secured_put_collateral(spec.legs, spec.groups)
            cash = max(0, ceiling * spec.groups * spec.legs[0].contract.multiplier) + collateral + total_fees
            bp = max(decimal_value(margin) if margin is not None else 0, payoff.max_loss_cash, collateral)
        sources = {action: dict(request=dataclass_to_payload(observed_requests[action]),
                    preview=dataclass_to_payload(previews[action])) for action in ('OPEN', 'CLOSE')}
        return OptionEntryPolicyEvidence(context=request.context,
            plan_hash=content_hash('OptionExecutionSpec', spec.model_dump(mode='json')),
            policy_id='ibkr-paper-native-review' if review else 'ibkr-paper-native-entry', revision=1,
            source_ref=('native-review-' if review else 'native-entry-') + digest(sources),
            method='BROKER_WHAT_IF', certification=None,
            required_cash_bound=decimal_string(cash), required_buying_power_bound=decimal_string(bp),
            incremental_risk_cash_bound=decimal_string(payoff.max_loss_cash),
            assignment_cash_requirement=decimal_string(collateral),
            opening_fee_cash=decimal_string(fees[0]), closing_fee_cash=decimal_string(fees[1]),
            as_of=utc_string(oldest), expires_at=utc_string(expires))
