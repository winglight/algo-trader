"""Save an explicitly conditional preparation review, never an entry permit."""
from datetime import timedelta
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.plan_preparation import PlanPreparationDecision
from ati_shared_sdk.common.options.schedule import entry_window


async def review_preparation(service, request, subject, key):
    repo=service.repository
    body=request.model_dump(mode='json')
    basket=request.spec.basket_id
    async with repo.sessions() as session:
        await repo.basket(session,basket,subject)
        prior=await repo.previous(session,basket,subject,key,'REVIEW',body)
        if prior:
            return prior
    from ati_shared_sdk.common.options.plan_profiles import require_execution_algorithm
    require_execution_algorithm(request.spec)
    current=await service.check_plan_source(request.spec,subject,model_policy=request.model_policy)
    require(current['draft'] is not None and current['draft']['spec']==request.spec.model_dump(mode='json')
        and current['resource_version']==request.expected_version,'PLAN_DRAFT_CHANGED','Save the exact current draft before preparation.')
    require(current.get('origin') is not None and current['origin']['selection']['snapshot_hash']==request.reference_snapshot_hash,
        'PLAN_SOURCE_CHANGED','Preparation must retain the exact accepted research snapshot.')
    async with repo.sessions() as session:
        now=await repo.now(session)
    require(utc_datetime(request.reference_quote_as_of)<=now,'QUOTE_FUTURE','A historical manual reference cannot be in the future.')
    identity=repo.operation_id(basket,subject,key)
    from .plan_binding import bind_execution_plan
    runtime_spec=await bind_execution_plan(service,request.spec)
    runtime_policy=request.model_policy
    if runtime_policy is not None:
        from ati_shared_sdk.common.options.contract import content_hash
        runtime_policy=runtime_policy.model_copy(update={'spec_hash':content_hash('OptionExecutionSpec',runtime_spec.model_dump(mode='json'))})
    entry=OptionEntryRequest(context=runtime_spec.execution_target,spec=runtime_spec,assessment_phase='PLAN_REVIEW',
        command_id='prep_'+identity,round_id='prep_round_'+identity,order_group_id='prep_group_'+identity,intent_id='prep_intent_'+identity,
        model_policy=runtime_policy)
    decision=PlanPreparationDecision.model_validate((await service.risk.review_preparation(entry)).model_dump(mode='json'))
    require(decision.request_hash==digest(entry.model_dump(mode='json')),'PLAN_PREPARATION_INVALID','Risk prepared another fixed plan.')
    await service.guard.guard(entry.context)
    async with repo.sessions() as session:
        locked=await repo.basket(session,basket,subject,lock=True)
        prior=await repo.previous(session,basket,subject,key,'REVIEW',body)
        if prior:
            return prior
        repo.version(locked,request.expected_version)
        now=await repo.now(session)
        result=dict(review_id=identity,request=body,preparation=decision.model_dump(mode='json'),
            confirm_until=utc_string(min(now+timedelta(seconds=60),entry_window(request.spec,request.spec.entry_policy.trade_date)[1])),
            execution_authority=False)
        result['review_hash']=digest(result)
        await repo.receipt(session,basket,subject,key,'REVIEW',body,result)
        return result


def conditional_confirmation(review, now):
    decision=PlanPreparationDecision.model_validate(review['preparation'])
    require(decision.prepared and decision.evidence is not None,'PLAN_REVIEW_BLOCKED','Preparation was rejected by independent Risk.')
    require(now<utc_datetime(review['confirm_until']),'PLAN_REVIEW_EXPIRED','Refresh the conditional plan review.')
    from .plan_binding import plan_hash
    require(plan_hash(decision.evidence.request.spec)==plan_hash(review['request']['spec']),
        'PLAN_REVIEW_CHANGED','Conditional review belongs to another exact plan.')
    return dict(review_snapshot_hash=decision.evidence.evidence_hash,quote_as_of=review['request']['reference_quote_as_of'])
