"""Native what-if diagnostics without entry activation, reservation or send."""
from datetime import datetime,timedelta,timezone
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContract,OptionContractKey,QualificationRequest,OptionExecutionRequest,OptionLegIntent
from ati_shared_sdk.common.options.canonical import digest,utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market_reads import market_scope


async def preview_plan(service,request):
    runner=getattr(getattr(service.guardian,'admission_activation',None),'runner',None)
    require(runner is not None,'BROKER_PREVIEW_UNAVAILABLE','Native broker preview is not configured.')
    target,spec=request.context,request.spec
    require(target.environment=='PAPER','BROKER_PREVIEW_SCOPE_DENIED','This diagnostic is scoped to PAPER.')
    scope=dataclass_to_payload(market_scope(target))
    await runner.admission_fence(target,enforce=False)
    contracts=tuple(OptionContract(leg.contract.contract_id,OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})),None,None,None,'UNKNOWN') for leg in spec.legs)
    qualified=await service.guardian.market.resolve(target,QualificationRequest(**scope,contracts=contracts))
    found={r.canonical_id:r for r in qualified.results}
    require(set(found)=={l.contract.contract_id for l in spec.legs} and all(r.status=='EXACT' and r.binding and r.contract for r in found.values()),
        'CONTRACT_QUALIFICATION_REQUIRED','What-if requires exact contracts on the current account.')
    caps=await service.guardian.market.capabilities(target)
    now=datetime.now(timezone.utc);plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json'))
    native=OptionExecutionRequest(**scope,command_id=request.command_id,client_order_id='preview_'+digest([request.command_id,plan_hash])[:32],
        plan_hash=plan_hash,authorization_ref='BROKER_PREVIEW_NO_EXECUTION_AUTHORITY',quote_snapshot_ref='NO_EXECUTABLE_QUOTE_ASSERTED',
        valid_until=utc_string(now+timedelta(seconds=30)),capability_revision=caps.revision,groups=spec.groups,order_type='LMT',
        signed_limit=spec.order_policy.entry_signed_limit,tif='DAY',max_slippage='0',
        legs=tuple(OptionLegIntent(l.leg_id,found[l.contract.contract_id].binding,'BUY' if l.ratio>0 else 'SELL','OPEN',abs(l.ratio)) for l in spec.legs))
    result=await runner.preview_option_order(native)
    await runner.admission_fence(target,enforce=False)
    payload=dict(context=target.model_dump(mode='json'),plan_hash=plan_hash,preview=dataclass_to_payload(result),execution_authority=False,
        limitations=['WHAT_IF_IS_NOT_AN_ORDER','INTERIM_ASSIGNMENT_FUNDING_NOT_CERTIFIED','LIVE_QUOTES_AND_GREEKS_STILL_REQUIRED'])
    return dict(**payload,content_hash=digest(payload))
