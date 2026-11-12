import asyncio
from datetime import datetime,timedelta,timezone
import hashlib
import httpx
from ati_shared_sdk.common.http_security import verify_token
from src.copilot_service.context import NativeContextClient
from src.copilot_service.generation import canonical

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
