"""Independent Market inputs and the model calculation for fixed entry terms."""
import asyncio
from hashlib import sha256
from pathlib import Path

from ati_shared_sdk.common.options import valuation, model_pricing, canonical, economics, semantics, model_entry, model_market
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_entry import OptionModelEntryEvidence, round_trip_fee_bound
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.model_pricing import calculate_research_proposals
from ati_shared_sdk.common.options.canonical import decimal_value as D, decimal_string


def model_implementation_sha256():
    modules=(valuation,model_pricing,canonical,economics,semantics,model_entry,model_market)
    return digest({module.__name__:sha256(Path(module.__file__).read_bytes()).hexdigest() for module in modules})


async def collect_model_inputs(service, request):
    spec,terms=request.spec,request.model_policy
    return await service.guardian.market.model_inputs(OptionModelInputQuery(context=request.context,
        legs=spec.legs,bindings=spec.bindings,purpose='ENTRY',max_age_ms=spec.entry_policy.max_quote_age_ms,
        max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,groups=spec.groups,risk_budget_cash=spec.risk_policy.max_loss_cash,
        expected_reference_sha256=None,threshold=terms.threshold,profit_cap=terms.profit_cap,stress_cap=terms.stress_cap))


async def calculate_model_evidence(inputs, request, fee_policy):
    spec,terms=request.spec,request.model_policy
    market=inputs.market
    require(market.execution_shape is not None and market.execution_shape.get('net_tick') is not None,
        'PRICE_TICK_UNKNOWN','Model entry requires a current supported native net tick.')
    require(fee_policy.opening_fee_cash is not None and fee_policy.closing_fee_cash is not None,
        'FEE_ESTIMATE_UNAVAILABLE','Both independent round-trip fee bounds are required.')
    fees=round_trip_fee_bound(request,fee_policy)
    calculated=await asyncio.to_thread(calculate_research_proposals,spec.legs,inputs.model_inputs,valuation_at=inputs.observed_at,
        target_at=terms.target_at,groups=spec.groups,net_tick=market.execution_shape['net_tick'],
        maximum_signed_debit=spec.order_policy.entry_signed_limit,adverse_buffer=terms.adverse_buffer,
        spreads={quote.contract_id:decimal_string(D(quote.ask)-D(quote.bid)) for quote in market.quotes
            if quote.ask is not None and quote.bid is not None},max_age_ms=spec.entry_policy.max_quote_age_ms,
        max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,total_fee_bound_cash=fees)
    variant=next(item for item in calculated['variants'] if item['variant_id']==terms.kind)
    require(variant['calculation_available'],next((code for code in variant['reason_codes']
        if code!='MODEL_INPUT_MISSING'),'MODEL_NOT_CONVERGED'),'Current fixed model terms cannot produce a limit.')
    return OptionModelEntryEvidence(inputs=inputs,implementation_sha256=model_implementation_sha256(),policy_hash=digest(terms.model_dump(mode='json')),
        calculation=variant['calculation'])
