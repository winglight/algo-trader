"""Risk-owned PAPER funding from exact native what-if observations.

This provider sends no executable orders and installs no account authority.
The shared model explicitly distinguishes modeled reserves from certification.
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
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.paper_entry_model import (
    build_paper_entry_policy, validate_paper_model_scope, validate_paper_model_calendar,
)
from ati_shared_sdk.common.options.schedule import entry_day
from ati_shared_sdk.common.options.semantics import structure_family, execution_status_available


class PaperNativeEntryPolicies:
    """Bounded immutable request cache; claim/send never reruns a what-if."""

    def __init__(self, guardian, *, clock=None):
        self.guardian = guardian
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._cache = {}
        self._lock = asyncio.Lock()

    async def validate_current(self, request, retained):
        # Retained Risk records survive restart; their strict shared proof is
        # sufficient to revalidate inside its original, never-extended TTL.
        checked = OptionEntryPolicyEvidence.model_validate(retained.model_dump(mode='json'))
        require(request.model_policy is None and checked.method == 'PAPER_MODEL_ESTIMATE'
                and checked.context == request.context
                and checked.plan_hash == content_hash('OptionExecutionSpec', request.spec.model_dump(mode='json')),
            'EXPOSURE_POLICY_CHANGED', 'The retained PAPER model differs from this exact confirmed plan.')
        validate_paper_model_scope(request.spec, now=self.clock())
        require(utc_datetime(checked.as_of) <= self.clock() < utc_datetime(checked.expires_at),
            'EXPOSURE_ESTIMATE_EXPIRED', 'The original native PAPER cost observations expired; they were not renewed.')
        require(getattr(getattr(self.guardian, 'admission_activation', None), 'runner', None) is not None,
            'BROKER_PREVIEW_UNAVAILABLE', 'The native PAPER cost source is no longer configured.')

    async def policy(self, request):
        require(request.context == request.spec.execution_target, 'EXECUTION_TARGET_CHANGED',
            'Native cost observations must use the confirmed execution context.')
        validate_paper_model_scope(request.spec, now=self.clock())
        require(request.model_policy is None, 'PAPER_MODEL_SCOPE_UNSUPPORTED',
            'Native paid-long funding does not supply numerical model-price certification.')
        key = digest(request.model_dump(mode='json'))
        async with self._lock:
            now = self.clock()
            self._cache = {key: value for key, value in self._cache.items()
                           if utc_datetime(value.expires_at) > now}
            if key in self._cache:
                result = self._cache[key]
                await self.validate_current(request, result)
                return result
            result = await self._collect(request)
            if len(self._cache) >= 256:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = result
            return result

    async def _collect(self, request):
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
                        and (len(spec.legs) == 1 or shape.native_combo) for shape in capabilities.shapes),
            'NATIVE_OPERATION_UNAVAILABLE', 'This exact paid-long structure needs a current native route.')
        plan_hash = content_hash('OptionExecutionSpec', spec.model_dump(mode='json'))
        observed_requests, previews = {}, {}
        # Each observation has its own native request identity. CLOSE reverses
        # the actual leg vector, not merely the sign of a BAG parent summary.
        for action in ('OPEN', 'CLOSE'):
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
                legs=tuple(OptionLegIntent(leg.leg_id, found[leg.contract.contract_id].binding,
                    'BUY' if action == 'OPEN' else 'SELL', action, leg.ratio) for leg in spec.legs))
            observed_requests[action] = native
            previews[action] = await runner.preview_option_order(native)
        await runner.admission_fence(target, enforce=False)
        return build_paper_entry_policy(spec, opening_request=observed_requests['OPEN'],
            opening_preview=previews['OPEN'], closing_request=observed_requests['CLOSE'],
            closing_preview=previews['CLOSE'], calendar=calendar, now=self.clock())
