"""Underlying stock charts on the existing, guarded adapter connection."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
import logging
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from pydantic import ValidationError
from algo_trader_broker_sdk import BrokerContractError, BrokerError, dataclass_to_payload
from ati_shared_sdk.common.options.canonical import strict_json_loads, utc_datetime, utc_string, decimal_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.underlying_market import (UnderlyingHistoryQuery, UnderlyingHistoryPage,
    UnderlyingSubscription, UnderlyingLease, UnderlyingControl, UnderlyingQuote, UnderlyingScope, UnderlyingSnapshot)
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery, complete_reference

from .options_routes import _authorize
from .options_stream_routes import _manager

router = APIRouter(prefix='/broker/options/v1/underlying', tags=['broker-options'])
MARKET = frozenset({'market'})
HISTORY_BAR_SIZES = {
    '1Min': '1 min',
    '5Min': '5 mins',
    '15Min': '15 mins',
    '30Min': '30 mins',
    '1Hour': '1 hour',
    '1Day': '1 day',
}
log = logging.getLogger(__name__)


async def parse(request, model):
    require(not request.query_params, 'UNDERLYING_REQUEST_INVALID', 'Use the typed scoped body.')
    try:
        return model.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError('UNDERLYING_REQUEST_INVALID', 'A complete scoped underlying request is required.') from exc


def price(value):
    if value is None: return None
    # Legacy stock DTOs carry floats. Preserve their reported value for display;
    # they never become option execution prices, cash or admission evidence.
    require(not isinstance(value, bool), 'UNDERLYING_DATA_INVALID', 'Invalid native stock value.')
    parsed = Decimal(str(value))
    require(parsed.is_finite(), 'UNDERLYING_DATA_INVALID', 'Native stock value must be finite.')
    return decimal_string(parsed) if parsed >= 0 else None


def contract(symbol):
    return dict(symbol=symbol, secType='STK', currency='USD', exchange='SMART')


async def checked(runtime, query, active, nonce):
    current, _ = await runtime.guard(market_scope(query.context))
    require(current is active and runtime._nonce == nonce, 'EXECUTION_TARGET_CHANGED', 'Underlying chart connection changed.')

def stock_reference_floor(now):
    import exchange_calendars

    calendar = exchange_calendars.get_calendar('XNYS')
    day = now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    session = calendar.date_to_session(day,direction='previous')
    if now < calendar.session_open(session):
        session = calendar.previous_session(session)
    return min(now, calendar.session_close(session).to_pydatetime()) - timedelta(minutes=15)

def latest_historical_stock_book(query, rows, now):
    best = None
    for row in rows:
        # Adapters can supply these observations as native objects or their
        # wire representation. Require the actual BID_ASK fields and clock.
        at = row.get('time') if isinstance(row,dict) else getattr(row,'time',None)
        data = dataclass_to_payload(row)
        if not isinstance(data,dict) or not {'time','bid_price','ask_price','bid_size','ask_size'} <= data.keys():
            continue
        try:
            if isinstance(at,str):
                at = datetime.fromisoformat(at.replace('Z','+00:00'))
            if (not isinstance(at,datetime) or at.tzinfo is None or at.utcoffset() is None or at > now
                    or best is not None and at <= utc_datetime(best.as_of)):
                continue
            quote = UnderlyingSnapshot(context=query.context,underlying=query.underlying,
                bid=price(data['bid_price']),ask=price(data['ask_price']),last=None,
                bid_size=price(data['bid_size']),ask_size=price(data['ask_size']),as_of=utc_string(at),
                observed_at=utc_string(now),feed='IBKR_HISTORICAL_BID_ASK',
                price_quality='FROZEN',quote_time_basis='PROVIDER_QUOTE',source='IBKR:native_stock_market')
            if complete_reference(quote):
                best = quote
        except (ValueError, OptionDomainError):
            continue
    return best


@router.post('/snapshot')
async def snapshot(request: Request):
    runtime = _authorize(request, MARKET)
    query = await parse(request, UnderlyingScope)
    active, _ = await runtime.guard(market_scope(query.context))
    nonce = runtime._nonce
    try:
        native = await asyncio.wait_for(active.request_market_snapshot(contract(query.underlying), snapshot_timeout=8), timeout=10)
    except TimeoutError as exc:
        raise OptionDomainError('UNDERLYING_QUOTE_MISSING', 'Native underlying snapshot timed out.', status=502) from exc
    await checked(runtime, query, active, nonce)
    require(isinstance(native,dict), 'UNDERLYING_QUOTE_MISSING', 'Native underlying snapshot is empty.')
    require(native.get('symbol') == query.underlying, 'UNDERLYING_DATA_INVALID', 'Native snapshot has another underlying.')
    quote_at = native.get('quoteTimestamp') or native.get('timestamp')
    require(quote_at is not None, 'UNDERLYING_QUOTE_MISSING', 'Native snapshot has no source timestamp.')
    if isinstance(quote_at, str):
        try: quote_at = datetime.fromisoformat(quote_at.replace('Z','+00:00'))
        except ValueError as exc:
            raise OptionDomainError('UNDERLYING_DATA_INVALID', 'Native quote timestamp is invalid.') from exc
    require(isinstance(quote_at,datetime) and quote_at.tzinfo is not None,
        'UNDERLYING_DATA_INVALID', 'Native quote timestamp must have a timezone.')
    quote_at = utc_string(quote_at)
    try:
        result = UnderlyingSnapshot(context=query.context, underlying=query.underlying,
            bid=price(native.get('bid')), ask=price(native.get('ask')), last=price(native.get('last')),
            bid_size=price(native.get('bidSize')), ask_size=price(native.get('askSize')),
            as_of=quote_at, observed_at=utc_string(datetime.now(timezone.utc)),
            feed=str(native.get('dataFeed') or 'UNKNOWN'), price_quality=native.get('dataQuality') or 'UNKNOWN',
            quote_time_basis='PROVIDER_QUOTE' if native.get('quoteTimestamp') else 'PROVIDER_SNAPSHOT',
            source=query.context.broker+':native_stock_market')
    except ValidationError as exc:
        raise OptionDomainError('UNDERLYING_DATA_INVALID', 'Native underlying snapshot violates its time or price contract.', status=502) from exc

    store = getattr(request.app.state, 'underlying_reference_store', None)
    if store is not None:
        try:
            await store.retain(result)
        except Exception:
            # Persistence failure must not hide a valid native current quote.
            log.warning('Complete underlying reference could not be retained; source clocks were not modified.')
    return result.model_dump(mode='json')


@router.post('/research-reference')
async def research_reference(request: Request):
    runtime = _authorize(request, MARKET)
    query = await parse(request, UnderlyingResearchQuery)
    active, _ = await runtime.guard(market_scope(query.context))
    nonce = runtime._nonce
    store = getattr(request.app.state, 'underlying_reference_store', None)
    require(store is not None, 'UNDERLYING_REFERENCE_UNAVAILABLE', 'Retained stock research storage is unavailable.')

    async def native_history():
        require(query.context.broker == 'IBKR', 'UNDERLYING_QUOTE_MISSING',
            'No retained paired stock BBO; this adapter has no supported historical BID_ASK reference path.')
        now = datetime.now(timezone.utc)
        try:
            rows = await active.get_historical_ticks(contract(query.underlying), end_datetime=now,
                number_of_ticks=1000, what_to_show='BID_ASK', use_rth=False, ignore_size=False)
        except BrokerError as exc:
            raise OptionDomainError('UNDERLYING_QUOTE_MISSING', 'Native historical stock BID_ASK is unavailable.', status=502) from exc
        await checked(runtime, query, active, nonce)
        return latest_historical_stock_book(query, rows, now)

    floor = await asyncio.to_thread(stock_reference_floor, datetime.now(timezone.utc)) if query.context.broker == 'IBKR' else None
    result = await store.read(query, native_history, minimum_source_at=floor)
    await checked(runtime, query, active, nonce)
    return result.model_dump(mode='json')



@router.post('/history')
async def history(request: Request):
    runtime = _authorize(request, MARKET)
    query = await parse(request, UnderlyingHistoryQuery)
    active, _ = await runtime.guard(market_scope(query.context))
    nonce = runtime._nonce
    start, end = utc_datetime(query.time_from), utc_datetime(query.time_to)
    duration = f'{math.ceil((end-start).total_seconds()/86400)} D' if end-start>timedelta(days=1) else f'{math.ceil((end-start).total_seconds())} S'
    bars = await active.get_historical_data(contract(query.underlying), end_datetime=end,
        duration=duration, bar_size=HISTORY_BAR_SIZES[query.timeframe],
        what_to_show='TRADES', use_rth=False)
    await checked(runtime, query, active, nonce)
    values = {}
    for bar in bars:
        require(bar.time.tzinfo is not None, 'UNDERLYING_DATA_INVALID', 'Native stock bar time must be timezone-aware.')
        if not start <= bar.time < end: continue
        value = dict(time=utc_string(bar.time), **{name:price(getattr(bar, name)) for name in ('open','high','low','close','volume')})
        require(all(value[name] is not None for name in ('open','high','low','close')),
                'UNDERLYING_DATA_INVALID', 'Native stock OHLC must be present and nonnegative.')
        require(value['time'] not in values or values[value['time']] == value,
                'UNDERLYING_DATA_INVALID', 'Native stock history has conflicting bars.')
        values[value['time']] = value
    return UnderlyingHistoryPage(**query.model_dump(), bars=sorted(values.values(), key=lambda bar:utc_datetime(bar['time'])),
        source=query.context.broker+':native_stock_market', observed_at=utc_string(datetime.now(timezone.utc)),
        coverage='PARTIAL' if values else 'UNAVAILABLE').model_dump(mode='json')


@router.post('/chain-reference-history')
async def chain_reference_history(request: Request):
    """Old Alpaca SIP bars for research calibration, without live-feed changes."""
    runtime=_authorize(request,MARKET)
    query=await parse(request,UnderlyingHistoryQuery)
    active,_=await runtime.guard(market_scope(query.context))
    nonce=runtime._nonce
    start,end=utc_datetime(query.time_from),utc_datetime(query.time_to)
    require(query.context.broker=='ALPACA' and active.manifest().provider_id=='ALPACA'
        and query.timeframe=='1Min' and end-start<=timedelta(minutes=3)
        and datetime.now(timezone.utc)-end>=timedelta(minutes=16),
        'UNDERLYING_WINDOW_INVALID','Historical SIP research requires an older bounded Alpaca window.')
    configured=getattr(request.app.state,'option_reference_collector',None)
    require(configured is not None,'REFERENCE_SOURCE_UNCONFIGURED','Native reference transport is unavailable.')
    collector=configured.for_adapter(active)
    async with collector.client_factory(timeout=8,follow_redirects=False,trust_env=False) as client:
        source=await collector._cached(client,[query.context.profile_id,account_key(query.context)],
            'CHAIN_STOCK_BARS','https://data.alpaca.markets/v2/stocks/'+query.underlying+'/bars',
            dict(start=query.time_from,end=query.time_to,timeframe='1Min',feed='sip',adjustment='raw',limit=100,sort='asc'),3600)
    await checked(runtime,query,active,nonce)
    body=source['payload'][0]
    require(isinstance(body,dict) and body.get('symbol',query.underlying)==query.underlying
        and isinstance(body.get('bars'),list),'UNDERLYING_DATA_INVALID','Invalid native SIP bar response.')
    bars=[]
    for bar in body['bars']:
        at=utc_datetime(bar['t'])
        if start<=at<end:
            bars.append(dict(time=utc_string(at),**{field:price(bar[k]) for field,k in
                zip(('open','high','low','close','volume'),'ohlcv',strict=True)}))
    return UnderlyingHistoryPage(**query.model_dump(),bars=bars,
        source=query.context.broker+':native_stock_market',observed_at=source['received_at'],
        coverage='PARTIAL' if bars else 'UNAVAILABLE').model_dump(mode='json')


@router.post('/subscriptions', status_code=201)
async def subscribe(request: Request):
    runtime = _authorize(request, MARKET)
    query = await parse(request, UnderlyingSubscription)
    active, _ = await runtime.guard(market_scope(query.context))
    nonce, manager = runtime._nonce, _manager(request)
    async def iterate():
        source, pending = None, None
        try:
            source = await active.stream_real_time_price(contract(query.underlying), snapshot=False)
            while True:
                await checked(runtime, query, active, nonce)
                if pending is None: pending = asyncio.create_task(anext(source))
                done, _ = await asyncio.wait({pending}, timeout=1)
                if not done: continue
                try:
                    native = pending.result()
                except StopAsyncIteration:
                    raise BrokerContractError('Native underlying stream ended; restart to refresh.') from None
                pending = None
                await checked(runtime, query, active, nonce)
                require(native.symbol == query.underlying, 'UNDERLYING_DATA_INVALID', 'Native quote has another underlying.')
                quote = UnderlyingQuote(context=query.context, underlying=query.underlying,
                    bid=price(native.bid), ask=price(native.ask), last=price(native.last),
                    as_of=utc_string(native.timestamp), observed_at=utc_string(datetime.now(timezone.utc)),
                    source=query.context.broker+':native_stock_market')
                yield quote.model_dump(mode='json')
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            if source is not None: await source.aclose()
    handle = await manager.start_stream('option_underlying_quotes', iterate(), owner_id=query.owner_id,
        heartbeat_timeout_seconds=query.lease_seconds, require_owner_activation=True,
        metadata=dict(kind='option_underlying_quotes', request=query))
    return UnderlyingLease(**query.model_dump(), subscription_id=handle.stream_id, stream_ref=handle.channel,
        expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=query.lease_seconds))).model_dump(mode='json')


async def control(request, subscription_id, *, stop):
    runtime = _authorize(request, MARKET)
    query = await parse(request, UnderlyingControl)
    manager = _manager(request)
    metadata = manager.stream_metadata(subscription_id)
    expected = metadata['request'] if metadata is not None and metadata.get('kind') == 'option_underlying_quotes' else None
    require(query.subscription_id == subscription_id and expected is not None
        and (query.context, query.underlying, query.owner_id) == (expected.context, expected.underlying, expected.owner_id),
        'UNDERLYING_STREAM_OWNER_INVALID', 'Underlying quote lease owner or scope changed.')
    if stop: return dict(stopped=await manager.stop_stream(subscription_id))
    await runtime.guard(market_scope(query.context))
    require(manager.heartbeat(subscription_id, query.owner_id), 'UNDERLYING_LEASE_LOST', 'Underlying quote lease ended.')
    return dict(accepted=True, subscription_id=subscription_id)


@router.post('/subscriptions/{subscription_id}/heartbeat')
async def heartbeat(request: Request, subscription_id: str):
    return await control(request, subscription_id, stop=False)


@router.post('/subscriptions/{subscription_id}/stop')
async def stop(request: Request, subscription_id: str):
    return await control(request, subscription_id, stop=True)
