"""Research display IV from a retained option quote and a completed stock bar."""
from datetime import time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery, UnderlyingHistoryPage, validate_history
from ati_shared_sdk.common.options.valuation import OptionValuationRequest


def _closed_dividend_gap(quote_at, covered_from):
    import exchange_calendars

    ny = ZoneInfo('America/New_York')
    prior, coverage = (stamp.astimezone(ny) for stamp in (quote_at, covered_from))
    if coverage.time() != time(0):
        return False
    calendar = exchange_calendars.get_calendar('XNYS')
    day = prior.date().isoformat()
    return (calendar.is_session(day) and quote_at >= calendar.session_close(day)
            and covered_from <= calendar.session_open(calendar.next_session(day)))


def _prior_session_quote(quote_at, now):
    """Allow the actual last session over a holiday, up to the next open."""
    import exchange_calendars

    if not timedelta(0) <= now-quote_at <= timedelta(days=7):
        return False
    calendar = exchange_calendars.get_calendar('XNYS')
    day = now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    if calendar.is_session(day):
        if now >= calendar.session_open(day):
            return False
        session = calendar.previous_session(day)
    else:
        session = calendar.date_to_session(day, direction='previous')
    # Eligible ETF options may trade for 15 minutes after the stock close.
    return calendar.session_open(session) <= quote_at <= calendar.session_close(session) + timedelta(minutes=15)


async def historical_calibration(service, target, request, quote):
    """Never substitute a current underlying price for a historical option quote."""
    at, now = utc_datetime(quote.as_of), utc_datetime(request.valuation_at)
    within_window = timedelta(0) <= now-at <= timedelta(hours=36)
    if not within_window and target.broker == 'IBKR' and getattr(quote,'reference_pricing_allowed',False):
        within_window = (quote.quality == 'RESEARCH_ONLY' and _prior_session_quote(at, now))
    require(within_window and
        utc_datetime(request.curve_as_of) <= at and
        all(utc_datetime(item.announced_at) <= at for item in request.dividends),
        'MODEL_IV_MISSING', 'No qualified historical inputs cover the original option quote.')
    covered_from = utc_datetime(request.dividend_coverage_from)
    if covered_from > at:
        # The native US dividend reference applies ex dates at 09:30 ET.
        # The gap can span a holiday, but it cannot contain an ex-date opening.
        require(_closed_dividend_gap(at, covered_from),
            'MODEL_IV_MISSING', 'Dividend references do not cover the historical calibration window.')
    end = at.replace(second=0,microsecond=0)
    query = UnderlyingHistoryQuery(context=target,underlying=request.contract.underlying,
        time_from=utc_string(end-timedelta(minutes=3)),time_to=utc_string(end),timeframe='1Min')

    async def load(sip):
        wire = (await service.runner._options_http('/underlying/chain-reference-history',query.model_dump(mode='json'))
            if sip else await service.underlying_history(query))
        return validate_history(query,UnderlyingHistoryPage.model_validate(wire))

    cache = getattr(service,'read_cache',None)
    async def sample(sip):
        history=await (cache.read(('chain-iv-bar',sip,digest(query.model_dump(mode='json'))),lambda:load(sip),ttl=60,
            valid=lambda _:True) if cache is not None else load(sip))
        return history,next((bar for bar in reversed(history.bars)
            if timedelta(0)<=at-(utc_datetime(bar.time)+timedelta(minutes=1))<=timedelta(seconds=90)
            and Decimal(bar.close)>0),None)

    history,bar=await sample(False)
    sip=bar is None and target.broker=='ALPACA' and now-end>=timedelta(minutes=16)
    if sip:history,bar=await sample(True)
    require(bar is not None,'MODEL_IV_MISSING','No completed native stock bar is close to the original option quote.')
    calibration = OptionValuationRequest.model_validate({**request.model_dump(mode='json'),
        'underlying_price':bar.close,'valuation_at':quote.as_of,'target_at':quote.as_of,
        'dividend_coverage_from':utc_string(min(covered_from,at)),'compute_greeks':False})
    return calibration,dict(basis='COMPLETED_NATIVE_STOCK_BAR',bar=bar.model_dump(mode='json'),
        underlying_at=utc_string(utc_datetime(bar.time)+timedelta(minutes=1)),option_quote_at=quote.as_of,
        source=history.source,underlying_feed='SIP_HISTORICAL' if sip else 'BROKER_NATIVE_HISTORY',
        observed_at=history.observed_at,overnight_bridge=covered_from>at)


