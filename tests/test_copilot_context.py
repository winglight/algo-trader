import asyncio
import pytest
from datetime import datetime,timedelta,timezone
import hashlib
import json
import httpx
from email.utils import format_datetime
from xml.sax.saxutils import escape
from ati_shared_sdk.common.http_security import verify_token
from src.copilot_service.chat import answer_chat
from src.copilot_service.chart_live import project_current_bar
from src.copilot_service.context import NativeContextClient
from src.copilot_service.generation import canonical
from src.copilot_service.market_research import ExternalNewsClient

NOW=datetime(2026,11,12,16,tzinfo=timezone.utc)


def test_native_context_preserves_clocks_filters_open_bars_and_never_uses_mcp(monkeypatch):
    monkeypatch.setenv('ATI_MCP_ENABLED','false')
    requests=[]
    def native(request):
        requests.append(request)
        claims=verify_token(request.headers['authorization'].removeprefix('Bearer '),'fixture-secret')
        assert claims['sub']=='owner' and claims['roles']==['reader']
        assert 'x-ati-cloud-authorization' not in request.headers
        if request.url.path=='/orders/7':return httpx.Response(200,json={'order':{'id':7,'symbol':'QQQ','status':'FILLED','raw_payload':{'api_key':'SYNTHETIC_SECRET_MARKER'}}})
        if request.url.path=='/market/price/latest':return httpx.Response(200,json={'price':100,'timestamp':(NOW-timedelta(minutes=10)).isoformat(),'observed_at':(NOW-timedelta(minutes=9)).isoformat()})
        if request.url.path=='/market/historical':
            assert request.url.params['schedule_backfill']=='false'
            return httpx.Response(200,json={'symbol':'QQQ','timeframe':'5m','count':3,'items':[{'timestamp':(NOW-timedelta(minutes=10)).isoformat(),'close':99},{'timestamp':(NOW-timedelta(minutes=3)).isoformat(),'close':100},{'timestamp':(NOW+timedelta(minutes=1)).isoformat(),'close':101}]})
        if request.url.path=='/market/indicators/snapshot':return httpx.Response(503)
        return httpx.Response(200,json={'scope':'market','items':[{'article_id':'synthetic-old','title':'Untrusted headline text','source':'synthetic-test-only','published_at':(NOW-timedelta(hours=1)).isoformat()},{'article_id':'synthetic-future','title':'Future test item','published_at':(NOW+timedelta(days=1)).isoformat()}]})
    async def resolve():return 'http://core'
    client=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native),clock=lambda:NOW)
    packet=asyncio.run(client.capture({'domain':'orders','objectType':'order','objectId':7,'instrument':'QQQ','timeframe':'5m'},username='owner',roles=['reader']))
    assert len(requests)==6
    assert 'SYNTHETIC_SECRET_MARKER' not in canonical(packet)
    parts={part['kind']:part for part in packet['parts']}
    assert parts['market.price']['data']['timestamp']==(NOW-timedelta(minutes=10)).isoformat()
    assert parts['market.price']['data']['sourceAgeSeconds']==600
    assert parts['market.bars']['data']['count']==1 and parts['market.bars']['data']['nativeCount']==3
    assert parts['market.news']['data']['scope']=='market' and len(parts['market.news']['data']['items'])==1
    assert {'MARKET_INDICATORS_UNAVAILABLE','FUTURE_NEWS_EXCLUDED','BAR_LOOKBACK_PARTIAL'}<=set(packet['missingInputs'])
    assert packet['executionAuthority'] is False and packet['atomicSnapshot'] is False
    assert packet['contextHash']==hashlib.sha256(canonical({key:value for key,value in packet.items() if key!='contextHash'}).encode()).hexdigest()
    assert all(part['payloadHash']==hashlib.sha256(canonical(part['data']).encode()).hexdigest() for part in packet['parts'])


def test_absent_asset_and_forged_object_identity_do_not_create_context_facts():
    calls=[]
    def native(request):calls.append(request);return httpx.Response(200,json={'order':{'id':99,'symbol':'OTHER'}})
    async def resolve():return 'http://core'
    client=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native),clock=lambda:NOW)
    empty=asyncio.run(client.capture({'domain':'trading'},username='owner',roles=[]))
    assert not calls and empty['missingInputs']==['ASSET_REFERENCE_REQUIRED']
    mismatched=asyncio.run(client.capture({'domain':'orders','objectType':'order','objectId':7},username='owner',roles=[]))
    assert not mismatched['parts']
    assert {'OBJECT_IDENTITY_MISMATCH','ASSET_REFERENCE_REQUIRED'}==set(mismatched['missingInputs'])


