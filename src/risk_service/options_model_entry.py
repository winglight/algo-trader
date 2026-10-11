"""Risk-owned model approval and independent Market input collection."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from ati_shared_sdk.common.options import valuation, model_pricing, canonical, economics, semantics, model_entry, model_market
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_entry import OptionModelExecutionCertificate, OptionModelEntryEvidence, round_trip_fee_bound
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.model_pricing import calculate_research_proposals
from ati_shared_sdk.common.options.canonical import decimal_value as D, decimal_string, utc_datetime
from ati_shared_sdk.common.options.semantics import structure_family


def model_implementation_sha256():
    modules=(valuation,model_pricing,canonical,economics,semantics,model_entry,model_market)
    return digest({module.__name__:sha256(Path(module.__file__).read_bytes()).hexdigest() for module in modules})


class OptionModelCertificates:
    def __init__(self, certificates=()):
        self.certificates=tuple(OptionModelExecutionCertificate.model_validate(item) for item in certificates)
        self.implementation_sha256=model_implementation_sha256()
        require(all(item.implementation_sha256==self.implementation_sha256 for item in self.certificates),
            'MODEL_IMPLEMENTATION_CHANGED','Installed model approval does not cover the current implementation bytes.')
        keys=[(digest(item.context.model_dump(mode='json')),item.kind) for item in self.certificates]
        require(len(set(keys))==len(keys),'MODEL_CERTIFICATE_INVALID','Install one current model certificate per context and template kind.')

    @classmethod
    def from_json(cls, raw):
        values=strict_json_loads(raw) if raw else []
        require(type(values) is list,'MODEL_CERTIFICATE_INVALID','Server model certificates must be a list.')
        return cls(values)

    def current(self, request):
        now=datetime.now(timezone.utc)
        terms,spec=request.model_policy,request.spec
        matches=[item for item in self.certificates if terms is not None and item.context==request.context and item.kind==terms.kind]
        require(len(matches)==1,'MODEL_NOT_CERTIFIED_FOR_ENTRY','No installed server model approval covers this request.')
        item=matches[0]
        require(item.implementation_sha256==self.implementation_sha256 and
            item.certification==('LIVE_CERTIFIED' if request.context.environment=='LIVE' else 'PAPER_CERTIFIED') and
            item.structure==structure_family([leg.model_dump(mode='json') for leg in spec.legs]) and
            set(item.contract_ids)=={leg.contract.contract_id for leg in spec.legs} and spec.groups<=item.max_groups and
            utc_datetime(item.as_of)<=now<utc_datetime(item.expires_at),
            'MODEL_NOT_CERTIFIED_FOR_ENTRY','Installed model approval is expired or covers another account/structure/quantity.')
        return item


async def collect_model_evidence(service, request, fee_policy):
    cert=service.model_certificates.current(request)
    spec,terms=request.spec,request.model_policy
    inputs=await service.guardian.market.model_inputs(OptionModelInputQuery(context=request.context,
        legs=spec.legs,bindings=spec.bindings,purpose='ENTRY',max_age_ms=spec.entry_policy.max_quote_age_ms,
        max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,groups=spec.groups,risk_budget_cash=spec.risk_policy.max_loss_cash,
        expected_reference_sha256=cert.reference_file_sha256,threshold=terms.threshold,profit_cap=terms.profit_cap))
    market=inputs.market
    require(market.execution_shape is not None and market.execution_shape.get('net_tick') is not None,
        'PRICE_TICK_UNKNOWN','Model entry requires a current certified native net tick.')
    require(fee_policy.opening_fee_cash is not None and fee_policy.closing_fee_cash is not None,
        'FEE_ESTIMATE_UNAVAILABLE','Both independent round-trip fee bounds are required.')
    fees=round_trip_fee_bound(request,fee_policy)
    calculated=calculate_research_proposals(spec.legs,inputs.model_inputs,valuation_at=inputs.observed_at,
        target_at=terms.target_at,groups=spec.groups,net_tick=market.execution_shape['net_tick'],
        maximum_signed_debit=spec.order_policy.entry_signed_limit,adverse_buffer=terms.adverse_buffer,
        spreads={quote.contract_id:decimal_string(D(quote.ask)-D(quote.bid)) for quote in market.quotes
            if quote.ask is not None and quote.bid is not None},max_age_ms=spec.entry_policy.max_quote_age_ms,
        max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,total_fee_bound_cash=fees)
    variant=next(item for item in calculated['variants'] if item['variant_id']==terms.kind)
    require(variant['calculation_available'],next((code for code in variant['reason_codes']
        if code!='MODEL_NOT_CERTIFIED_FOR_ENTRY'),'MODEL_NOT_CONVERGED'),'Current fixed model terms cannot produce a limit.')
    return OptionModelEntryEvidence(inputs=inputs,certificate=cert,policy_hash=digest(terms.model_dump(mode='json')),
        calculation=variant['calculation'])
