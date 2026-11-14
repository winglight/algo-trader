"""Research keeps native IV observations independently of option BBO availability."""
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import json
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.market_data.model_inputs import read_aligned_quotes


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose,missing_contract,allowed',[('RESEARCH',False,True),('ENTRY',False,False),('RESEARCH',True,False)])
async def test_exact_research_observation_can_retain_iv_without_inventing_quotes(purpose,missing_contract,allowed):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    at='2026-10-05T14:00:00Z'
    market=N(quotes=[] if missing_contract else [N(contract_id=l.contract.contract_id,bid=None,ask=None,iv_decimal='0.25',greeks_as_of=at,as_of=at) for l in spec.legs])
    stock=UnderlyingSnapshot(context=spec.execution_target,underlying='SPY',bid='599.99',ask='600.01',last='600',as_of=at,observed_at=at,
        source=spec.execution_target.broker+':native_stock_market',feed='SIP',price_quality='CURRENT',quote_time_basis='PROVIDER_QUOTE',bid_size='10',ask_size='10')
    service=N(snapshot=AsyncMock(return_value=market),underlying_snapshot=AsyncMock(return_value=stock))
    query=N(context=spec.execution_target,legs=spec.legs,purpose=purpose,market_query=lambda:object(),max_leg_skew_ms=2000)
    if allowed:
        actual,native=await read_aligned_quotes(service,query)
        assert actual is market and native==stock
        assert all(q.bid is None and q.ask is None and q.greeks_as_of==at for q in actual.quotes)
    else:
        with pytest.raises(OptionDomainError,match='QUOTE_MISSING'):await read_aligned_quotes(service,query)


@pytest.mark.asyncio
@pytest.mark.parametrize('quality,feed',[('FROZEN','IBKR_FROZEN'),('DELAYED','IBKR_DELAYED')])
@pytest.mark.parametrize('purpose',['RESEARCH','ENTRY','PROTECTION'])
async def test_known_provider_reference_is_research_only_and_never_renews_source_time(quality,feed,purpose):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    source_at='2026-10-05T14:00:00Z'
    received='2026-10-05T14:00:02Z'
    market=N(quotes=[N(contract_id=leg.contract.contract_id,as_of=source_at,bid='1',ask='1.1') for leg in spec.legs])
    stock=UnderlyingSnapshot(context=spec.execution_target,underlying='SPY',bid='599.99',ask='600.01',last='600',
        as_of=source_at,observed_at=received,source=spec.execution_target.broker+':native_stock_market',feed=feed,
        price_quality=quality,quote_time_basis='PROVIDER_QUOTE',bid_size='10',ask_size='10')
    original=stock.model_dump(mode='json')
    service=N(snapshot=AsyncMock(return_value=market),underlying_snapshot=AsyncMock(return_value=stock))
    query=N(context=spec.execution_target,legs=spec.legs,purpose=purpose,market_query=lambda:object(),max_leg_skew_ms=2000)
    if purpose=='RESEARCH':
        actual,native=await read_aligned_quotes(service,query)
        assert actual is market and native.model_dump(mode='json')==original
        assert native.as_of==source_at and native.observed_at==received
        assert native.feed==feed and native.price_quality==quality
    else:
        with pytest.raises(OptionDomainError,match='Current native underlying feed'):
            await read_aligned_quotes(service,query)
    assert stock.model_dump(mode='json')==original


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[
    dict(bid=None,ask=None,last='600'),dict(bid=None),dict(ask=None),dict(bid='0'),dict(ask='599'),
    dict(bid_size=None),dict(ask_size='0'),dict(feed='UNKNOWN'),dict(price_quality='UNKNOWN'),
    dict(quote_time_basis='PROVIDER_SNAPSHOT'),
])
async def test_missing_or_receipt_only_reference_is_not_fabricated_as_research_bbo(change):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    at='2026-10-05T14:00:00Z'
    stock=UnderlyingSnapshot(context=spec.execution_target,underlying='SPY',bid='599.99',ask='600.01',last='600',
        as_of=at,observed_at=at,source=spec.execution_target.broker+':native_stock_market',feed='IBKR_FROZEN',
        price_quality='FROZEN',quote_time_basis='PROVIDER_QUOTE',bid_size='10',ask_size='10').model_copy(update=change)
    service=N(snapshot=AsyncMock(return_value=N(quotes=[])),underlying_snapshot=AsyncMock(return_value=stock))
    query=N(context=spec.execution_target,legs=spec.legs,purpose='RESEARCH',market_query=lambda:object(),max_leg_skew_ms=2000)
    with pytest.raises(OptionDomainError,match='UNDERLYING_QUOTE_MISSING'):
        await read_aligned_quotes(service,query)
    assert stock.bid==change.get('bid','599.99') and stock.ask==change.get('ask','600.01')


