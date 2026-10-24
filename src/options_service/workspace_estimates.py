"""Owner-scoped, retained workspace A/B estimates; no trading writes."""
import asyncio
from typing import Literal
from pydantic import Field, field_validator
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string, decimal_value
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ContractBinding, EconomicLeg, OptionValuationScenario, ExecutionTarget
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.workspace_pricing import workspace_prices
from ati_shared_sdk.common.options.economics import quote_value
from .repository import checked, row

class WorkspaceEstimate(EvidenceModel):
    expected_version: int = Field(ge=1)
    scenario: OptionValuationScenario
    groups: int = Field(ge=1,le=20)
    adverse_buffer: str
    total_fee_bound_cash: str
    risk_budget_cash: str
    include_model: bool = False
    purpose: Literal['ENTRY', 'RESEARCH'] = 'ENTRY'

    @field_validator('adverse_buffer', 'total_fee_bound_cash', 'risk_budget_cash')
    @classmethod
    def valid_cash(cls, value, info):
        number = decimal_value(value)
        require(number > 0 if info.field_name == 'risk_budget_cash' else number >= 0,
            'MODEL_TOLERANCE_INVALID', 'Estimate requires a positive risk budget and nonnegative buffer/fees.')
        return value


def workspace_quote_limits(current):
    """Use the saved draft, then plan, with the initial workspace defaults."""
    spec = (current.get('draft') or current.get('plan') or {}).get('spec')
    if spec is None:
        return dict(max_age_ms=3000, max_leg_skew_ms=1000)
    policy = spec['entry_policy']
    return dict(max_age_ms=policy['max_quote_age_ms'], max_leg_skew_ms=policy['max_leg_skew_ms'])


def estimate_quote_check(snapshot, query, now):
    """Keep explicit research references; never refresh their source clock."""
    research=query.purpose=='RESEARCH'
    quoted=quote_value(query.legs,snapshot.quotes,now=now,purpose='RESEARCH' if research else 'ENTRY',
        max_age_ms=query.max_age_ms,max_leg_skew_ms=query.max_leg_skew_ms,
        allowed_sources=frozenset({(query.context.broker,snapshot.feed)}),execution_target=query.context)
    by_id={quote.contract_id:quote for quote in snapshot.quotes}
    references={leg.leg_id for leg in query.legs if leg.contract.contract_id in by_id
        and by_id[leg.contract.contract_id].quality=='RESEARCH_ONLY'
        and by_id[leg.contract.contract_id].reference_pricing_allowed is True
        and by_id[leg.contract.contract_id].provider==query.context.broker}
    all_reference=len(references)==len(query.legs)
    reasons=set(quoted.reasons)
    for reason in snapshot.quality_reasons:
        code,_,leg_id=reason.partition(':')
        if code=='QUOTE_NOT_EXECUTABLE' and (leg_id in references or not leg_id and all_reference):
            continue
        reasons.add(reason)
    if not snapshot.executable and not all_reference and not research:reasons.add('QUOTE_NOT_EXECUTABLE')
    if utc_datetime(snapshot.observed_at)>now:reasons.add('MARKET_SNAPSHOT_TIME_INVALID')
    if now>=utc_datetime(snapshot.expires_at):reasons.add('QUOTE_STALE')
    warnings=list(quoted.warnings)
    if research:
        reference_reasons={reason for reason in reasons if reason.split(':',1)[0] in
            {'QUOTE_STALE','QUOTE_LEG_SKEW','QUOTE_NOT_EXECUTABLE'}}
        warnings.extend(sorted(reference_reasons))
        reasons-=reference_reasons
    if reasons:
        codes={reason.split(':',1)[0] for reason in reasons}
        primary=next((code for code in ('QUOTE_FUTURE','QUOTE_STALE','QUOTE_LEG_SKEW') if code in codes),sorted(codes)[0])
        raise OptionDomainError(primary,'Current A/B reference unavailable: '+', '.join(sorted(reasons))+
            '; observed_at='+snapshot.observed_at+'; expires_at='+snapshot.expires_at,'market_evidence')
    return dict(quote_basis='LAST_KNOWN_RESEARCH_OBSERVATION' if research else
        'AUTHORIZED_REFERENCE' if all_reference else 'EXECUTABLE',quote_warnings=warnings)


