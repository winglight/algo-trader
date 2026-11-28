"""Server-owned reference documents plus current scoped native quotes."""
import asyncio
from datetime import datetime, timedelta, timezone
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
from ati_shared_sdk.common.options.underlying_market import UnderlyingScope, UnderlyingSnapshot, current_underlying_quote
from ati_shared_sdk.common.options.underlying_reference import (UnderlyingResearchQuery,
    UnderlyingResearchReference, complete_reference)
from ati_shared_sdk.common.options.valuation import implied_volatility, OptionValuationRequest
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery, OptionModelInputEvidence
from ati_shared_sdk.common.options.market_reads import market_scope


class ReferenceFile(EvidenceModel):
    schema_: Literal['ati.option.local-model-references.v1'] = Field(alias='schema')
    documents: list[OptionReferenceInput] = Field(min_length=3, max_length=6)


async def read_aligned_quotes(service, query, *, chain_display=False):
    scope = UnderlyingScope(context=query.context, underlying=query.legs[0].contract.underlying)

    def sourced_snapshot(value):
        snapshot = UnderlyingSnapshot.model_validate(value)
        if query.purpose == 'RESEARCH':
            require(complete_reference(snapshot), 'UNDERLYING_QUOTE_MISSING',
                'Research needs a sourced paired underlying quote; last/bar values and incomplete sides are insufficient.')
        if query.purpose == 'RESEARCH' and not current_underlying_quote(snapshot):
            # A known old provider quote can support research. It never becomes
            # CURRENT, and receipt-only frozen data cannot invent source time.
            require(snapshot.price_quality in {'FROZEN','DELAYED'}
                and not any(kind in snapshot.feed.upper() for kind in ('UNKNOWN','DENIED','UNAVAILABLE'))
                and snapshot.quote_time_basis == 'PROVIDER_QUOTE'
                and snapshot.bid is not None and snapshot.ask is not None
                and Decimal('0') < Decimal(snapshot.bid) <= Decimal(snapshot.ask)
                and snapshot.bid_size is not None and snapshot.ask_size is not None
                and min(Decimal(snapshot.bid_size),Decimal(snapshot.ask_size)) > 0,
                'UNDERLYING_QUOTE_MISSING',
                'Research needs a sourced paired underlying quote; last/bar values, unknown feeds and receipt-only frozen quotes are insufficient.')
            return snapshot
        require(current_underlying_quote(snapshot),
            'UNDERLYING_QUOTE_MISSING', 'Current native underlying feed is required; delayed, frozen and unknown feeds are not used.')
        return snapshot

    async def reference_read(exc):
        read = getattr(service, 'underlying_research_reference', None)
        if (query.purpose != 'RESEARCH' or not callable(read)
                or exc.code not in {'UNDERLYING_QUOTE_MISSING', 'UNDERLYING_DATA_INVALID'}):
            raise exc
        # A separate typed wrapper retains the old source context. Never
        # cast a previous generation's observation into a current snapshot.
        reference = UnderlyingResearchReference.model_validate(await read(
            UnderlyingResearchQuery(context=scope.context, underlying=scope.underlying)))
        require(reference.query.context == scope.context and reference.query.underlying == scope.underlying,
            'UNDERLYING_REFERENCE_SCOPE_MISMATCH', 'Reference changed the research request.')
        return reference

    async def stock_read():
        try:
            return await service.underlying_snapshot(scope)
        except OptionDomainError as exc:
            return await reference_read(exc)

    ibkr_display = chain_display and query.context.broker == 'IBKR'

    async def stock_observation():
        if not ibkr_display:
            return await stock_read()
        return await service.paired_research_underlying(
            UnderlyingResearchQuery(context=scope.context, underlying=scope.underlying))

    option_read = service.chain_model_snapshot if ibkr_display else service.snapshot
    tasks = [asyncio.create_task(option_read(query.market_query())), asyncio.create_task(stock_observation())]
    try:
        market, native = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    if isinstance(native, UnderlyingResearchReference):
        require(query.purpose == 'RESEARCH', 'UNDERLYING_REFERENCE_RESEARCH_ONLY',
            'Entry and protection require a current snapshot, not a retained research reference.')
        require(native.query.context == scope.context and native.query.underlying == scope.underlying,
            'UNDERLYING_REFERENCE_SCOPE_MISMATCH', 'Reference changed the research request.')
    else:
        try:
            native = sourced_snapshot(native)
        except OptionDomainError as exc:
            native = await reference_read(exc)
    by_id = {quote.contract_id: quote for quote in market.quotes}
    quotes = [by_id.get(leg.contract.contract_id) for leg in query.legs]
    require(all(quote is not None for quote in quotes),
        'QUOTE_MISSING', 'Every exact fixed leg needs a native observation.')
    # A research valuation combines the last native option IV with the latest
    # stock observation, including ETH. These are deliberately different clocks.
    if getattr(query,'purpose',None)=='RESEARCH':
        return market,native
    require(all(quote.bid is not None and quote.ask is not None for quote in quotes),
        'QUOTE_MISSING', 'Entry model inversion needs every exact fixed leg quote.')
    skew = timedelta(milliseconds=min(2000, query.max_leg_skew_ms))
    # First-time option qualification can finish after the parallel stock read.
    # Resample only the older stock side once, retaining provider timestamps and
    # the same cross-instrument skew limit. An unchanged stale quote still fails.
    if max(utc_datetime(quote.as_of) for quote in quotes) - utc_datetime(native.as_of) > skew:
        native = sourced_snapshot(await service.underlying_snapshot(scope))
    require(all(abs(utc_datetime(quote.as_of) - utc_datetime(native.as_of)) <= skew for quote in quotes),
        'MODEL_QUOTE_TIME_SKEW', 'Option and underlying quotes must use the same pricing window.')
    return market, native


