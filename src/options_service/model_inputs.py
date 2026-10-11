"""Server-owned reference documents plus current scoped native quotes."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, account_key
from ati_shared_sdk.common.options.canonical import decimal_string, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require, OptionDomainError
from ati_shared_sdk.common.options.model_pricing import ModelResearchInputs, UnderlyingThreshold, TargetProfitCap
from ati_shared_sdk.common.options.model_sources import qualify, request_for, KINDS
from ati_shared_sdk.common.options.reference_inputs import OptionReferenceInput
from ati_shared_sdk.common.options.underlying_market import UnderlyingScope
from ati_shared_sdk.common.options.valuation import implied_volatility, OptionValuationRequest
from ati_shared_sdk.common.options.models import CreateProposal


class CreateServerResearchProposal(EvidenceModel):
    proposal: CreateProposal
    threshold: UnderlyingThreshold | None = None
    profit_cap: TargetProfitCap | None = None


class ReferenceFile(EvidenceModel):
    schema_: Literal['ati.option.local-model-references.v1'] = Field(alias='schema')
    documents: list[OptionReferenceInput] = Field(min_length=3, max_length=6)


class LocalModelSource:
    def __init__(self, path, content_sha256):
        require(bool(path) and isinstance(content_sha256, str) and len(content_sha256)==64 and
            all(c in '0123456789abcdef' for c in content_sha256),
            'MODEL_SOURCE_CONFIG_INVALID', 'Model reference file and its SHA256 must be configured together.')
        self.path, self.content_sha256 = Path(path), content_sha256

    def references(self, target, underlying):
        try:
            require(self.path.is_file() and self.path.stat().st_size <= 1048576,
                'MODEL_SOURCE_UNAVAILABLE', 'Configured model reference file is missing or exceeds 1 MiB.')
            with self.path.open('rb') as stream: raw = stream.read(1048577)
        except OSError as exc:
            raise OptionDomainError('MODEL_SOURCE_UNAVAILABLE', 'Configured model references cannot be read.', status=503) from exc
        require(len(raw)<=1048576 and sha256(raw).hexdigest()==self.content_sha256,
            'MODEL_SOURCE_CHANGED', 'Reference file differs from the configured immutable SHA256.')
        try:
            pack = ReferenceFile.model_validate(strict_json_loads(raw))
        except (ValueError, ValidationError) as exc:
            raise OptionDomainError('MODEL_REFERENCE_INVALID', 'Configured model references do not match the versioned schema.') from exc
        selected = [d for d in pack.documents if d.underlying == underlying]
        require(len(selected)==3 and {d.dataset_kind for d in selected}==set(KINDS),
            'MODEL_INPUT_MISSING', 'One rate, dividend and calendar document per underlying is required.')
        require(all(d.provider_connection_id==target.profile_id and d.entitlement_scope==account_key(target) for d in selected),
            'MODEL_INPUT_SOURCE_MISMATCH', 'References must belong to the current profile and stable broker account scope.')
        received = utc_string(datetime.now(timezone.utc))
        records, pins = {}, {}
        for item in selected:
            document = item.model_dump(mode='json', by_alias=True)
            content_hash = digest(document)
            input_id = 'local-ref-'+content_hash[:48]
            records[item.dataset_kind] = [dict(reference=document, source_input_id=input_id, available_at=received)]
            pins[item.dataset_kind] = dict(input_id=input_id, content_hash=content_hash)
        return records, pins

    async def inputs(self, market, spec, quotes, groups, terms):
        records, pins = await asyncio.to_thread(self.references, spec.execution_target, spec.legs[0].contract.underlying)
        native = await market.underlying_snapshot(UnderlyingScope(context=spec.execution_target, underlying=spec.legs[0].contract.underlying))
        now = utc_string(datetime.now(timezone.utc))
        source = dict(reference_inputs=pins, underlying_feeds=[native.feed])
        spot = dict(underlying=native.underlying, bid=native.bid, ask=native.ask,
            bid_size=Decimal(native.bid_size) if native.bid_size is not None else 0,
            ask_size=Decimal(native.ask_size) if native.ask_size is not None else 0,
            quote_at=native.as_of, observed_at=native.observed_at, available_at=native.observed_at,
            source=spec.execution_target.broker, feed=native.feed)
        require(spot['bid'] is not None and spot['ask'] is not None,
            'UNDERLYING_QUOTE_MISSING', 'Current underlying bid/ask is required; last or bar closes are not substituted.')
        # Wire sizes are canonical strings; qualification only needs positivity.
        spot['bid_size'], spot['ask_size'] = decimal_string(spot['bid_size']), decimal_string(spot['ask_size'])
        context = qualify(digest([self.content_sha256, native.model_dump(mode='json')]), source,
            dict(as_of=now, provider=spec.execution_target.broker), native.underlying, records, [spot])
        # Keep pins/JSON evidence canonical rather than Decimal objects.
        context['spot'] = spot
        policy = dict(max_age_ms=spec.entry_policy.max_quote_age_ms,max_cross_leg_skew_ms=spec.entry_policy.max_leg_skew_ms)
        valuations = []
        for leg in spec.legs:
            quote = quotes.get(leg.contract.contract_id)
            require(quote is not None and quote.bid is not None and quote.ask is not None,
                'QUOTE_MISSING', 'Model inversion needs every exact fixed leg quote.')
            require(abs((utc_datetime(quote.as_of)-utc_datetime(native.as_of)).total_seconds())*1000 <= min(2000,policy['max_cross_leg_skew_ms']),
                'MODEL_QUOTE_TIME_SKEW', 'Option and underlying quotes must use the same pricing window.')
            request = request_for(context,leg.contract,now,policy,spec.risk_policy.max_loss_cash,abs(leg.ratio)*groups)
            iv = await asyncio.to_thread(implied_volatility,request,
                decimal_string((Decimal(quote.bid)+Decimal(quote.ask))/2),quote_at=quote.as_of,
                quote_source=quote.provider+':'+quote.feed,max_age_ms=min(30000,policy['max_age_ms']))
            require(iv.sigma is not None,iv.reason_codes[0] if iv.reason_codes else 'IV_MODEL_UNAVAILABLE',
                'Current fixed-leg quote does not produce a converged IV.')
            valuations.append(OptionValuationRequest.model_validate(dict(request.model_dump(mode='json'),sigma=iv.sigma,
                iv_source='BOUNDED_QUOTE_INVERSION:'+quote.provider+':'+quote.feed,iv_as_of=quote.as_of,compute_greeks=False)))
        inputs = ModelResearchInputs(underlying_quote=dict(underlying=native.underlying,bid=native.bid,ask=native.ask,
            as_of=native.as_of,source=native.source),valuations=valuations,threshold=terms.threshold,profit_cap=terms.profit_cap)
        return inputs, dict(source_pin=context['pin'],reference_file_sha256=self.content_sha256,
            input_basis='SERVER_REFERENCES_AND_NATIVE_QUOTES',underlying_quote_basis=native.quote_time_basis,
            research_only=True,execution_authority=False,
            reason_codes=['MODEL_NOT_CERTIFIED_FOR_ENTRY','UNDERLYING_FEED_NOT_CERTIFIED_FOR_ENTRY'])
