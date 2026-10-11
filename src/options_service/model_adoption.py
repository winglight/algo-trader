"""Adopt fixed model terms only after independent, read-only Risk review."""
from copy import deepcopy
from datetime import datetime, timezone

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy, MODEL_ENTRY_VERSION
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from .template_installation import installed_definition


async def candidate(service,basket_id,proposal_id,request,subject,command_id):
    proposal=await service.proposals.get(proposal_id,subject)
    current=await service.repository.read(basket_id,subject)
    require(proposal['basket_id']==basket_id and proposal['proposal_hash']==request.proposal_hash and
        proposal['resource_version']==request.expected_version==current['resource_version'] and current['draft'] is not None and
        proposal['basket_hash']==digest(current['draft']),
        'PROPOSAL_CHANGED','Model adoption needs the exact original proposal and current draft.')
    pin=request.model_template_pin
    require(pin is not None,'MODEL_TEMPLATE_REQUIRED','Select an installed model pricing template for adoption.')
    package=await installed_definition(service.repository,subject,pin.model_dump(mode='json'))
    require(pin.kind=='PRICING' and package.definition.algorithm_version=='model-pricing/1' and
        package.definition.defaults.proposal_kind==request.variant_id,
        'MODEL_POLICY_CHANGED','Selected template does not describe this model variant.')
    target=proposal.get('target_at')
    require(target is not None and datetime.now(timezone.utc)<utc_datetime(target),
        'TARGET_EXPIRED','Model adoption must retain a future fixed proposal target.')
    inputs=proposal.get('model_inputs') or {}
    kind=request.variant_id
    terms=inputs.get('threshold' if kind=='T03' else 'profit_cap')
    require(terms is not None,'MODEL_INPUT_MISSING','Proposal has no explicit fixed model terms.')
    spec=deepcopy(current['draft']['spec'])
    spec['template_pins']=[p for p in spec['template_pins'] if p['kind']!='PRICING']+[pin.model_dump(mode='json')]
    spec['algorithm_versions']['entry']=MODEL_ENTRY_VERSION
    spec['order_policy']['max_adverse_slippage']='0'
    spec['groups']=proposal['groups']
    spec=OptionExecutionSpec.model_validate(spec)
    policy=OptionModelEntryPolicy(spec_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),
        template_pin=pin,kind=kind,target_at=target,adverse_buffer=current['draft']['adverse_buffer'],
        **({'threshold':terms} if kind=='T03' else {'profit_cap':terms}))
    await service.check_plan_source(spec,subject,model_policy=policy)
    await service.guard.guard(spec.execution_target)
    identity=service.repository.operation_id(basket_id,subject,command_id)
    entry=OptionEntryRequest(context=spec.execution_target,spec=spec,model_policy=policy,assessment_phase='PLAN_REVIEW',
        command_id='adopt_'+identity,round_id='adopt_round_'+identity,order_group_id='adopt_group_'+identity,intent_id='adopt_intent_'+identity)
    decision=await service.risk.evaluate(entry)
    require(decision.request_hash==digest(entry.model_dump(mode='json')),'ENTRY_RESPONSE_INVALID','Risk reviewed another model plan.')
    require(decision.allowed and decision.evidence is not None,decision.reasons[0] if decision.reasons else 'MODEL_ADOPTION_BLOCKED',
        'Independent Risk review does not approve these fixed model terms.')
    await service.guard.guard(spec.execution_target)
    return dict(spec=spec.model_dump(mode='json'),model_policy=policy.model_dump(mode='json'),
        model_adoption_review=decision.model_dump(mode='json'))