@pytest.mark.asyncio
@pytest.mark.parametrize('reference_kind',[None,'NATIVE_SNAPSHOT','HISTORICAL_BID_ASK'])
async def test_complete_research_model_evidence_retains_reference_provenance(tmp_path,monkeypatch,reference_kind):
    from datetime import datetime,timezone
    from hashlib import sha256
    import ati_shared_sdk.common.options.canonical as canonical
    from ati_shared_sdk.common.options.account_evidence import account_key
    from ati_shared_sdk.common.options.market import OptionMarketEvidence
    from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
    import src.market_data.model_inputs as module
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    original_context=spec.execution_target
    if reference_kind=='HISTORICAL_BID_ASK':
        original_context=original_context.model_copy(update={'broker':'IBKR'})
        spec=spec.model_copy(update={'execution_target':original_context,
            'bindings':[b.model_copy(update={'broker':'IBKR'}) for b in spec.bindings]})
    if reference_kind:
        spec=spec.model_copy(update={'execution_target':original_context.model_copy(update={
            'expected_generation':original_context.expected_generation+1}),
            'bindings':[b.model_copy(update={'generation':original_context.expected_generation+1}) for b in spec.bindings]})
    now=datetime(2026,10,5,14,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return now
    monkeypatch.setattr(module,'datetime',Clock)
    at='2026-10-05T12:00:00Z';received='2026-10-05T12:00:02Z';stamp='2026-10-05T14:00:00Z'
    shared=dict(schema='option.reference-input/v1',provider_connection_id=spec.execution_target.profile_id,
        entitlement_scope=account_key(spec.execution_target),underlying='SPY',source_url='https://fixture.invalid/reference',
        source_revision='synthetic-reference',checked_at='2026-10-05T00:00:00Z',valid_from='2026-10-05T04:00:00Z',
        valid_to='2026-10-09T20:00:00Z',coverage_complete=True)
    docs=[dict(shared,dataset_kind='RATES',rate_as_of='2026-10-05T00:00:00Z',compounding='CONTINUOUS',
        day_count='ACT_365F',rate_points=[dict(tenor_seconds=31536000,zero_rate='0.03')]),
        dict(shared,dataset_kind='DIVIDENDS',dividends=[]),
        dict(shared,dataset_kind='TRADING_CALENDAR',sessions=[dict(trade_date=f'2026-10-{day:02d}',closed=False,
            open_at=f'2026-10-{day:02d}T13:30:00Z',option_last_trade_at=f'2026-10-{day:02d}T20:00:00Z') for day in range(5,10)])]
    raw=canonical.canonical_bytes(dict(schema='ati.option.local-model-references.v1',documents=docs))
    file=tmp_path/'sources.json';file.write_bytes(raw)
    source=module.ModelReferenceSource(file,sha256(raw).hexdigest())
    query=OptionModelInputQuery(context=spec.execution_target,legs=spec.legs,bindings=spec.bindings,
        purpose='RESEARCH',max_age_ms=5000,max_leg_skew_ms=2000,groups=1,risk_budget_cash='1000')
    quotes=[dict(contract_id=leg.contract.contract_id,bid='1',ask='1.1',bid_size=10,ask_size=10,
        as_of=at,received_at=received,provider=spec.execution_target.broker,feed='OPRA',quality='RESEARCH_ONLY',
        delta=None,gamma=None,vega_per_vol_point=None,theta_per_day=None,iv_decimal='0.25',
        greeks_source='SYNTHETIC_NATIVE',greeks_as_of=at,oi=None,oi_date=None) for leg in spec.legs]
    wire=dict(query=query.market_query().model_dump(mode='json'),snapshot_id='synthetic-native-snapshot',feed='OPRA',quotes=quotes,
        missing_contract_ids=[],observed_at=stamp,expires_at=at,capability_revision='synthetic',capability_status='IMPLEMENTED',
        executable=False,quality_reasons=['RESEARCH_ONLY'])
    market=OptionMarketEvidence(**wire,snapshot_hash=canonical.digest(wire))
    stock=UnderlyingSnapshot(context=original_context,underlying='SPY',bid='599.99',ask='600.01',last='600',
        as_of=at,observed_at=received,source=spec.execution_target.broker+':native_stock_market',feed='BROKER_FROZEN',
        price_quality='FROZEN',quote_time_basis='PROVIDER_QUOTE',bid_size='10',ask_size='10')
    if reference_kind=='NATIVE_SNAPSHOT':
        stock=stock.model_copy(update={'price_quality':'CURRENT','feed':'IBKR_LIVE','quote_time_basis':'PROVIDER_SNAPSHOT'})
    if reference_kind=='HISTORICAL_BID_ASK':
        stock=stock.model_copy(update={'feed':'IBKR_HISTORICAL_BID_ASK'})
    original=stock.model_dump(mode='json')
    service=N(snapshot=AsyncMock(return_value=market),underlying_snapshot=AsyncMock(return_value=stock),
        runner=N(guard_option_context=AsyncMock()))
    if reference_kind:
        from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchReference,UnderlyingResearchQuery
        reference=UnderlyingResearchReference.from_observation(
            UnderlyingResearchQuery(context=spec.execution_target,underlying='SPY'),stock,reference_kind,stamp)
        service.underlying_snapshot=AsyncMock(side_effect=OptionDomainError('UNDERLYING_QUOTE_MISSING','Empty native snapshot'))
        service.underlying_research_reference=AsyncMock(return_value=reference)
    result=await source.read(service,query)
    assert result.execution_authority is False and result.market.executable is False
    assert result.underlying.model_dump(mode='json')==original
    assert result.model_inputs.underlying_quote.as_of==at
    assert result.source['source_pin']['quote_basis']=='LAST_KNOWN_RESEARCH_OBSERVATION'
    assert result.source['underlying_observation']==dict(feed=stock.feed,price_quality=stock.price_quality,
        quote_time_basis=stock.quote_time_basis,source_at=at,received_at=received,research_only=True)
    assert 'LAST_KNOWN_UNDERLYING_REFERENCE' in result.source['reason_codes']
    assert result.source['source_pin']['underlying_quote_at']==at
    if reference_kind:
        assert result.source['underlying_reference']==reference.model_dump(mode='json')
        assert result.source['source_pin']['underlying_observation_hash']==reference.observation_hash
        assert result.source['source_pin']['underlying_reference_age_ms']==7200000
        assert result.underlying.context==original_context and result.query.context!=original_context
        assert type(result).model_validate(result.model_dump(mode='json'))==result
        changed={**result.model_dump(mode='json'),'query':query.model_copy(update={'purpose':'ENTRY'}).model_dump(mode='json')}
        with pytest.raises(ValueError,match='Only research'):
            type(result).model_validate(changed)
