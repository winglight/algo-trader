"""Build editable preferences from retained sources; no client contract mapping."""
from copy import deepcopy
from pydantic import Field, ValidationError, model_serializer
from typing import Literal

from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import (
    OptionEntryPolicy, OptionExitPolicy, OptionOrderPolicy, OptionRiskPolicy, OptionExecutionSpec, OptionValuationScenario,
)
from ati_shared_sdk.common.options.semantics import execution_status_available
from .proposals import LegPriceInput, SaveDraft
from .algorithm_pricing import PriceAlgorithmAdoption

ALGORITHM_VERSIONS = dict(valuation="quote-only-1.0.0", entry="option-entry-1.0.0", risk="option-risk-1.0.0",
    exit="option-exit-1.0.0", cashflow="option-cashflow-1.0.0")


def check_draft_reconnection(current, target):
    old = current["execution_target"]
    fresh = target.model_dump(mode="json")
    require(current["status"] in {"DRAFT", "CONFIRMED", "READY", "CLOSED"},
            "PLAN_RECONNECTION_REQUIRED", "An active round must reconcile its original connection first.")
    require(old != fresh, 'EXECUTION_TARGET_CHANGED', 'Select a different current execution context before replacing it.')
    return old


class PlanPreferences(EvidenceModel):
    price_algorithm_adoption: PriceAlgorithmAdoption | None = None
    @model_serializer(mode='wrap')
    def preserve_price_wire(self,handler):
        wire=handler(self)
        if self.price_algorithm_adoption is None:wire.pop('price_algorithm_adoption',None)
        return wire
    algorithm_recommendation_id: str | None = None
    algorithm_selection_reason: str | None = Field(default=None,max_length=2000)
    exit_profile: Literal['T07','T08','T09'] | None
    apply_premium_income: bool = False
    workspace_estimate_id: str | None = None
    workspace_estimate_hash: str | None = None
    valuation_scenario: OptionValuationScenario | None = None
    expected_version: int = Field(ge=1)
    groups: int = Field(ge=1)
    entry_policy: OptionEntryPolicy
    order_policy: OptionOrderPolicy
    risk_policy: OptionRiskPolicy
    exit_policy: OptionExitPolicy
    price_inputs: list[LegPriceInput] = Field(min_length=1, max_length=4)
    adverse_buffer: str
    total_fee_bound_cash: str


def single_contract_tick(capabilities, contract, target):
    shapes=[value for value in capabilities.shapes
        if value.structure == ('LONG_CALL' if contract['right']=='C' else 'LONG_PUT')
        and value.max_legs==1 and not value.native_combo
        and execution_status_available(value.capability.status,target) and value.net_tick is not None]
    ticks={value.net_tick for value in shapes}
    require(len(ticks)==1,'PRICE_TICK_UNKNOWN',
        'The broker must supply single-contract price tick metadata; no tick is assumed.')
    return next(iter(ticks))