async def trade_bar_calibration(service, query, leg, request):
    """Calibrate only a completed native trade bar against its own stock clock."""
    from types import SimpleNamespace
    from algo_trader_broker_sdk import dataclass_to_payload
    from algo_trader_broker_sdk.options import OptionHistoryRequest
    from ati_shared_sdk.common.options.market_reads import select_option_feed
    from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
    from ati_shared_sdk.common.options.errors import OptionDomainError
    from dataclasses import replace
    require(query.purpose=='RESEARCH','MODEL_IV_MISSING','Historical trade calibration is research only.')
    target=query.context
    now=utc_datetime(request.valuation_at)
    day=now.astimezone(ZoneInfo('America/New_York')).date()
    frozen=next(binding for binding in query.bindings if binding.leg_id==leg.leg_id)
    end=None
    lookback=timedelta(minutes=30)
    for days_ago in range(4):
        try:
            evidence=await service.calendar(OptionMarketCalendarQuery(context=target,legs=[leg],bindings=[frozen],
                trade_date=(day-timedelta(days=days_ago)).isoformat()))
        except OptionDomainError as error:
            # IB ContractDetails rolls its dated hours forward after midnight.
            # Its absent historical date is not an invalid economic contract.
            # Research may instead locate actual completed trades in a bounded
            # native history window. No past session hours are inferred, and
            # the current valuation/entry calendar remains independently checked.
            legacy_calendar_error = (error.code == 'BROKER_OPTIONS_CONTRACT_INVALID'
                and error.message == 'Requested date is absent or ambiguous in IB liquidHours')
            if target.broker == 'IBKR' and (error.code == 'OPTION_CALENDAR_DATE_UNAVAILABLE' or legacy_calendar_error):
                end=now.replace(second=0,microsecond=0)
                lookback=timedelta(hours=36)
                break
            raise
        row=evidence.calendar['sessions'][0]
        if row.get('is_trading_day') and row.get('session_open_at') and row.get('session_close_at') and not row.get('reason_codes'):
            candidate=min(now.replace(second=0,microsecond=0),utc_datetime(row['session_close_at']))
            if utc_datetime(row['session_open_at'])<candidate:
                end=candidate
                break
    require(end is not None and timedelta(0)<=now-end<=timedelta(hours=36),
        'MODEL_IV_MISSING','没有可用于研究估价的近期原生交易时段。')
    scope,caps,bindings=await service._qualified(query.market_query())
    native=next(binding for binding in bindings if binding.canonical_id==leg.contract.contract_id)
    async def load(history_query):
        pages,cursors=[],set()
        current=history_query
        for _ in range(3):
            page=await service.native_read(current,'option_history')
            pages.append(page)
            if page.complete and page.next_cursor is None:return pages
            require(page.next_cursor and page.next_cursor not in cursors,
                'MODEL_IV_MISSING','Native option history did not complete its bounded window.')
            cursors.add(page.next_cursor)
            current=replace(history_query,cursor=page.next_cursor)
        require(False,'MODEL_IV_MISSING','Native option history exceeded its bounded page count.')

    # The IB history reader serves at most one day per native request. For
    # latest-trade calibration, read that day first and only visit the older
    # part of the same lookback when the newer window has no eligible trade.
    start = end - lookback
    recent_start = max(start, end - timedelta(days=1))
    windows = [(recent_start, end)]
    if start < recent_start:
        windows.append((start, recent_start))
    cache = getattr(service, 'read_cache', None)
    history_pages = []
    bar = None
    for window_start, window_end in windows:
        history_query = OptionHistoryRequest(**dataclass_to_payload(scope), bindings=(native,),
            feed=select_option_feed(caps, history=True), purpose='RESEARCH', max_age_ms=30000,
            max_leg_skew_ms=2000, data_kind='BAR', time_from=utc_string(window_start),
            time_to=utc_string(window_end), adjustment='raw', cursor=None,
            limit=2400 if lookback > timedelta(minutes=30) else 60, timeframe='1Min')
        key = ('model-iv-trade-bars', digest(dataclass_to_payload(history_query)))
        pages = await (cache.read(key, lambda: load(history_query), ttl=60, valid=lambda _: True)
                       if cache is not None else load(history_query))
        history_pages.extend(pages)
        bars = (item for page in pages for item in page.bars if item.canonical_id == leg.contract.contract_id
                and item.volume > 0 and window_start <= utc_datetime(item.time)
                and utc_datetime(item.time) + timedelta(minutes=1) <= window_end and Decimal(item.close) > 0)
        bar = max(bars, key=lambda item: utc_datetime(item.time), default=None)
        if bar is not None:
            break
    require(bar is not None,'MODEL_IV_MISSING','所选合约近期没有带真实成交量的已完成原生分钟线，无法校准 IV。')
    at=utc_string(utc_datetime(bar.time)+timedelta(minutes=1))
    calibration,stock=await historical_calibration(service,target,request,SimpleNamespace(as_of=at))
    metadata=dict(basis='NATIVE_COMPLETED_TRADE_BAR',contract_id=leg.contract.contract_id,provider=target.broker,
        option_bar=dataclass_to_payload(bar),option_observed_at=at,option_history_source=history_pages[-1].source,
        option_history_hash=digest([dataclass_to_payload(history) for history in history_pages]),underlying_calibration=stock,
        calibration_request=calibration.model_dump(mode='json'))
    return calibration,bar.close,at,metadata