class ModelReferenceSource:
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

    async def read(self, service, query: OptionModelInputQuery, *, chain_display=False):
        # Research retains the actual observation clocks. Entry and protection
        # still collect quotes after the slower reference acquisition.
        if chain_display and query.purpose == 'RESEARCH':
            tasks = [asyncio.create_task(self.acquire(service, query)),
                     asyncio.create_task(read_aligned_quotes(service, query, chain_display=True))]
            try:
                (records, pins, provenance), (market, native) = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        else:
            records, pins, provenance = await self.acquire(service, query)
            market, native = await read_aligned_quotes(service, query, chain_display=chain_display)
        target, underlying = query.context, query.legs[0].contract.underlying
        reference = native if isinstance(native, UnderlyingResearchReference) else None
        if reference is not None:
            native = reference.observation
        quotes = {quote.contract_id: quote for quote in market.quotes}
        now = utc_string(datetime.now(timezone.utc))
        source = dict(reference_inputs=pins, underlying_feeds=[native.feed])
        spot = dict(underlying=native.underlying, bid=native.bid, ask=native.ask,
            bid_size=Decimal(native.bid_size) if native.bid_size is not None else 0,
            ask_size=Decimal(native.ask_size) if native.ask_size is not None else 0,
            quote_at=native.as_of, observed_at=native.observed_at, available_at=native.observed_at,
            source=target.broker, feed=native.feed)
        require(spot['bid'] is not None and spot['ask'] is not None,
            'UNDERLYING_QUOTE_MISSING', 'Current underlying bid/ask is required; last or bar closes are not substituted.')
        # Wire sizes are canonical strings; qualification only needs positivity.
        spot['bid_size'], spot['ask_size'] = decimal_string(spot['bid_size']), decimal_string(spot['ask_size'])
        research=query.purpose=='RESEARCH'
        context = qualify(market.snapshot_hash, source,
            dict(as_of=now, provider=target.broker), native.underlying, records, [spot],
            **({'research_observation':True} if research else {}))
        # Keep pins/JSON evidence canonical rather than Decimal objects.
        context['spot'] = spot
        policy = dict(max_age_ms=query.max_age_ms,max_cross_leg_skew_ms=query.max_leg_skew_ms)
        valuations, chain_calibrations, bar_calibrations = [], {}, {}
        for leg in query.legs:
            quote = quotes.get(leg.contract.contract_id)
            request = request_for(context,leg.contract,now,policy,query.risk_budget_cash,abs(leg.ratio)*query.groups,
                **({'research_observation':True} if research else {}))
            if research and quote.iv_decimal is not None and quote.greeks_source and quote.greeks_as_of:
                sigma,iv_at=quote.iv_decimal,quote.greeks_as_of
                iv_source='NATIVE_RESEARCH:'+quote.provider+':'+quote.feed+':'+quote.greeks_source
            else:
                quoted=quote.bid is not None and quote.ask is not None and Decimal('0')<=Decimal(quote.bid)<=Decimal(quote.ask)
                if chain_display and research and not quoted:
                    from .chain_iv import trade_bar_calibration
                    calibration,premium,iv_at,metadata=await trade_bar_calibration(service,query,leg,request)
                    iv_source='BOUNDED_NATIVE_BAR_INVERSION:'+target.broker
                    iv=await asyncio.to_thread(implied_volatility,calibration,premium,quote_at=iv_at,
                        quote_source=metadata['option_history_source'],max_age_ms=5000)
                    require(iv.sigma is not None,iv.reason_codes[0] if iv.reason_codes else 'IV_MODEL_UNAVAILABLE',
                        '原生已完成成交线未能产生收敛的 IV。')
                    sigma=iv.sigma
                    metadata.update(sigma=sigma,iv_source=iv_source)
                    metadata['calibration_hash']=digest(metadata)
                    bar_calibrations[leg.contract.contract_id]=metadata
                    valuations.append(OptionValuationRequest.model_validate(dict(request.model_dump(mode='json'),sigma=sigma,
                        iv_source=iv_source,iv_as_of=iv_at,compute_greeks=False)))
                    continue
                require(quoted,'MODEL_IV_MISSING','模型估价需要原生 IV，或可用于反演 IV 的真实双边期权报价。')
                # Never invert yesterday's option premium against today's ETH
                # stock price. Inversion still needs coherent, current inputs.
                calibration = request
                skew = abs((utc_datetime(quote.as_of)-utc_datetime(native.as_of)).total_seconds())*1000
                quote_age = (utc_datetime(now)-utc_datetime(quote.as_of)).total_seconds()*1000
                if chain_display and research and (skew>query.max_leg_skew_ms or quote_age>query.max_age_ms):
                    from .chain_iv import historical_calibration
                    calibration, chain_calibrations[leg.contract.contract_id] = await historical_calibration(service,target,request,quote)
                else:
                    require(not research or skew<=query.max_leg_skew_ms,
                        'MODEL_IV_MISSING','Premarket estimation requires the native option IV; stale option and current stock prices cannot be inverted together.')
                iv = await asyncio.to_thread(implied_volatility,calibration,
                    decimal_string((Decimal(quote.bid)+Decimal(quote.ask))/2),quote_at=quote.as_of,
                    quote_source=quote.provider+':'+quote.feed,max_age_ms=min(30000,policy['max_age_ms']))
                require(iv.sigma is not None,iv.reason_codes[0] if iv.reason_codes else 'IV_MODEL_UNAVAILABLE',
                    'Current fixed-leg quote does not produce a converged IV.')
                sigma,iv_at,iv_source=iv.sigma,quote.as_of,'BOUNDED_QUOTE_INVERSION:'+quote.provider+':'+quote.feed
            valuations.append(OptionValuationRequest.model_validate(dict(request.model_dump(mode='json'),sigma=sigma,
                iv_source=iv_source,iv_as_of=iv_at,compute_greeks=False)))
        inputs = ModelResearchInputs(underlying_quote=dict(underlying=native.underlying,bid=native.bid,ask=native.ask,
            as_of=native.as_of,source=native.source),valuations=valuations,threshold=query.threshold,profit_cap=query.profit_cap,stress_cap=query.stress_cap)
        context['pin']['option_snapshot_hash'] = market.snapshot_hash
        if reference is not None:
            context['pin']['underlying_observation_hash'] = reference.observation_hash
            context['pin']['underlying_reference_basis'] = reference.quote_basis
            context['pin']['underlying_reference_read_at'] = reference.read_at
            context['pin']['underlying_reference_age_ms'] = reference.observation_age_ms
        source_evidence = dict(source_pin=context['pin'],reference_file_sha256=self.content_sha256,
            input_basis='SERVER_REFERENCES_AND_NATIVE_QUOTES',underlying_quote_basis=native.quote_time_basis,
            research_only=True,execution_authority=False,
            reason_codes=['LAST_KNOWN_OPTION_IV','RESEARCH_ONLY'] if research else [])
        if research:
            source_evidence['underlying_observation'] = dict(feed=native.feed,price_quality=native.price_quality,
                quote_time_basis=native.quote_time_basis,source_at=native.as_of,received_at=native.observed_at,
                research_only=True)
        source_evidence['reference_provenance'] = provenance
        if reference is not None:
            source_evidence['underlying_reference'] = reference.model_dump(mode='json')
        if chain_calibrations:
            source_evidence['chain_display_calibrations'] = chain_calibrations
        if bar_calibrations:
            source_evidence['historical_iv_calibrations']=bar_calibrations
            source_evidence['reason_codes']=['HISTORICAL_NATIVE_BAR_IV','RESEARCH_ONLY']
        if research and (reference is not None or not current_underlying_quote(native)):
            source_evidence['reason_codes'].append('LAST_KNOWN_UNDERLYING_REFERENCE')

        await service.runner.guard_option_context(market_scope(target))
        observed = datetime.now(timezone.utc)
        # Research receipt lifetime is separate from the retained source clocks.
        # ENTRY evidence continues to expire with the original native quotes.
        expires = (observed+timedelta(milliseconds=query.max_age_ms) if research else min([utc_datetime(market.expires_at), utc_datetime(native.as_of)+timedelta(milliseconds=query.max_age_ms)] +
            [utc_datetime(item.iv_as_of)+timedelta(milliseconds=query.max_age_ms) for item in valuations]))
        # Numerical work can outlive a native quote, especially under load.
        # Fail as a typed domain error before DTO validation wraps it
        # in a Pydantic exception (and turns the HTTP response into a 500).
        if observed >= expires:
            raise OptionDomainError('MODEL_INPUT_STALE',
                'Native quotes expired during model calculation; refresh the estimate with current quotes.', status=409)
        wire = dict(query=query.model_dump(mode='json'),market=market.model_dump(mode='json'),
            underlying=native.model_dump(mode='json'),model_inputs=inputs.model_dump(mode='json'),source=source_evidence,
            observed_at=utc_string(observed),expires_at=utc_string(expires),execution_authority=False)
        return OptionModelInputEvidence(evidence_hash=digest(wire),**wire)

    async def acquire(self, service, query):
        records, pins = await asyncio.to_thread(self.references, query.context, query.legs[0].contract.underlying)
        return records, pins, dict(input_basis='IMMUTABLE_LOCAL_REFERENCE_FILE')


class BrokerModelReferenceSource(ModelReferenceSource):
    """Use the local Runner's shared collector and its environment-owned cache."""
    content_sha256 = None

    def __init__(self): pass

    async def acquire(self, service, query):
        from ati_shared_sdk.common.options.reference_collection import LocalReferenceQuery
        result = await service.runner.option_reference_inputs(LocalReferenceQuery(context=query.context,
            underlying=query.legs[0].contract.underlying, through=max(leg.contract.expiry for leg in query.legs)))
        records, pins = {}, {}
        for item in result.documents:
            document = item.model_dump(mode='json', by_alias=True)
            content_hash = digest(document); input_id = 'local-ref-' + content_hash[:48]
            records[item.dataset_kind] = [dict(reference=document, source_input_id=input_id, available_at=result.observed_at)]
            pins[item.dataset_kind] = dict(input_id=input_id, content_hash=content_hash)
        return records, pins, dict(result.provenance, receipt_hash=result.content_hash)