@pytest.mark.parametrize(('contract_id', 'expected_gap'), [(42, None), (77, 'MARKET_PRICE_CONTRACT_MISMATCH')])
def test_automation_freezes_exact_subscription_price_without_snapshot_fallback(contract_id, expected_gap):
    prices = []

    def native(request):
        if request.url.path == '/market/price/latest':
            prices.append(dict(request.url.params))
            return httpx.Response(200, json=dict(
                subscription_id='MNQ', symbol='MNQ', contract_id=contract_id, local_symbol='MNQZ6',
                price=26103.75, price_source='bar_close_5s', timestamp=(NOW-timedelta(seconds=2)).isoformat(),
            ))
        return httpx.Response(503)

    async def resolve():
        return 'http://core'

    client = NativeContextClient(resolve, 'fixture-secret', transport=httpx.MockTransport(native), clock=lambda: NOW)
    packet = asyncio.run(client.capture({'domain':'chart', 'instrument':'MNQ', 'timeframe':'5m'},
                                        username='owner', roles=[], price_subscription=('MNQ', 42, 'MNQZ6')))
    assert prices == [{'subscription_id':'MNQ', 'snapshot':'false', 'include_identity':'true'}]
    quote = next((part['data'] for part in packet['parts'] if part['kind']=='market.price'), None)
    if expected_gap:
        assert quote is None and expected_gap in packet['missingInputs']
    else:
        assert quote['price'] == 26103.75 and quote['sourceAgeSeconds'] == 2
        assert quote['price_source'] == 'bar_close_5s'


def test_options_valuation_uses_native_leg_references_without_price_or_account_overrides():
    import json
    legs=[{'leg_id':'fixture-leg','contract':{'underlying':'QQQ','expiration':'2026-11-13','right':'CALL','strike':'500'},'side':'BUY','ratio':1}]
    def native(request):
        if request.url.path=='/options-api/v1/research/valuation':
            assert request.method=='POST' and json.loads(request.content)=={'legs':legs}
            return httpx.Response(200,json={'rows':[{'source':'native-model','quote_at':None,'underlying_at':NOW.isoformat(),'theoretical_premium':'1.25'}]})
        return httpx.Response(503)
    async def resolve():return 'http://core'
    client=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native),clock=lambda:NOW)
    packet=asyncio.run(client.capture({'domain':'options.chain','objectType':'options_selection','instrument':'QQQ','legsJson':json.dumps(legs)},username='owner',roles=[]))
    valuation=next(part for part in packet['parts'] if part['kind']=='options.valuation')
    assert valuation['data']['rows'][0]['quote_at'] is None
    assert 'MARKET_PRICE_UNAVAILABLE' in packet['missingInputs']
    assert packet['executionAuthority'] is False


def test_large_indicator_series_retains_native_recent_closed_values_instead_of_discarding_snapshot():
    original_points=[dict(time=int((NOW-timedelta(minutes=5*(600-index))).timestamp()),value=100+index/7) for index in range(600)]
    original_points += [dict(time=int(NOW.timestamp()),value=9999),dict(time=int((NOW+timedelta(minutes=5)).timestamp()),value=99999)]
    snapshot=dict(schemaVersion='market_indicator_series.v1',symbol='QQQ',timeframe='bar_5m',revision=42,
                  asOf=(NOW-timedelta(minutes=2)).isoformat(),series=[
                      dict(id='ema3',title='EMA 3',points=original_points),
                      dict(id='rsi14',title='RSI 14',points=original_points),
                      dict(id='cvd',title='CVD (DOM)',method='dom_ofi_cumulative',resetPolicy='cme_trading_session',points=[])])
    assert len(canonical(snapshot).encode())>16000
    def native(request):
        return httpx.Response(200,json=snapshot) if request.url.path=='/market/indicators/snapshot' else httpx.Response(503)
    async def resolve():return 'http://core'
    client=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native),clock=lambda:NOW)
    packet=asyncio.run(client.capture({'domain':'chart','instrument':'QQQ','timeframe':'5m'},username='owner',roles=[]))
    part=next(part for part in packet['parts'] if part['kind']=='market.indicators')
    data=part['data']
    assert 'MARKET_INDICATORS_TOO_LARGE' not in packet['missingInputs']
    assert data['asOf']==snapshot['asOf'] and data['revision']==42
    assert data['series'][0]['points']==original_points[576:600]
    assert data['series'][0]['nativePointCount']==602 and data['series'][0]['closedPointCount']==600
    assert data['series'][0]['retainedPointCount']==24
    assert data['series'][2]['points']==[] and data['series'][2]['resetPolicy']=='cme_trading_session'
    assert len(canonical(data).encode())<16000
    assert part['payloadHash']==hashlib.sha256(canonical(data).encode()).hexdigest()
    assert part['id'] in packet['evidenceRefs']
    assert snapshot['series'][0]['points']==original_points,'Native source must remain unchanged'


