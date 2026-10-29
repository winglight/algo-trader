"""Adopt fixed model terms only after independent, read-only Risk review."""
from datetime import datetime, timezone

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy, MODEL_ENTRY_VERSION
from ati_shared_sdk.common.options.models import OptionPlanSpec
from .template_installation import installed_definition


async def candidate(service,basket_id,proposal_id,request,subject,command_id):
    proposal=await service.proposals.get(proposal_id,subject)
    current=await service.repository.read(basket_id,subject)
    require(proposal['basket_id']==basket_id and proposal['proposal_hash']==request.proposal_hash and
        proposal['resource_version']==request.expected_version==current['resource_version'] and current['draft'] is not None and
        proposal['basket_hash']==digest(current['draft']),
        'PROPOSAL_CHANGED','Model adoption needs the exact original proposal and current draft.')
    pin=request.model_template_pin
    kind='T03' if request.variant_id=='T04' else request.variant_id
    require(pin is not None,'MODEL_TEMPLATE_REQUIRED','Select an installed model pricing template for adoption.')
    if kind=='T06':
        from ati_shared_sdk.common.options.plan_profiles import profile_pin
        require(pin.model_dump(mode='json')==profile_pin('T06'),'MODEL_POLICY_CHANGED','T06 must retain the exact release stress policy.')
    else:
        package=await installed_definition(service.repository,subject,pin.model_dump(mode='json'))
        require(pin.kind=='PRICING' and package.definition.algorithm_version=='model-pricing/1' and
            package.definition.defaults.proposal_kind==kind,
            'MODEL_POLICY_CHANGED','Selected template does not describe this model variant.')
    target=proposal.get('target_at')
    require(target is not None and datetime.now(timezone.utc)<utc_datetime(target),
        'TARGET_EXPIRED','Model adoption must retain a future fixed proposal target.')
    inputs=proposal.get('model_inputs') or {}
    term_key={'T03':'threshold','T05':'profit_cap','T06':'stress_cap'}[kind]
    terms=inputs.get(term_key)
    require(terms is not None,'MODEL_INPUT_MISSING','Proposal has no explicit fixed model terms.')
    from .plan_binding import plan_spec, plan_hash, bind_execution_plan
    spec=plan_spec(current['draft']['spec']).model_dump(mode='json')
    if kind=='T06':
        spec['plan_profile']='T06'
        require(spec['exit_policy'].get('rule') is None or spec['exit_policy']['rule']['mode']=='net',
            'STRESS_FIXED_GROUP_REQUIRED','T06 retains a fixed combination protection policy.')
        spec['exit_policy'].update(rule=None,trailing_enabled=False,trailing_distance=None,trailing_activation_profit=None)
    if request.variant_id=='T04':
        from ati_shared_sdk.common.options.plan_profiles import profile_pin
        from ati_shared_sdk.common.options.canonical import decimal_value as D
        trigger=spec['entry_policy'].get('closed_bar_trigger')
        require(trigger is not None and D(trigger['level'])==D(terms['level']) and trigger['direction']==terms['direction'],
            'BREAKOUT_MODEL_INPUT_CHANGED','Model threshold must exactly match the frozen closed-bar breakout.')
        quote=next(v for v in proposal['variants'] if v['variant_id']=='T01')
        require(quote['available'],'QUOTE_NOT_EXECUTABLE','T04 needs a complete executable quote cap.')
        spec['order_policy']['entry_signed_limit']=str(min(D(spec['order_policy']['entry_signed_limit']),D(quote['entry_signed_limit'])))
        spec['plan_profile']='T04'
        timing=profile_pin('T04')
        spec['template_pins']=[p for p in spec['template_pins'] if p['kind']!='TIMING']+[timing]
    spec['template_pins']=[p for p in spec['template_pins'] if p['kind']!='PRICING']+[pin.model_dump(mode='json')]
    spec['algorithm_versions']['entry']=MODEL_ENTRY_VERSION
    spec['order_policy']['max_adverse_slippage']='0'
    spec['groups']=proposal['groups']
    spec=OptionPlanSpec.model_validate(spec)
    policy=OptionModelEntryPolicy(spec_hash=plan_hash(spec),
        template_pin=pin,kind=kind,target_at=target,adverse_buffer=current['draft']['adverse_buffer'],
        **{term_key:terms})
    policy.check_spec(spec)
    runtime=await bind_execution_plan(service,spec)
    runtime_policy=OptionModelEntryPolicy.model_validate({**policy.model_dump(mode='json'),
        'spec_hash':content_hash('OptionExecutionSpec',runtime.model_dump(mode='json'))})
    await service.check_plan_source(runtime,subject,model_policy=runtime_policy)
    await service.guard.guard(runtime.execution_target)
    identity=service.repository.operation_id(basket_id,subject,command_id)
    entry=OptionEntryRequest(context=runtime.execution_target,spec=runtime,model_policy=runtime_policy,assessment_phase='PLAN_REVIEW',
        command_id='adopt_'+identity,round_id='adopt_round_'+identity,order_group_id='adopt_group_'+identity,intent_id='adopt_intent_'+identity)
    decision=await service.risk.evaluate(entry)
    require(decision.request_hash==digest(entry.model_dump(mode='json')),'ENTRY_RESPONSE_INVALID','Risk reviewed another model plan.')
    require(decision.allowed and decision.evidence is not None,decision.reasons[0] if decision.reasons else 'MODEL_ADOPTION_BLOCKED',
        'Independent Risk review does not approve these fixed model terms.')
    await service.guard.guard(runtime.execution_target)
    return dict(spec=spec.model_dump(mode='json'),model_policy=policy.model_dump(mode='json'),
        model_adoption_review=decision.model_dump(mode='json'))
