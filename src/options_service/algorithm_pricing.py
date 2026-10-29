"""Native, retained GEX price advice. Calculation never writes a plan/order."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import Literal

from pydantic import Field, model_validator
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContractQuery, QualificationRequest, SnapshotRequest
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash
from ati_shared_sdk.common.options.algorithm_providers import analyze_chain, price_provider_content_hash
from ati_shared_sdk.common.options.gex_pricing import price_groups, PRICING_HASH, PRICING_RULES
from ati_shared_sdk.common.options.canonical import digest, decimal_value as D, decimal_string as S, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market_reads import market_scope, select_option_feed
from ati_shared_sdk.common.options.models import EconomicLeg
from ati_shared_sdk.common.options.underlying_market import UnderlyingScope
from .repository import checked, row
from .workspace_estimates import WorkspaceEstimate, estimate_workspace

PRICE_PROVIDER_HASH=price_provider_content_hash()
CHAIN_PAGE_SIZE=10
CHAIN_MAX_PAGES=10


class GexPriceAdvice(WorkspaceEstimate):
    mode: Literal['PLAN','RUNTIME']='PLAN'
    provider_id: Literal['gex_rules']='gex_rules'
    quote_source: Literal['A','B','MANUAL']='B'
    horizon_minutes: int = Field(default=60,ge=1,le=1440)
    strike_radius_usd: str = Field(default='10',pattern=r'^(?:[1-9][0-9]*)(?:\.[0-9]+)?$')
    manual_entries: dict[str,str] = Field(default_factory=dict,max_length=4)

    @model_validator(mode='after')
    def conditions(self):
        require(D(self.strike_radius_usd)<=100,'CHAIN_SCOPE_TOO_WIDE','Narrow the bounded chain query to at most 100 USD around spot.')
        require(self.scenario.algorithm=='quote' and not self.scenario.opinion_enabled,
            'ALGORITHM_INPUT_CONFLICT','GEX uses its chain scenarios; select the ordinary quote method without a user opinion for this advice.')
        require(self.purpose=='RESEARCH','ALGORITHM_INPUT_CONFLICT','Price advice is research preparation, not an entry action.')
        require(self.quote_source=='MANUAL' or not self.manual_entries,'ALGORITHM_INPUT_CONFLICT','Manual values belong only to the explicit manual source.')
        for value in self.manual_entries.values(): require(D(value)>0,'PRICE_INPUT_INVALID','Manual premiums must be positive.')
        return self


class PriceAlgorithmAdoption(EvidenceModel):
    result_id: str = Field(min_length=1,max_length=128)
    snapshot_hash: Hash
    selected_group_ids: list[Literal['entry_prices','sl_prices','tp_prices']] = Field(min_length=1,max_length=3)
    manual_conflicts_confirmed: bool

    @model_validator(mode='after')
    def distinct(self):
        require(len(set(self.selected_group_ids))==len(self.selected_group_ids),'ALGORITHM_GROUP_INVALID','Choose distinct complete field groups.')
        return self


async def native_contracts(market,target,query):
    """Bound each native catalog read, retaining the complete 100-slot scope.

    IB qualifies catalog candidates sequentially. A single 100-slot page can
    exhaust the Runner transport budget before returning its opaque cursor.
    Empty intermediate pages are valid: the native cross-product can include
    nonexistent contracts. Only the final native completeness flag is authority.
    """
    contracts=[];identities=set();cursors=set();cursor=None
    for _ in range(CHAIN_MAX_PAGES):
        page=await market.contracts(target,replace(query,cursor=cursor))
        require(len(page.contracts)<=CHAIN_PAGE_SIZE,'CHAIN_SNAPSHOT_INCOMPLETE','The native catalog exceeded its requested page size.')
        for contract in page.contracts:
            require(contract.canonical_id not in identities,'CHAIN_SNAPSHOT_INCOMPLETE','The native catalog repeated a contract across pages.')
            identities.add(contract.canonical_id);contracts.append(contract)
        if page.next_cursor is None:
            require(page.complete,'CHAIN_SNAPSHOT_INCOMPLETE','The native catalog could not resolve the full chain. Partial chains are not scored.')
            return tuple(contracts)
        require(page.next_cursor not in cursors,'CHAIN_SNAPSHOT_INCOMPLETE','The native catalog repeated a pagination cursor.')
        cursors.add(page.next_cursor);cursor=page.next_cursor
    require(False,'CHAIN_SCOPE_TOO_WIDE','The query exceeds 100 candidate contracts; narrow the strike radius. Partial chains are not scored.')


async def native_chain(service,target,legs,radius):
    market=service.proposals.market
    quote=await market.underlying_snapshot(UnderlyingScope(context=target,underlying=legs[0].contract.underlying))
    require(quote.bid is not None and quote.ask is not None and 0<=D(quote.bid)<=D(quote.ask) and D(quote.ask)>0,
        'UNDERLYING_REFERENCE_UNAVAILABLE','A native underlying bid/ask snapshot is required.')
    spot=(D(quote.bid)+D(quote.ask))/2
    scope=dataclass_to_payload(market_scope(target))
    contracts=await native_contracts(market,target,OptionContractQuery(**scope,underlying=quote.underlying,
        expiry_from=min(leg.contract.expiry for leg in legs),expiry_to=max(leg.contract.expiry for leg in legs),
        right=None,strike_min=S(max(D('0.01'),spot-D(radius))),strike_max=S(spot+D(radius)),cursor=None,limit=CHAIN_PAGE_SIZE))
    require(bool(contracts),'CHAIN_SNAPSHOT_MISSING','No native contracts cover the requested chain.')
    batch=await market.resolve(target,QualificationRequest(**scope,contracts=contracts))
    found={entry.canonical_id:entry for entry in batch.results}
    require(set(found)=={contract.canonical_id for contract in contracts} and all(found[c.canonical_id].status=='EXACT'
        and found[c.canonical_id].contract.key==c.key and found[c.canonical_id].binding is not None for c in contracts),
        'CONTRACT_QUALIFICATION_REQUIRED','Every chain contract must be qualified in the current account.')
    capabilities=await market.capabilities(target)
    feed=select_option_feed(capabilities,service.proposals.feed)
    native=await market.raw_snapshot(target,SnapshotRequest(**scope,bindings=tuple(found[c.canonical_id].binding for c in contracts),
        feed=feed,purpose='RESEARCH',max_age_ms=900000,max_leg_skew_ms=900000))
    by_id={q.canonical_id:q for q in native.quotes}
    context=dict(snapshot_id=native.snapshot_id,source_hash=digest(dataclass_to_payload(native)),underlying=quote.underlying,
        as_of=max((native.observed_at,quote.observed_at),key=utc_datetime),spot=S(spot),spot_at=quote.as_of,source=feed,
        complete=native.complete and set(by_id)==set(found),reference_only=True,legs=[])
    for contract in contracts:
        q=by_id.get(contract.canonical_id);k=contract.key
        context['legs'].append(dict(contract_id=contract.canonical_id,expiry=k.expiry,right=k.right,strike=k.strike,multiplier=k.multiplier,
            bid=q.bid if q else None,ask=q.ask if q else None,quote_at=q.quote_at if q else None,
            gamma=q.gamma if q else None,iv_decimal=q.iv_decimal if q else None,greeks_at=q.greeks_as_of if q else None,
            open_interest=q.oi if q else None,oi_date=q.oi_date if q else None))
    return analyze_chain(context,[])


async def create(service,basket_id,request,subject,key):
    body=request.model_dump(mode='json');repo=service.repository
    async with repo.sessions() as session:
        await repo.basket(session,basket_id,subject)
        prior=await repo.previous(session,basket_id,subject,key,'ALGORITHM_PRICE_ADVICE',body)
        if prior is not None:return prior
    current=await repo.read(basket_id,subject)
    require(current['resource_version']==request.expected_version,'VERSION_CONFLICT','Refresh the changed combination before requesting advice.')
    require(service.proposals is not None,'OPTION_MARKET_UNAVAILABLE','Native option data is unavailable.')
    from .analysis_context import current_analysis_target, execution_bindings
    target=await current_analysis_target(service)
    origin=current.get('origin') or {};selection=origin.get('selection') or {}
    require(bool(selection.get('legs')),'PLAN_SOURCE_REQUIRED','Accepted fixed contracts are required.')
    legs=[EconomicLeg.model_validate(leg) for leg in selection['legs']]
    require(len({leg.contract.underlying for leg in legs})==1,'CONTRACT_SCOPE_MISMATCH','GEX requires one fixed underlying.')
    runtime=None
    if request.mode=='RUNTIME':
        async with repo.sessions() as session:
            active=await row(session,'SELECT round_id FROM option_local_round WHERE active_basket_id=:id',dict(id=basket_id))
        require(active is not None,'ROUND_CONTROL_UNAVAILABLE','A current active round is required for a runtime preview.')
        from .round_views import read_round
        runtime=await read_round(service,active['round_id'],subject,fresh=True)
        require(runtime['control_context']['requests'].get('revise-prices') and
            runtime['control_context']['exit_policy'].get('rule') and runtime['control_context']['exit_policy']['rule']['mode'] in {'net','any'},
            'PLAN_CONSTRAINT_CONFLICT','The active exit rule does not support fixed GEX price groups.')
    chain=await native_chain(service,target,legs,request.strike_radius_usd)
    # Retain data gaps as a real result. Manual pricing remains independent.
    advice=None;estimate=None
    if chain['availability']=='AVAILABLE':
        ordinary=WorkspaceEstimate.model_validate({name:getattr(request,name) for name in WorkspaceEstimate.model_fields}|{'include_model':True})
        estimate=await estimate_workspace(service,basket_id,ordinary,subject,key+':native-estimate')
        from ati_shared_sdk.common.options.model_pricing import ModelResearchInputs
        require(estimate.get('model_inputs') is not None,'MODEL_INPUT_MISSING','Native American-model inputs are required for GEX scenarios.')
        bindings,_=await execution_bindings(service,legs,target)
        entries={layer['leg_id']:layer['a_price'] if request.quote_source=='A' else layer['b']['model_price'] for layer in estimate['price_layers']}
        if request.quote_source=='MANUAL':
            require(set(request.manual_entries)=={leg.leg_id for leg in legs},'PRICE_INPUT_INVALID','Manual source needs every fixed leg premium.')
            entries=request.manual_entries
        if runtime:
            frozen=runtime['entry_request']['spec']
            require(frozen['legs']==[leg.model_dump(mode='json') for leg in legs] and frozen['groups']==request.groups,
                'ALGORITHM_INPUT_CHANGED','Runtime pricing must retain the exact active fixed legs and original quantity.')
            entries={ref['leg_id']:ref['entry'] for ref in runtime['control_context']['exit_policy']['rule']['leg_prices']}
        require(all(value is not None for value in entries.values()),'MODEL_INPUT_MISSING','The selected quote source has missing leg values.')
        advice=await asyncio.to_thread(price_groups,chain,legs,bindings,ModelResearchInputs.model_validate(estimate['model_inputs']),entries,horizon_minutes=request.horizon_minutes)
    await service.guard.guard(target)
    async with repo.sessions() as session:
        basket=await repo.basket(session,basket_id,subject,lock=True)
        prior=await repo.previous(session,basket_id,subject,key,'ALGORITHM_PRICE_ADVICE',body)
        if prior is not None:return prior
        repo.version(basket,request.expected_version)
        now=await repo.now(session)
        result=dict(result_id=repo.operation_id(basket_id,subject,key),provider_id='gex_rules',provider_version=chain['provider_version'],
            provider_content_hash=PRICE_PROVIDER_HASH,basket_id=basket_id,resource_version=request.expected_version,
            base_draft_hash=digest(current.get('draft')),plan_hash=(current.get('plan') or {}).get('content_hash'),
            execution_target=target.model_dump(mode='json'),fixed_legs=[leg.model_dump(mode='json') for leg in legs],request=body,chain_result=chain,
            runtime_ref=runtime_ref(runtime) if runtime else None,entry_basis='FROZEN_ROUND_REFERENCES' if runtime else request.quote_source,
            advice=advice,workspace_estimate=estimate,execution_authority=False,
            availability='AVAILABLE' if advice else 'UNAVAILABLE',reason_codes=chain['reason_codes'],
            expires_at=min([chain['expires_at'],*([utc_string(utc_datetime(estimate['model_inputs']['underlying_quote']['as_of'])+
                timedelta(seconds=PRICING_RULES['research_advice_max_age_seconds'])),advice['target_at']] if advice else [])]))
        result['snapshot_hash']=digest(result)
        await repo.receipt(session,basket_id,subject,key,'ALGORITHM_PRICE_ADVICE',body,result)
    return result


async def read(repo,basket_id,subject,result_id,session=None):
    if session is None:
        async with repo.sessions() as owned:return await read(repo,basket_id,subject,result_id,owned)
    await repo.basket(session,basket_id,subject)
    saved=await row(session,"SELECT receipt,receipt_hash FROM option_local_operation WHERE operation_id=:id AND basket_id=:basket AND kind='ALGORITHM_PRICE_ADVICE'",dict(id=result_id,basket=basket_id))
    require(saved is not None,'ALGORITHM_RESULT_NOT_FOUND','This price result does not belong to the combination.')
    return checked(saved['receipt'],saved['receipt_hash'])


async def validate_adoption(repo,session,basket_id,subject,adoption,request):
    result=await read(repo,basket_id,subject,adoption.result_id,session)
    require(result['snapshot_hash']==adoption.snapshot_hash,'CONTENT_HASH_CONFLICT','GEX price evidence changed.')
    require(result['resource_version']==request.expected_version,'ALGORITHM_INPUT_CHANGED','The combination changed after price generation.')
    require(result['provider_content_hash']==PRICE_PROVIDER_HASH and result['advice'] and result['advice']['pricing_content_hash']==PRICING_HASH,
        'ALGORITHM_VERSION_CHANGED','Generate advice with the current pricing provider.')
    now=await repo.now(session)
    require(now<utc_datetime(result['expires_at']),'RESULT_EXPIRED','The price advice expired; generate again.')
    require(result['execution_target']==request.spec.execution_target.model_dump(mode='json') and
        result['fixed_legs']==[leg.model_dump(mode='json') for leg in request.spec.legs] and
        request.spec.groups==result['request']['groups'] and request.adverse_buffer==result['request']['adverse_buffer'] and
        request.total_fee_bound_cash==result['request']['total_fee_bound_cash'] and request.spec.risk_policy.max_loss_cash==result['request']['risk_budget_cash'],
        'ALGORITHM_INPUT_CHANGED','Account, quantity, fees or buffer changed after generation.')
    refs={leg.leg_id:leg for leg in request.spec.exit_policy.rule.leg_prices} if request.spec.exit_policy.rule else {}
    require(set(refs)=={leg.leg_id for leg in request.spec.legs},'PLAN_CONSTRAINT_CONFLICT','These GEX groups require the existing fixed leg-price exit rule.')
    for identity in adoption.selected_group_ids:
        group=next((g for g in result['advice']['field_groups'] if g['group_id']==identity),None)
        require(group and group['available'],'ALGORITHM_GROUP_INVALID','Only available complete groups can be adopted.')
        field={'entry_prices':'entry','sl_prices':'stop','tp_prices':'take_profit'}[identity]
        require(all(price['leg_id'] in refs and D(getattr(refs[price['leg_id']],field))==D(price['price']) for price in group['leg_prices']),
            'ALGORITHM_PRICE_CHANGED','A selected GEX field group was changed; keep it manual or regenerate the advice.')
    require(adoption.manual_conflicts_confirmed,'MANUAL_OVERRIDE_CONFLICT','Explicitly confirm replacement of the selected complete price groups.')
    return dict(source='gex_rules',result_id=result['result_id'],snapshot_hash=result['snapshot_hash'],provider_version=result['provider_version'],
        provider_content_hash=PRICE_PROVIDER_HASH,selected_group_ids=adoption.selected_group_ids,quote_source=result['request']['quote_source'],execution_authority=False)


async def validate_runtime_adoption(service,current,entry,request,subject):
    adoption=request.price_algorithm_adoption
    require(set(adoption.selected_group_ids)<={'sl_prices','tp_prices'},'PLAN_CONSTRAINT_CONFLICT','Runtime GEX advice edits only the supported protection price groups.')
    repo=service.repository
    result=await read(repo,current['basket_id'],subject,adoption.result_id)
    require(result['snapshot_hash']==adoption.snapshot_hash and result['provider_content_hash']==PRICE_PROVIDER_HASH and
        result['advice'] and result['advice']['pricing_content_hash']==PRICING_HASH,'ALGORITHM_RESULT_CHANGED','The supported frozen price evidence is required.')
    async with repo.sessions() as session:now=await repo.now(session)
    require(now<utc_datetime(result['expires_at']),'RESULT_EXPIRED','The GEX preview expired; regenerate before confirming.')
    require(result['execution_target']==entry.context.model_dump(mode='json') and
        result['fixed_legs']==[leg.model_dump(mode='json') for leg in entry.spec.legs] and
        result['request']['groups']==entry.spec.groups,'ALGORITHM_INPUT_CHANGED','Advice belongs to another account or fixed quantity.')
    # Read actual protection now, retaining its version. Native enqueue/Risk
    # repeat CAS before applying, including intervening fills/quantity changes.
    from .round_views import read_round
    fresh=await read_round(service,current['round_id'],subject,fresh=True)
    context=fresh['control_context'];live=context.get('exit_policy') or {}
    require(result.get('runtime_ref') is not None and result['runtime_ref']==runtime_ref(fresh),
        'POSITION_CHANGED','The round, protection, outstanding orders or remaining quantity changed after preview generation.')
    require(context['protection_version']==request.expected_protection_version and fresh['resource_version']==request.expected_version,
        'VERSION_CONFLICT','Round or protection changed while the price preview was open.')
    require(live.get('rule') and live['rule']['mode'] in {'net','any'},'PLAN_CONSTRAINT_CONFLICT','The current exit mode does not support these fixed GEX price groups.')
    next=request.exit_policy.model_dump(mode='json')
    refs={leg['leg_id']:leg for leg in next['rule']['leg_prices']}
    require(set(refs)=={leg.leg_id for leg in entry.spec.legs},'CONTRACT_MISMATCH','Every fixed leg must remain in the runtime preview.')
    for identity in adoption.selected_group_ids:
        group=next_group(result,identity)
        field='stop' if identity=='sl_prices' else 'take_profit'
        key='initial_stop_value' if identity=='sl_prices' else 'take_profit_value'
        require(D(next[key])==D(group['signed_net_value']) and all(D(refs[p['leg_id']][field])==D(p['price']) for p in group['leg_prices']),
            'ALGORITHM_PRICE_CHANGED','Confirm the complete retained GEX group or edit it manually.')
    # Algorithms do not modify exit methods, deadlines, quantities or other
    # fields under cover of a price confirmation.
    import copy
    expected=copy.deepcopy(live)
    for identity in adoption.selected_group_ids:
        group=next_group(result,identity);field='stop' if identity=='sl_prices' else 'take_profit'
        expected['initial_stop_value' if identity=='sl_prices' else 'take_profit_value']=group['signed_net_value']
        prices={p['leg_id']:p['price'] for p in group['leg_prices']}
        for leg in expected['rule']['leg_prices']:leg[field]=prices[leg['leg_id']]
    require(digest(expected)==digest(next),'PLAN_CONSTRAINT_CONFLICT','Only selected complete price groups may change in this confirmation.')
    require(adoption.manual_conflicts_confirmed,'MANUAL_OVERRIDE_CONFLICT','Explicitly confirm selected price differences.')


def next_group(result,identity):
    group=next((g for g in result['advice']['field_groups'] if g['group_id']==identity),None)
    require(group is not None and group['available'],'ALGORITHM_GROUP_INVALID','The selected complete group is unavailable.')
    return group


def runtime_ref(value):
    protection=value.get('protection') or {};orders=protection.get('orders_evidence') or {}
    return dict(round_id=value['round_id'],round_version=value['resource_version'],
        protection_version=value['control_context']['protection_version'],
        exposure_hash=digest(dict(lots=sorted([dict((key,lot.get(key)) for key in
            ('lot_id','leg_id','signed_remaining_contracts','reserved_close_contracts')) for lot in orders.get('lots',[])],key=lambda lot:str(lot['lot_id'])),
            groups=sorted([dict(group_id=(group.get('order_group') or {}).get('order_group_id'),version=group.get('resource_version'),
                filled=(group.get('order_group') or {}).get('filled_groups'),remaining=(group.get('order_group') or {}).get('remaining_groups'),
                status=(group.get('order_group') or {}).get('status')) for group in orders.get('groups',[])],key=lambda group:str(group['group_id'])))))