def test_invalid_indicator_payload_is_reported_without_blocking_other_sources():
    def native(request):
        if request.url.path=='/market/indicators/snapshot':return httpx.Response(200,json={'series':None})
        if request.url.path=='/market/price/latest':return httpx.Response(200,json={'price':100,'timestamp':NOW.isoformat()})
        return httpx.Response(503)
    async def resolve():return 'http://core'
    client=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native),clock=lambda:NOW)
    packet=asyncio.run(client.capture({'domain':'chart','instrument':'QQQ','timeframe':'5m'},username='owner',roles=[]))
    assert 'INDICATORS_PAYLOAD_INVALID' in packet['missingInputs']
    assert [part['kind'] for part in packet['parts']]==['market.price']


def test_mnq_recap_searches_public_news_and_reads_higher_bars_from_minute_chart():
    # Nov 20 in Shanghai, after the Nov 19 US close and during the next Globex session.
    now=datetime(2026,11,20,0,25,tzinfo=timezone.utc)
    market_calls=[]
    news_calls=[]
    scope={'domain':'chart','instrument':'MNQ','timeframe':'5m'}

    def native(request):
        if request.url.path=='/market/historical':
            frame=request.url.params['timeframe']
            market_calls.append(frame)
            if frame == '5m':
                assert request.url.params['schedule_backfill'] == 'false'
                assert 'wait_for_backfill' not in request.url.params
            else:
                assert 'schedule_backfill' not in request.url.params
                assert request.url.params['wait_for_backfill'] == 'true'
                assert request.extensions['timeout']['read'] > 120
            return httpx.Response(200,json={'items':[
                {'timestamp':'2026-11-19T04:00:00+00:00','end':'2026-11-19T22:00:00+00:00','is_closed':True,'close':101},
                {'timestamp':'2026-11-20T00:00:00+00:00','is_closed':False,'close':999},
            ]})
        if request.url.path=='/market/indicators/snapshot':
            return httpx.Response(200,json={'series':[]})
        return httpx.Response(200,json={'items':[]})

    def rss(request):
        news_calls.append(str(request.url.params['q']))
        assert request.url.host=='news.google.com' and 'authorization' not in request.headers
        assert 'username-marker' not in str(request.url) and '为什么' not in str(request.url)
        if 'Fed' in request.url.params['q']:
            return httpx.Response(503)
        entries=[('Event',now-timedelta(hours=6),'https://news.google.com/rss/articles/abc1?x=2&y=3'),
                 ('Late',now+timedelta(hours=1),'https://news.google.com/rss/articles/abc2'),
                 ('Old',now-timedelta(days=7),'https://news.google.com/rss/articles/abc3'),
                 ('Bad link',now,'https://other.example/articles/abc4')]
        items=''.join(f'<item><title>{title}</title><pubDate>{format_datetime(stamp)}</pubDate>'
                      f'<source>Publisher</source><link>{escape(url)}</link></item>' for title,stamp,url in entries)
        return httpx.Response(200,text='<rss><channel>'+items+'</channel></rss>')

    async def resolve():return 'http://core'
    client=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native),
                               news=ExternalNewsClient(transport=httpx.MockTransport(rss)),clock=lambda:now)
    packet=asyncio.run(client.capture(scope,question='分析昨天MNQ为什么大跌？',username='username-marker',roles=[]))
    parts={part['kind']:part['data'] for part in packet['parts']}
    assert packet['scope']==scope
    assert set(market_calls)=={'5m','4h','1d','1w'} and len(market_calls)==4
    assert len(news_calls)==3 and all('Nasdaq' in query for query in news_calls)
    assert parts['market.research_window']['date']=='2026-11-19'
    assert parts['market.bars.1d']['timeframe']=='1d' and parts['market.bars.1d']['count']==1
    assert parts['market.bars.1d']['items'][0]['close']==101
    assert parts['market.bars.4h']['count'] == parts['market.bars.1w']['count'] == 1
    articles=parts['market.external_news']['items']
    assert [(item['citation'],item['title']) for item in articles]==[('news_a','Event')]
    assert 'MARKET_EXTERNAL_NEWS_PARTIAL' in packet['missingInputs']
    assert not any(code.startswith(('MARKET_BARS_4H_', 'MARKET_BARS_1W_')) for code in packet['missingInputs'])