async def estimate_workspace(service,basket_id,request,subject,command_id):
    body=request.model_dump(mode='json')
    async with service.repository.sessions() as session:
        await service.repository.basket(session,basket_id,subject)
        prior=await service.repository.previous(session,basket_id,subject,command_id,'WORKSPACE_ESTIMATE',body)
        if prior is not None:return prior
    current=await service.repository.read(basket_id,subject)
    require(current['resource_version']==request.expected_version,'VERSION_CONFLICT','Workspace changed; refresh before estimating.')
    require(service.proposals is not None,'OPTION_MARKET_UNAVAILABLE','Local Market is unavailable.')
    from .analysis_context import current_analysis_target, execution_bindings
    target=await current_analysis_target(service)
    origin=current['origin'];market=service.proposals.market
    require(origin is not None,'PLAN_SOURCE_REQUIRED','Accepted fixed contracts are required.')
    legs=[EconomicLeg.model_validate(leg) for leg in origin['selection']['legs']]
    bindings,capabilities=await execution_bindings(service,legs,target)
    query=dict(context=target,legs=legs,bindings=bindings,purpose=request.purpose,feed=service.proposals.feed,
        **workspace_quote_limits(current))
    model=None;source=None
    if request.include_model or request.scenario.opinion_enabled or request.scenario.algorithm!='quote':
        require(service.proposals.model_source is not None,'MODEL_SOURCE_UNCONFIGURED','Server model reference inputs are not configured.')
        evidence=await market.model_inputs(OptionModelInputQuery(**query,groups=request.groups,risk_budget_cash=request.risk_budget_cash,
            expected_reference_sha256=service.proposals.model_source.content_sha256,threshold=None,profit_cap=None))
        model,source,snapshot=evidence.model_inputs,evidence.source,evidence.market
    else: snapshot=await market.snapshot(OptionMarketQuery(**query))
    market_query=OptionMarketQuery(**query)
    async with service.repository.sessions() as session:
        now=await service.repository.now(session)
    estimate_quote_check(snapshot,market_query,now)
    layers=await asyncio.to_thread(workspace_prices,legs,bindings,snapshot.quotes,request.scenario,groups=request.groups,
        buffer=request.adverse_buffer,fee_cash=request.total_fee_bound_cash,model_inputs=model)
    await service.guard.guard(target)
    require(await service.guard.current()==target,'EXECUTION_TARGET_CHANGED','Current account changed during estimation.')
    async with service.repository.sessions() as session:
        basket=await service.repository.basket(session,basket_id,subject,lock=True)
        prior=await service.repository.previous(session,basket_id,subject,command_id,'WORKSPACE_ESTIMATE',body)
        if prior is not None:return prior
        service.repository.version(basket,request.expected_version)
        now=await service.repository.now(session)
        require(utc_datetime(capabilities.observed_at)<=now<utc_datetime(capabilities.expires_at),'CAPABILITY_EXPIRED','Refresh broker tick metadata.')
        quote_status=estimate_quote_check(snapshot,market_query,now)
        if request.scenario.opinion_enabled:require(now<utc_datetime(request.scenario.target_at),'TARGET_EXPIRED','Opinion target has expired.')
        result=dict(estimate_id=service.repository.operation_id(basket_id,subject,command_id),request=body,
            execution_target=target.model_dump(mode='json'),price_layers=layers,market_evidence=snapshot.model_dump(mode='json'),
            model_source=source,model_inputs=model.model_dump(mode='json') if model else None,estimated_at=utc_string(now),execution_authority=False,**quote_status)
        result['estimate_hash']=digest(result)
        await service.repository.receipt(session,basket_id,subject,command_id,'WORKSPACE_ESTIMATE',body,result)
        return result

async def retained_estimate(service,basket_id,subject,identity,expected_hash):
    async with service.repository.sessions() as session:
        await service.repository.basket(session,basket_id,subject)
        saved=await row(session,"SELECT * FROM option_local_operation WHERE operation_id=:id AND basket_id=:basket AND kind='WORKSPACE_ESTIMATE'",dict(id=identity,basket=basket_id))
        require(saved is not None,'PRICE_ESTIMATE_REQUIRED','Calculate current A/B references before adopting them.')
        result=checked(saved['receipt'],saved['receipt_hash'])
        require(result['estimate_hash']==expected_hash,'PRICE_ESTIMATE_CHANGED','Estimate contents differ.')
        return result

async def validate_draft_estimate(repository, session, basket_id, request):
    """Bind A/B labels to a retained server calculation, including all inputs."""
    spec=request.spec
    legacy_trailing=spec.plan_profile=='T07' and spec.exit_policy.trailing_enabled
    group_references=spec.exit_policy.rule is None and (spec.exit_policy.profit_gate is not None or request.model_policy is not None or legacy_trailing)
    if spec.valuation_scenario is None and not group_references: return None
    automatic=[item for item in request.price_inputs if item.selected_source!='MANUAL']
    if not automatic: return None
    saved=await row(session,"SELECT * FROM option_local_operation WHERE operation_id=:id AND basket_id=:basket AND kind='WORKSPACE_ESTIMATE'",
        dict(id=request.workspace_estimate_id,basket=basket_id))
    require(saved is not None,'PRICE_ESTIMATE_REQUIRED','Calculate A/B prices before saving their selection.')
    result=checked(saved['receipt'],saved['receipt_hash']);inputs=result['request']
    require(result['estimate_hash']==request.workspace_estimate_hash and result['execution_target']==spec.execution_target.model_dump(mode='json')
        and spec.valuation_scenario is not None
        and inputs['scenario']==spec.valuation_scenario.model_dump(mode='json') and inputs['groups']==spec.groups
        and inputs['adverse_buffer']==request.adverse_buffer and inputs['total_fee_bound_cash']==request.total_fee_bound_cash,
        'PRICE_ESTIMATE_CHANGED','Pricing inputs changed; recalculate A/B or record a manual override.')
    references={value.leg_id:value for value in spec.exit_policy.rule.leg_prices} if spec.exit_policy.rule else {}
    layers={value['leg_id']:value for value in result['price_layers']}
    selected=[]
    for source in request.price_inputs:
        layer=layers[source.leg_id]
        value=source.manual_price if source.selected_source=='MANUAL' else layer['a_price'] if source.selected_source=='A' else layer['b']['model_price']
        require(value is not None and (group_references
            or source.leg_id in references and references[source.leg_id].entry==value),
            'PRICE_ESTIMATE_CHANGED','A/B selection must retain its calculated leg reference; edits require a manual reason.')
        selected.append({**layer,**source.model_dump(mode='json'),'effective_reference_price':value})
    if group_references:
        selected_prices={value['leg_id']:decimal_value(value['effective_reference_price']) for value in selected}
        require(sum(leg.ratio*selected_prices[leg.leg_id] for leg in spec.legs)==decimal_value(spec.order_policy.entry_signed_limit),
            'LEG_PRICE_TOTAL_MISMATCH','Combination entry must equal its retained signed leg references.')
    return selected
