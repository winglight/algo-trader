"""Owner-scoped, retained workspace A/B estimates; no trading writes."""
import asyncio
from pydantic import Field, field_validator
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string, decimal_value
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ContractBinding, EconomicLeg, OptionValuationScenario, ExecutionTarget
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.workspace_pricing import workspace_prices
from .repository import checked, row

class WorkspaceEstimate(EvidenceModel):
    expected_version: int = Field(ge=1)
    scenario: OptionValuationScenario
    groups: int = Field(ge=1,le=20)
    adverse_buffer: str
    total_fee_bound_cash: str
    risk_budget_cash: str
    include_model: bool = False

    @field_validator('adverse_buffer', 'total_fee_bound_cash', 'risk_budget_cash')
    @classmethod
    def valid_cash(cls, value, info):
        number = decimal_value(value)
        require(number > 0 if info.field_name == 'risk_budget_cash' else number >= 0,
            'MODEL_TOLERANCE_INVALID', 'Estimate requires a positive risk budget and nonnegative buffer/fees.')
        return value

async def estimate_workspace(service,basket_id,request,subject,command_id):
    body=request.model_dump(mode='json')
    async with service.repository.sessions() as session:
        await service.repository.basket(session,basket_id,subject)
        prior=await service.repository.previous(session,basket_id,subject,command_id,'WORKSPACE_ESTIMATE',body)
        if prior is not None:return prior
    current=await service.repository.read(basket_id,subject)
    require(current['resource_version']==request.expected_version,'VERSION_CONFLICT','Workspace changed; refresh before estimating.')
    require(service.proposals is not None,'OPTION_MARKET_UNAVAILABLE','Local Market is unavailable.')
    target=ExecutionTarget.model_validate(current['execution_target'])
    try: await service.guard.guard(target)
    except OptionDomainError as exc:
        if exc.code not in {"EXECUTION_TARGET_CHANGED", "OPTION_CONTEXT_REQUIRED"}: raise
        from .preferences import check_draft_reconnection
        target=await service.guard.current();check_draft_reconnection(current,target)
        await service.guard.guard(target)
    origin=current['origin'];market=service.proposals.market
    require(origin is not None,'PLAN_SOURCE_REQUIRED','Accepted fixed contracts are required.')
    legs=[EconomicLeg.model_validate(leg) for leg in origin['selection']['legs']]
    capabilities=await market.capabilities(target)
    from .preferences import single_contract_tick
    native={value['canonical_id']:value for value in origin['bindings']}
    bindings=[]
    for leg in legs:
        raw=native[leg.contract.contract_id]
        require(raw['adapter_id']==capabilities.adapter_id and raw['adapter_version']==capabilities.adapter_version,
            'CONTRACT_BINDING_CHANGED', 'Review source bindings after an adapter change.')
        bindings.append(ContractBinding(leg_id=leg.leg_id,contract_id=leg.contract.contract_id,broker=target.broker,
            environment=target.environment,profile_id=target.profile_id,generation=target.expected_generation,
            provider_contract_id=raw['broker_contract_id'],local_symbol=raw['local_symbol'],exchange=raw['exchange'],
            trading_class=None,min_tick=single_contract_tick(capabilities,leg.contract.model_dump(mode='json'),target),
            qualified_at=raw['qualified_at'],metadata_hash=digest(leg.contract.model_dump(mode='json'))))
    query=dict(context=target,legs=legs,bindings=bindings,purpose='ENTRY',feed=service.proposals.feed,max_age_ms=3000,max_leg_skew_ms=1000)
    model=None;source=None
    if request.include_model or request.scenario.opinion_enabled or request.scenario.algorithm!='quote':
        require(service.proposals.model_source is not None,'MODEL_SOURCE_UNCONFIGURED','Server model reference inputs are not configured.')
        evidence=await market.model_inputs(OptionModelInputQuery(**query,groups=request.groups,risk_budget_cash=request.risk_budget_cash,
            expected_reference_sha256=service.proposals.model_source.content_sha256,threshold=None,profit_cap=None))
        model,source,snapshot=evidence.model_inputs,evidence.source,evidence.market
    else: snapshot=await market.snapshot(OptionMarketQuery(**query))
    layers=await asyncio.to_thread(workspace_prices,legs,bindings,snapshot.quotes,request.scenario,groups=request.groups,
        buffer=request.adverse_buffer,fee_cash=request.total_fee_bound_cash,model_inputs=model)
    await service.guard.guard(target)
    async with service.repository.sessions() as session:
        basket=await service.repository.basket(session,basket_id,subject,lock=True)
        service.repository.version(basket,request.expected_version)
        now=await service.repository.now(session)
        require(utc_datetime(capabilities.observed_at)<=now<utc_datetime(capabilities.expires_at),'CAPABILITY_EXPIRED','Refresh broker tick metadata.')
        if request.scenario.opinion_enabled:require(now<utc_datetime(request.scenario.target_at),'TARGET_EXPIRED','Opinion target has expired.')
        result=dict(estimate_id=service.repository.operation_id(basket_id,subject,command_id),request=body,
            execution_target=target.model_dump(mode='json'),price_layers=layers,market_evidence=snapshot.model_dump(mode='json'),
            model_source=source,model_inputs=model.model_dump(mode='json') if model else None,estimated_at=utc_string(now),execution_authority=False)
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
    if spec.valuation_scenario is None: return None
    automatic=[item for item in request.price_inputs if item.selected_source!='MANUAL']
    if not automatic: return None
    saved=await row(session,"SELECT * FROM option_local_operation WHERE operation_id=:id AND basket_id=:basket AND kind='WORKSPACE_ESTIMATE'",
        dict(id=request.workspace_estimate_id,basket=basket_id))
    require(saved is not None,'PRICE_ESTIMATE_REQUIRED','Calculate A/B prices before saving their selection.')
    result=checked(saved['receipt'],saved['receipt_hash']);inputs=result['request']
    require(result['estimate_hash']==request.workspace_estimate_hash and result['execution_target']==spec.execution_target.model_dump(mode='json')
        and inputs['scenario']==spec.valuation_scenario.model_dump(mode='json') and inputs['groups']==spec.groups
        and inputs['adverse_buffer']==request.adverse_buffer and inputs['total_fee_bound_cash']==request.total_fee_bound_cash,
        'PRICE_ESTIMATE_CHANGED','Pricing inputs changed; recalculate A/B or record a manual override.')
    references={value.leg_id:value for value in spec.exit_policy.rule.leg_prices} if spec.exit_policy.rule else {}
    layers={value['leg_id']:value for value in result['price_layers']}
    selected=[]
    for source in request.price_inputs:
        layer=layers[source.leg_id]
        value=source.manual_price if source.selected_source=='MANUAL' else layer['a_price'] if source.selected_source=='A' else layer['b']['model_price']
        require(value is not None and source.leg_id in references and references[source.leg_id].entry==value,
            'PRICE_ESTIMATE_CHANGED','A/B selection must retain its calculated leg reference; edits require a manual reason.')
        selected.append({**layer,**source.model_dump(mode='json'),'effective_reference_price':value})
    return selected