def test_daily_data_question_requests_daily_bars_without_a_chart_or_unneeded_news():
    calls=[]
    def native(request):
        calls.append(request)
        return httpx.Response(200,json={'items':[],'series':[]})
    def unexpected_news(request):
        raise AssertionError('A daily close lookup does not require public headlines')
    async def resolve():return 'http://core'
    client=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native),
                               news=ExternalNewsClient(transport=httpx.MockTransport(unexpected_news)),clock=lambda:NOW)
    packet=asyncio.run(client.capture({'domain':'trading'},question='MNQ昨天收盘价是多少？',username='user',roles=[]))
    assert packet['scope']['instrument']=='MNQ'
    assert 'TIMEFRAME_REQUIRED' not in packet['missingInputs']
    assert {req.url.params['timeframe'] for req in calls if req.url.path=='/market/historical'}=={'1d','4h','1w'}
    assert 'MARKET_BARS_1D_EMPTY' in packet['missingInputs']


def test_intraday_move_question_searches_public_market_and_company_news():
    calls = []

    def rss(request):
        calls.append(request.url.params['q'])
        event = format_datetime(NOW - timedelta(minutes=10))
        previous_day = format_datetime(NOW - timedelta(days=1))
        rows = ''.join(f'<item><title>{title}</title><pubDate>{at}</pubDate><source>Newsroom</source>'
                       f'<link>https://news.google.com/rss/articles/{key}</link></item>'
                       for title, at, key in [('Company announcement', event, 'event'),
                                              ('Old report', previous_day, 'old')])
        return httpx.Response(200, text=f'<rss><channel>{rows}</channel></rss>')

    async def resolve():
        return 'http://core'

    client = NativeContextClient(resolve, 'fixture-secret',
                                 transport=httpx.MockTransport(lambda request: httpx.Response(503)),
                                 news=ExternalNewsClient(transport=httpx.MockTransport(rss)), clock=lambda: NOW)
    scope = dict(domain='chart', instrument='MNQ', timeframe='5m')
    snapshot = asyncio.run(client.capture(scope, username='owner', roles=[], question='为什么刚才突然涨了800点？'))
    assert len(calls) == 3 and any('Nvidia' in query and 'announces' in query for query in calls)
    parts = {part['kind']: part['data'] for part in snapshot['parts']}
    assert parts['market.research_window']['start_time'] == (NOW-timedelta(hours=4)).isoformat()
    assert [item['title'] for item in parts['market.external_news']['items']] == ['Company announcement']