async def save_preferences(service, basket_id, request, subject, command_id, *, publish=False):
    body = request.model_dump(mode="json")
    async with service.repository.sessions() as session:
        await service.repository.basket(session, basket_id, subject)
        previous = await service.repository.previous(session, basket_id, subject, command_id, "SAVE_PLAN" if publish else "PREFERENCES", body)
        if previous is not None:
            return previous
    current = await service.repository.read(basket_id, subject)
    from ati_shared_sdk.common.options.plan_profiles import execution_algorithm, require_execution_algorithm
    retained=current.get('draft') or current.get('plan') or {}
    previous_spec=retained.get('spec') or {}
    retained_model=None
    if request.exit_profile is None:
        require_execution_algorithm(previous_spec)
        require(request.algorithm_recommendation_id is None,'ALGORITHM_ADVICE_CHANGED',
            'Retaining an adopted plan cannot apply advice for another exit profile.')
        retained_model=retained.get('model_policy')
        if not current.get('draft'):
            retained_model=(current.get('plan_reference_snapshot') or {}).get('model_policy')
        if retained_model is not None:
            from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy
            retained_model=OptionModelEntryPolicy.model_validate(retained_model)
            retained_model.check_spec(OptionExecutionSpec.model_validate(previous_spec))
            old_entry=previous_spec['entry_policy']
            scenario=request.valuation_scenario.model_dump(mode='json') if request.valuation_scenario else None
            old_scenario=previous_spec.get('valuation_scenario')
            # Older model drafts predate the optional workspace reference view.
            # Opening the editor may add its empty quote view, not new model terms.
            empty_quote_view=(old_scenario is None and scenario is not None
                and scenario['algorithm']=='quote' and not scenario['opinion_enabled'])
            require(decimal_value(request.adverse_buffer)==decimal_value(retained_model.adverse_buffer)
                and (scenario==old_scenario or empty_quote_view)
                and (request.entry_policy.underlying_trigger.model_dump(mode='json') if request.entry_policy.underlying_trigger else None)==old_entry.get('underlying_trigger')
                and (request.entry_policy.closed_bar_trigger.model_dump(mode='json') if request.entry_policy.closed_bar_trigger else None)==old_entry.get('closed_bar_trigger'),
                'MODEL_TERMS_RECALCULATION_REQUIRED',
                '模型估值、缓冲或触发条件已改变，请重新计算并采用模型方案；原模型条款未被替换。')
    origin = current["origin"]
    require(origin is not None, "PLAN_SOURCE_REQUIRED", "An accepted source selection is required.")
    from .analysis_context import current_analysis_target, execution_bindings
    from ati_shared_sdk.common.options.models import EconomicLeg
    target = await current_analysis_target(service)
    context = target.model_dump(mode='json')
    refresh_context = check_draft_reconnection(current,target) if context != current['execution_target'] else None
    legs = [EconomicLeg.model_validate(value) for value in origin['selection']['legs']]
    qualified, _ = await execution_bindings(service,legs,target)
    bindings = [value.model_dump(mode='json') for value in qualified]
    async with service.repository.sessions() as session:
        now = await service.repository.now(session)
    spec_payload = dict(protocol="option-execution/1.0", basket_id=basket_id,
        selection_hash=origin["selection"]["content_hash"], plan_version=(current["plan"]["version"] if current["plan"] else 0)+1,
        execution_target=context, legs=origin["selection"]["legs"], bindings=bindings, groups=request.groups,
        entry_policy=request.entry_policy, order_policy=request.order_policy, risk_policy=request.risk_policy,
        exit_policy=request.exit_policy,
        template_pins=deepcopy(previous_spec.get('template_pins',[])) if request.exit_profile is None else [],
        algorithm_versions=deepcopy(previous_spec['algorithm_versions']) if request.exit_profile is None else ALGORITHM_VERSIONS,
        confirmation=dict(review_snapshot_hash="0"*64, quote_as_of=utc_string(now), confirmed_by=subject,
            confirmed_at=utc_string(now), manual_override_reason="; ".join(value.override_reason for value in request.price_inputs if value.override_reason) or None))
    if request.valuation_scenario is not None: spec_payload["valuation_scenario"] = request.valuation_scenario
    if request.exit_profile is None and previous_spec.get('plan_profile'):
        spec_payload['plan_profile']=previous_spec['plan_profile']
    if request.apply_premium_income:
        from ati_shared_sdk.common.options.premium_income import income_exit_terms, income_leg_references
        policy = origin['selection'].get('premium_income_policy')
        require(policy is not None, 'INCOME_POLICY_UNAVAILABLE', 'This source has no frozen income policy.')
        width = abs(decimal_value(legs[0].contract.strike)-decimal_value(legs[1].contract.strike)) if len(legs)==2 else decimal_value(legs[0].contract.strike)
        terms = income_exit_terms(policy, entry_signed_price=request.order_policy.entry_signed_limit,
            expiry=legs[0].contract.expiry, now=now,
            due_at=legs[0].contract.expiry+'T00:00:00Z', max_close_debit=decimal_string(width))
        spec_payload['exit_policy'] = request.exit_policy.model_dump(mode='json')
        rule = request.exit_policy.rule
        income_rule = dict(mode='net',underlying_direction=None,underlying_stop=None,keep_take_profit=True,
            leg_prices=income_leg_references(legs,[ref.model_dump(mode='json') for ref in rule.leg_prices],terms)) if rule else None
        spec_payload['exit_policy'].update(**terms, trailing_enabled=False,
            trailing_activation_profit=None, trailing_distance=None, rule=income_rule, overnight='REVIEW_DAILY')
    try:
        def prepare_draft(candidate):
            model_policy=None
            if retained_model is not None:
                from ati_shared_sdk.common.options.contract import content_hash
                from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy
                model_policy=OptionModelEntryPolicy.model_validate({**retained_model.model_dump(mode='json'),
                    'spec_hash':content_hash('OptionExecutionSpec',candidate.model_dump(mode='json'))})
            return SaveDraft(price_algorithm_adoption=request.price_algorithm_adoption,workspace_estimate_id=request.workspace_estimate_id,workspace_estimate_hash=request.workspace_estimate_hash,
                expected_version=request.expected_version,spec=candidate,model_policy=model_policy,price_inputs=request.price_inputs,
                adverse_buffer=request.adverse_buffer,total_fee_bound_cash=request.total_fee_bound_cash)
        # Validate the declared leg/net prices before converting exit semantics;
        # clearing a net-price rule must not hide malformed submitted prices.
        prepare_draft(OptionExecutionSpec.model_validate(spec_payload))
        if request.exit_profile:
            from ati_shared_sdk.common.options.plan_profiles import configure_exit_profile,profile_pin
            raw=spec_payload['exit_policy']
            spec_payload['exit_policy']=configure_exit_profile(raw.model_dump(mode='json') if hasattr(raw,'model_dump') else raw,request.exit_profile)
            spec_payload.update(plan_profile=request.exit_profile,template_pins=[profile_pin(request.exit_profile)])
        spec = OptionExecutionSpec.model_validate(spec_payload)
        draft = prepare_draft(spec)
    except ValidationError as exc:
        # This is still read-only preparation: nothing has reached save_draft.
        # Preserve the financial refusal instead of reporting an unknown write.
        for issue in exc.errors(include_url=False):
            cause = issue.get('ctx', {}).get('error')
            if isinstance(cause, OptionDomainError):
                raise cause from exc
        raise OptionDomainError('OPTIONS_PREFERENCES_INVALID',
            'Execution preferences do not match the fixed-leg plan contract.') from exc
    require(service.proposals is not None, "PROPOSALS_UNCONFIGURED", "Local Market proposals are required.")
    from .algorithm_selection import choice_metadata
    selected=execution_algorithm(spec)
    candidate_id=request.exit_profile or (retained_model.kind if retained_model is not None else selected['profile'] or selected['label'])
    metadata=await choice_metadata(service.repository,basket_id,subject,request.expected_version,candidate_id,request.algorithm_recommendation_id,selected_spec=spec,manual_reason=request.algorithm_selection_reason)
    return await service.proposals.save_draft(draft, subject, command_id, receipt_kind="SAVE_PLAN" if publish else "PREFERENCES", receipt_request=body, refresh_context=refresh_context,selection_metadata=metadata, **({"publish":True} if publish else {}))
