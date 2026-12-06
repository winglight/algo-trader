"""Only completed, scoped native trades can restore research IV after hours."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import json
import pytest
from algo_trader_broker_sdk.options import OptionBar,OptionHistoryPage,BrokerOptionBinding
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.valuation import OptionValuationRequest,implied_volatility,value_option
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from src.market_data.chain_iv import _closed_dividend_gap, _prior_session_quote, trade_bar_calibration

SPEC=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
AT='2026-10-05T14:00:00Z';CLOSE='2026-10-05T13:59:00Z'


def test_dividend_history_can_bridge_thanksgiving_but_not_a_trading_open():
    from ati_shared_sdk.common.options.canonical import utc_datetime

    prior_close = utc_datetime('2026-11-25T21:14:59Z')
    assert _closed_dividend_gap(prior_close, utc_datetime('2026-11-27T05:00:00Z'))
    assert not _closed_dividend_gap(prior_close, utc_datetime('2026-11-28T05:00:00Z'))
    assert not _closed_dividend_gap(utc_datetime('2026-11-25T20:30:00Z'), utc_datetime('2026-11-27T05:00:00Z'))


@pytest.mark.parametrize('quote_at,now,accepted', [
    ('2026-11-25T21:14:59Z','2026-11-27T12:00:00Z',True),
    ('2026-11-25T21:16:00Z','2026-11-27T12:00:00Z',False),
    ('2026-11-24T21:14:59Z','2026-11-27T12:00:00Z',False),
    ('2026-11-25T21:14:59Z','2026-11-27T14:30:00Z',False),
    ('2026-11-27T18:14:59Z','2026-11-29T12:00:00Z',True),
])
def test_only_actual_previous_session_extends_the_research_iv_window(quote_at,now,accepted):
    from ati_shared_sdk.common.options.canonical import utc_datetime
    assert _prior_session_quote(utc_datetime(quote_at),utc_datetime(now)) == accepted


def valuation(leg):
    return OptionValuationRequest(contract=leg.contract,underlying_price='600',valuation_at=AT,target_at=AT,last_trade_at='2026-10-09T20:00:00Z',
        sigma=None,iv_source=None,iv_as_of=None,rate_curve=[dict(tenor_seconds=31536000,zero_rate='0.03')],curve_as_of='2026-10-05T00:00:00Z',curve_version='synthetic-rate',
        dividends=[],dividend_coverage_complete=True,dividend_coverage_from='2026-10-05T00:00:00Z',dividend_coverage_to='2026-10-09T20:00:00Z',
        dividend_version='synthetic-dividend',calendar_version='synthetic-calendar',tolerance=dict(net_tick='0.01',risk_budget_cash='1000',contract_quantity=1),compute_greeks=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['valid','empty','zero-volume','other-contract','unfinished',
    'rolled-calendar','rolled-overnight','rolled-older-trade','paged-rolled-calendar',
    'calendar-outage','ambiguous-date','other-calendar-error','cursor-loop'])
async def test_historical_iv_requires_completed_scoped_trade_and_paired_stock(kind):
    leg=SPEC.legs[0];query=OptionModelInputQuery(context=SPEC.execution_target.model_copy(update={'broker':'IBKR'}),legs=[leg],bindings=[SPEC.bindings[0].model_copy(update={'broker':'IBKR'})],purpose='RESEARCH',max_age_ms=5000,max_leg_skew_ms=2000,groups=1,risk_budget_cash='1000')
    overnight=kind=='rolled-overnight'
    at_now={'rolled-overnight':'2026-10-06T05:00:00Z','rolled-older-trade':'2026-10-06T15:00:00Z'}.get(kind, AT)
    at_close='2026-10-05T20:00:00Z' if overnight else CLOSE
    bar_time='2026-10-05T19:59:00Z' if overnight else '2026-10-05T13:58:00Z'
    request=valuation(leg).model_copy(update=dict(valuation_at=at_now,target_at=at_now,
        dividend_coverage_from='2026-10-06T04:00:00Z' if overnight else '2026-10-05T00:00:00Z'))
    original=request.model_dump(mode='json'); original.update(valuation_at=at_close,target_at=at_close,sigma='0.2',iv_source='SYNTHETIC',iv_as_of=at_close,dividend_coverage_from='2026-10-05T00:00:00Z')
    premium=value_option(OptionValuationRequest(**original)).fair_price
    bar=OptionBar(leg.contract.contract_id,bar_time,premium,premium,premium,premium,10)
    if kind=='zero-volume':bar=replace(bar,volume=0)
    if kind=='other-contract':bar=replace(bar,canonical_id=SPEC.legs[1].contract.contract_id)
    if kind=='unfinished':bar=replace(bar,time=at_now)
    page=OptionHistoryPage('BAR',() if kind=='empty' else (bar,),(),(),None,True,'PARTIAL','SYNTHETIC_NATIVE_HISTORICAL',at_now)
    native=BrokerOptionBinding('synthetic','1','paper',query.context.account_id,leg.contract.contract_id,'synthetic-id','SYNTHETIC','SMART',AT,'synthetic')
    stock=dict(time=bar_time,open='600',high='600',low='600',close='600',volume='100')
    history=N(bars=[N(time=stock['time'],close='600',model_dump=lambda **kw:stock)],source=query.context.broker+':native_stock_market',observed_at=AT)
    service=N(calendar=AsyncMock(return_value=N(calendar={'sessions':[dict(is_trading_day=True,session_open_at='2026-10-05T13:30:00Z',session_close_at='2026-10-05T20:00:00Z')]})),
        _qualified=AsyncMock(return_value=(market_scope(query.context),{'history_feeds':['synthetic_native'],'default_history_feed':'synthetic_native'},(native,))),
        native_read=AsyncMock(return_value=page),underlying_history=AsyncMock(return_value=history))
    # Keep actual history envelope validation; use a typed page for stock.
    from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage
    async def stock_history(q):return UnderlyingHistoryPage(**q.model_dump(),bars=[stock],source=query.context.broker+':native_stock_market',observed_at=AT,coverage='PARTIAL')
    service.underlying_history=stock_history
    if kind in {'rolled-calendar','rolled-overnight','rolled-older-trade','paged-rolled-calendar','cursor-loop'}:
        service.calendar.side_effect=OptionDomainError('BROKER_OPTIONS_CONTRACT_INVALID',
            'Requested date is absent or ambiguous in IB liquidHours',status=502)
    if kind == 'rolled-calendar':
        service.calendar.side_effect = OptionDomainError('OPTION_CALENDAR_DATE_UNAVAILABLE', 'No dates supplied', status=422)
    if kind == 'rolled-older-trade':
        async def read_window(native_request, _operation):
            if native_request.time_from <= bar.time < native_request.time_to:
                return page
            return replace(page, bars=())
        service.native_read.side_effect = read_window
    if kind in {'paged-rolled-calendar','cursor-loop'}:
        first=replace(page,bars=(),next_cursor='synthetic-page',complete=False)
        service.native_read.side_effect=[first,page if kind=='paged-rolled-calendar' else first]
    if kind in {'calendar-outage','other-calendar-error','ambiguous-date'}:
        code={'calendar-outage': 'BROKER_CONNECTION_UNAVAILABLE', 'other-calendar-error': 'BROKER_OPTIONS_CONTRACT_INVALID',
              'ambiguous-date': 'OPTION_CALENDAR_DATE_AMBIGUOUS'}[kind]
        service.calendar.side_effect=OptionDomainError(code,'Synthetic unrelated failure',status=503)
        with pytest.raises(OptionDomainError,match='Synthetic unrelated failure'):
            await trade_bar_calibration(service,query,leg,request)
        service.native_read.assert_not_awaited()
        return
    if kind not in {'valid','rolled-calendar','rolled-overnight','rolled-older-trade','paged-rolled-calendar'}:
        with pytest.raises(OptionDomainError,match='MODEL_IV_MISSING'):await trade_bar_calibration(service,query,leg,request)
        return
    calibration,price,at,record=await trade_bar_calibration(service,query,leg,request)
    assert at==at_close and price==premium and calibration.underlying_price=='600'
    result=implied_volatility(calibration,price,quote_at=at,quote_source=record['option_history_source'],max_age_ms=5000)
    assert result.sigma is not None
    record.update(sigma=result.sigma,iv_source='BOUNDED_NATIVE_BAR_INVERSION:'+query.context.broker)
    record['calibration_hash']=digest(record)
    from ati_shared_sdk.common.options.model_market import research_bar_iv_matches
    item=request.model_copy(update=dict(sigma=result.sigma,iv_source=record['iv_source'],iv_as_of=at))
    assert research_bar_iv_matches(record,leg,item,query.context,at_now)
    assert not research_bar_iv_matches({**record,'sigma':'0.9'},leg,item,query.context,at_now)
    assert not research_bar_iv_matches(record,leg,item,query.context,'2026-10-07T14:00:00Z')
    assert service.native_read.call_args.args[0].purpose=='RESEARCH'
    if 'rolled-' in kind:
        requests = [call.args[0] for call in service.native_read.call_args_list]
        newest = requests[0]
        assert newest.time_to == at_now
        assert utc_datetime(newest.time_to) - utc_datetime(newest.time_from) == timedelta(days=1)
        if kind == 'rolled-older-trade':
            assert len(requests) == 2
            older = requests[1]
            assert older.time_to == newest.time_from
            assert utc_datetime(newest.time_to) - utc_datetime(older.time_from) == timedelta(hours=36)
        elif kind != 'paged-rolled-calendar':
            assert len(requests) == 1
    if overnight:assert record['underlying_calibration']['overnight_bridge'] is True
    if kind=='paged-rolled-calendar':
        assert service.native_read.await_count==2
        assert service.native_read.call_args.args[0].cursor=='synthetic-page'