@pytest.mark.parametrize('higher, forming_source', [
    ('1h', '/market/bar/latest'), ('1d', '/market/bar/latest'), ('1h', '/market/historical'), ('1h', None),
])
def test_chart_chat_uses_completed_bars_for_trend_and_levels_on_two_timeframes(higher, forming_source):
    frames = {'5m': (5, [100, 104, 102, 106, 104, 108, 106, 110, 108, 112, 110, 111]),
              higher: (60 if higher == '1h' else 1440, list(range(200, 188, -1)))}
    historical_calls = []

    def native(request):
        if request.url.path == '/market/bar/latest':
            assert request.url.params['force_refresh'] == 'false'
            assert request.url.params['timeframe'] == '5m'
            if forming_source != request.url.path:
                return httpx.Response(404)
            return httpx.Response(200, json=dict(status='ok', symbol='MNQ', timestamp=NOW.isoformat(),
                                               open=111, high=114, low=110, close=113, volume=1234))
        if request.url.path == '/market/price/latest':
            return httpx.Response(200, json=dict(price=113.25, price_source='last',
                                               timestamp=(NOW-timedelta(seconds=2)).isoformat()))
        if request.url.path == '/market/historical':
            frame = request.url.params['timeframe']
            historical_calls.append(frame)
            assert request.url.params['schedule_backfill'] == 'false'
            if frame not in frames:
                return httpx.Response(503)
            minutes, closes = frames[frame]
            interval = timedelta(minutes=minutes)
            bars = [dict(timestamp=(NOW - interval * (len(closes) - index)).isoformat(),
                         low=close - 1, high=close + 1, close=close)
                    for index, close in enumerate(closes)]
            if frame == '5m' and forming_source == request.url.path:
                bars.append(dict(timestamp=NOW.isoformat(), is_closed=False, open=111, low=110,
                                 high=114, close=113, volume=1234))
            else:
                bars.append(dict(timestamp=NOW.isoformat(), end=(NOW + interval).isoformat(), is_closed=True,
                                 open=999, low=998, high=1000, close=999))
            return httpx.Response(200, json=dict(symbol='MNQ', timeframe='bar_' + frame, items=bars, count=len(bars)))
        return httpx.Response(503)

    async def resolve():
        return 'http://core'

    async def complete(**kwargs):
        prompt = json.loads(kwargs['prompt'])
        assert 'Upward bias' in prompt['chartStructure']['answer']
        assert 'Downward bias' in prompt['chartStructure']['answer']
        assert 'holdRationale' not in kwargs['response_schema']['properties']
        by_kind = {part['kind']: part['data'] for part in prompt['evidenceSnapshot']['parts']}
        if forming_source:
            current = next(part for part in prompt['evidenceSnapshot']['parts'] if part['kind'] == 'market.current_bar')
            assert current['nativePath'] == forming_source
            assert current['data']['volume'] == 1234 and current['data']['is_closed'] is False
        else:
            assert 'market.current_bar' not in by_kind
        return dict(answer='Unverified model interpretation', recommendation='HOLD')

    async def run():
        user = 'Analyze the current chart.'
        client = NativeContextClient(resolve, 'fixture-secret', transport=httpx.MockTransport(native), clock=lambda: NOW)
        context = await client.capture(dict(domain='chart', instrument='MNQ', timeframe='5m'),
                                       question=user, username='user', roles=[])
        result = await answer_chat(complete, request_id='chart', user=user, messages=[], constraints={}, context=context)
        return result, context

    result, context = asyncio.run(run())
    assert set(historical_calls) == {'5m', '1h', '1d'} and len(historical_calls) == 3
    assert result['recommendation'] == 'HOLD' and result['tradePlans'] == []
    assert '**5m** Latest completed close 111.00. Upward bias' in result['answer']
    assert 'Support to watch at 107.00. Resistance to watch at 113.00.' in result['answer']
    assert f'**{higher}** Latest completed close 189.00. Downward bias' in result['answer']
    if forming_source:
        assert 'Forming bar Open 111.00, High 114.00, Low 110.00, Last in bar 113.00, Volume so far 1234.00' in result['answer']
        assert 'Price is above the bar open' in result['answer']
        assert 'MARKET_CURRENT_BAR_UNAVAILABLE' not in context['missingInputs']
    else:
        assert 'The forming bar is unavailable.' in result['answer']
    assert 'Latest price at capture 113.25' in result['answer']
    assert '999' not in result['answer']
    parts = {part['kind']: part['id'] for part in context['parts']}
    facts = {fact['id']: fact['sources'][0] for fact in result['facts']}
    assert facts['support'] == dict(evidenceRef=parts['market.bars'], pointer='/items/8/low')
    assert facts['resistance'] == dict(evidenceRef=parts['market.bars'], pointer='/items/9/high')
    assert facts['higher_close'] == dict(evidenceRef=parts['market.bars.' + higher], pointer='/items/11/close')
    assert facts['latest_price'] == dict(evidenceRef=parts['market.price'], pointer='/price')


def test_closed_future_or_wrong_timeframe_bar_is_not_reported_as_forming():
    base = dict(status='ok', symbol='MNQ', timestamp=NOW.isoformat(),
                open=111, high=114, low=110, close=113)
    assert 'volume' not in project_current_bar(base, 'MNQ', '5m', NOW)
    for update in (dict(is_closed=True), dict(timeframe='1h'), dict(symbol='NQ'),
                   dict(timestamp=(NOW-timedelta(minutes=5)).isoformat()),
                   dict(timestamp=(NOW+timedelta(minutes=1)).isoformat())):
        assert project_current_bar(dict(base, **update), 'MNQ', '5m', NOW) is None
