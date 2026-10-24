"""Last native option IV + a newer ETH stock quote remain research evidence."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery, OptionModelInputEvidence
from ati_shared_sdk.common.options.models import Quote
from ati_shared_sdk.common.options.valuation import MODEL_VERSION, OptionValuationRequest
from src.market_data import model_inputs as module


@pytest.mark.asyncio
@pytest.mark.parametrize('with_iv',[True,False])
async def test_premarket_model_uses_native_iv_without_inverting_incoherent_clocks(monkeypatch,with_iv):
    spec=json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec']
    query=OptionModelInputQuery(context=spec['execution_target'],legs=spec['legs'],bindings=spec['bindings'],
        purpose='RESEARCH',feed='OPRA',max_age_ms=3000,max_leg_skew_ms=1000,groups=1,risk_budget_cash='1000')
    now=datetime(2026,10,5,12,tzinfo=timezone.utc);at=utc_string(now);old=utc_string(now-timedelta(hours=16))
    class Clock:
        @classmethod
        def now(cls,tz):return now
    monkeypatch.setattr(module,'datetime',Clock)
    quotes=[Quote(contract_id=leg.contract.contract_id,bid='3',ask='3.1',bid_size=10,ask_size=10,
        as_of=old,received_at=at,provider=query.context.broker,feed='OPRA',quality='STALE',
        iv_decimal='0.2' if with_iv else None,greeks_source='PROVIDER_MODEL',greeks_as_of=old,
        delta=None,gamma=None,vega_per_vol_point=None,theta_per_day=None,oi=None,oi_date=None) for leg in query.legs]
    wire=dict(query=query.market_query().model_dump(mode='json'),snapshot_id='test',feed='OPRA',
        quotes=[q.model_dump(mode='json') for q in quotes],missing_contract_ids=[],observed_at=at,expires_at=old,
        capability_revision='test',capability_status='IMPLEMENTED',executable=False,quality_reasons=['QUOTE_STALE'])
    market=OptionMarketEvidence(snapshot_hash=digest(wire),**wire)
    native=dict(context=query.context.model_dump(mode='json'),underlying='SPY',bid='605',ask='605.02',last=None,
        bid_size='10',ask_size='10',as_of=at,observed_at=at,feed='SIP',source=query.context.broker+':native_stock_market',
        price_quality='CURRENT',quote_time_basis='PROVIDER_QUOTE')
    pin=dict(model_version=MODEL_VERSION,underlying_feed='SIP',underlying_quote_at=at,quote_basis='LAST_KNOWN_RESEARCH_OBSERVATION')
    monkeypatch.setattr(module,'qualify',lambda *args,**kwargs:{'pin':dict(pin)})
    def request_for(context,contract,stamp,policy,budget,quantity,**kwargs):
        assert kwargs['research_observation'] is True
        return OptionValuationRequest(contract=contract,underlying_price='605.01',valuation_at=stamp,target_at=stamp,
            last_trade_at=contract.expiry+'T20:00:00Z',sigma=None,iv_source=None,iv_as_of=None,
            rate_curve=[dict(tenor_seconds=31536000,zero_rate='0.03')],curve_as_of=old,curve_version='test',
            dividends=[],dividend_coverage_complete=True,dividend_coverage_from=old,
            dividend_coverage_to=contract.expiry+'T20:00:00Z',dividend_version='test',calendar_version='test',
            tolerance=dict(net_tick='0.01',risk_budget_cash=budget,contract_quantity=quantity),compute_greeks=False)
    monkeypatch.setattr(module,'request_for',request_for)
    invert=AsyncMock(side_effect=AssertionError('Do not invert stale option prices against the ETH spot'))
    monkeypatch.setattr(module,'implied_volatility',invert)
    service=N(snapshot=AsyncMock(return_value=market),underlying_snapshot=AsyncMock(return_value=native),
        runner=N(guard_option_context=AsyncMock()))
    source=module.BrokerModelReferenceSource();source.acquire=AsyncMock(return_value=({}, {}, {}))
    if not with_iv:
        with pytest.raises(OptionDomainError,match='MODEL_IV_MISSING'):await source.read(service,query)
        return
    result=await source.read(service,query)
    assert result.market.expires_at==old and result.underlying.as_of==at
    assert all(v.sigma=='0.2' and v.iv_as_of==old and v.underlying_price=='605.01' for v in result.model_inputs.valuations)
    assert result.source['source_pin']['quote_basis']=='LAST_KNOWN_RESEARCH_OBSERVATION'
    assert result.execution_authority is False
    invert.assert_not_called()
    # Even a newly checksummed envelope cannot turn native research IV into
    # opening evidence by changing the query purpose.
    forged=result.model_dump(mode='json');forged['query']['purpose']='ENTRY';forged['market']['query']['purpose']='ENTRY'
    forged['market']['snapshot_hash']=digest({k:v for k,v in forged['market'].items() if k!='snapshot_hash'})
    forged['source']['source_pin']['option_snapshot_hash']=forged['market']['snapshot_hash']
    forged['evidence_hash']=digest({k:v for k,v in forged.items() if k!='evidence_hash'})
    with pytest.raises(ValueError,match='MODEL_INPUT_CHANGED'):OptionModelInputEvidence.model_validate(forged)
