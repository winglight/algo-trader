"""Bounded evidence from existing native Market Data and owned order APIs.

The model never supplies evidence or chooses a URL/account. Source clocks remain
inside the original native payload; capturedAt is retrieval time only. Missing,
partial, future-dated or unavailable data never becomes an approval to trade.
"""
import asyncio
from datetime import datetime,timedelta,timezone
import hashlib
import math
import re
from urllib.parse import quote
import httpx
from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds
from .generation import canonical


def parse_time(value):
    if not isinstance(value,str):return None
    try:
        result=datetime.fromisoformat(value.replace('Z','+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo is not None else None
    except ValueError:
        return None


def project_indicators(value, *, now, interval):
    """Retain native indicator values and clocks without copying full chart series."""
    series = value.get('series')
    if not isinstance(series, list):
        raise ValueError('INDICATORS_PAYLOAD_INVALID')
    projected = []
    for item in series[:8]:
        if not isinstance(item, dict) or not isinstance(item.get('points'), list):
            raise ValueError('INDICATORS_PAYLOAD_INVALID')
        closed = []
        for point in item['points']:
            if not isinstance(point, dict):
                continue
            stamp = point.get('time')
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
                continue
            if stamp + interval <= now.timestamp():
                closed.append({key: point[key] for key in ('time', 'value') if key in point})
        closed.sort(key=lambda point: point['time'])
        projected.append({key: item[key] for key in ('id', 'title', 'method', 'resetPolicy') if key in item} |
                         dict(points=closed[-24:], nativePointCount=len(item['points']),
                              closedPointCount=len(closed), retainedPointCount=len(closed[-24:])))
    return {key: value[key] for key in ('schemaVersion', 'symbol', 'timeframe', 'revision', 'asOf') if key in value} | dict(
        series=projected, nativeSeriesCount=len(series), retainedSeriesCount=len(projected),
        selection='last_24_conservatively_closed_points_per_series',
        completionCheck='native point time + fixed interval <= capturedAt; values are not recalculated')


def project_order(value,kind):
    if kind=='order':
        source=value.get('order') or {}
        fields=('id','symbol','side','status','quantity','filled_quantity','order_type','limit_price','stop_price','created_at','updated_at','executed_at','commission','pnl','order_source','strategy')
        return {'order':{key:source[key] for key in fields if key in source}}
    source=value.get('order') or value
    selected={key:source[key] for key in ('order_id','round_id','basket_id','phase','state','status','resource_version','reasons','plan','spec','created_at','updated_at','accepted','cancel_requested') if key in source}
    protection=value.get('protection') or {}
    session=protection.get('session') or {}
    projected=dict(order=selected,protectionSession={key:session[key] for key in ('protection_session_id','round_id','status','actual_legs','actual_groups','due_at','opened_at','closed_at','resource_version') if key in session})
    market=protection.get('market_evidence') or value.get('market_evidence')
    if market:projected['marketEvidence']=market
    error=value.get('source_error') or {}
    if error:projected['sourceErrorCode']=error.get('code','NATIVE_EVIDENCE_INCOMPLETE')
    return projected


class NativeContextClient:
    def __init__(self,resolve_url,jwt_secret,*,transport=None,clock=lambda:datetime.now(timezone.utc)):
        self.resolve_url,self.jwt_secret,self.transport,self.clock=resolve_url,jwt_secret,transport,clock

    async def capture(self,scope,*,username,roles):
        now=self.clock()
        packet=dict(schema='ati.copilot.context/1',captureStartedAt=now.isoformat(),capturedAt=now.isoformat(),atomicSnapshot=False,scope=scope,parts=[],missingInputs=[],executionAuthority=False)
        base=await self.resolve_url()
        if not base:
            packet['missingInputs'].append('NATIVE_CONTEXT_UNAVAILABLE')
            return self.finish(packet)
        token=create_access_token(username,secret=self.jwt_secret,expire_minutes=1,roles=roles)
        async with httpx.AsyncClient(base_url=base,transport=self.transport,timeout=15,trust_env=False,
                headers={'Authorization':'Bearer '+token}) as client:
            async def read(path,params=None,body=None):
                # Exact paths are built below; redirects cannot change the peer.
                async with client.stream('POST' if body is not None else 'GET',path,params=params,**({'json':body} if body is not None else {})) as response:
                    if response.status_code!=200:
                        raise ValueError('NATIVE_CONTEXT_ACCESS_DENIED' if response.status_code in {401,403,404} else 'NATIVE_CONTEXT_UNAVAILABLE')
                    raw=bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw)>512*1024:raise ValueError('NATIVE_CONTEXT_TOO_LARGE')
                    import json
                    value=json.loads(raw)
                    if not isinstance(value,dict):raise ValueError('NATIVE_CONTEXT_INVALID')
                    return value
            def part(name,path,data,*,source='market-data',limits=None):
                try:
                    encoded=canonical(data).encode()
                except (ValueError,TypeError):
                    packet['missingInputs'].append(name.upper().replace('.','_')+'_INVALID');return
                if len(encoded)>16000:
                    packet['missingInputs'].append(name.upper().replace('.','_')+'_TOO_LARGE')
                    return
                content_hash=hashlib.sha256(encoded).hexdigest()
                packet['parts'].append(dict(id=name+':'+content_hash,kind=name,source=source,nativePath=path,payloadHash=content_hash,
                    capturedAt=self.clock().isoformat(),data=data,limitations=limits or ['Coverage is limited to this native response. Source times are not retrieval time.']))
            model_legs=None
            symbol=scope.get('instrument')
            kind,identity=scope.get('objectType'),scope.get('objectId') or scope.get('subjectId')
            if kind in {'order','direct_order','options_round'} and identity is not None:
                text=str(identity)
                valid=bool(re.fullmatch(r'[1-9][0-9]{0,15}',text)) if kind=='order' else bool(re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',text))
                if not valid:
                    packet['missingInputs'].append('OBJECT_REFERENCE_INVALID')
                else:
                    path='/orders/'+text if kind=='order' else '/options-api/v1/'+('direct/orders/' if kind=='direct_order' else 'rounds/')+quote(text,safe='')
                    try:
                        value=await read(path,{'view':'detail'} if kind=='order' else None)
                        source=value.get('order') or value
                        if not isinstance(source,dict):raise ValueError('OBJECT_PAYLOAD_INVALID')
                        actual=source.get('id') if kind=='order' else source.get('order_id') if kind=='direct_order' else source.get('round_id')
                        if str(actual)!=text:raise ValueError('OBJECT_IDENTITY_MISMATCH')
                        native_symbol=source.get('symbol')
                        if kind!='order':
                            plan=source.get('plan') or source.get('spec') or {}
                            legs=plan.get('legs') or []
                            model_legs=legs if isinstance(legs,list) and 1<=len(legs)<=4 else None
                            native_symbol=(legs[0].get('contract') or {}).get('underlying') if legs else None
                        if symbol and native_symbol and str(symbol)!=str(native_symbol):
                            raise ValueError('OBJECT_ASSET_CHANGED')
                        symbol=native_symbol or symbol
                        part('order',path,project_order(value,kind),source='orders' if kind=='order' else 'options')
                    except (ValueError,httpx.HTTPError) as error:
                        packet['missingInputs'].append(str(error) if isinstance(error,ValueError) and str(error) in {'OBJECT_IDENTITY_MISMATCH','OBJECT_ASSET_CHANGED','NATIVE_CONTEXT_ACCESS_DENIED','OBJECT_PAYLOAD_INVALID'} else 'ORDER_CONTEXT_UNAVAILABLE')
            if not isinstance(symbol,str) or not symbol.strip() or len(symbol)>64:
                packet['missingInputs'].append('ASSET_REFERENCE_REQUIRED')
                return self.finish(packet)
            timeframe=scope.get('timeframe')
            if not isinstance(timeframe,str) or not timeframe:
                packet['missingInputs'].append('TIMEFRAME_REQUIRED')
                timeframe=None
            requests=[('market.price','/market/price/latest',{'symbol':symbol}),('market.news','/market/news',{'symbol':symbol,'limit':8}),
                      ('market.provider_news','/market/news/historical',{'symbol':symbol,'limit':8})]
            interval=None
            if timeframe:
                try:
                    interval=require_fixed_bar_timeframe_seconds(timeframe)
                    if interval<1:raise ValueError()
                    start=now-timedelta(seconds=min(interval*128,366*86400))
                    requests.extend([('market.bars','/market/historical',dict(symbol=symbol,timeframe=timeframe,start=start.isoformat(),end=now.isoformat(),schedule_backfill='false')),
                                     ('market.indicators','/market/indicators/snapshot',dict(symbol=symbol,timeframe=timeframe))])
                except ValueError:
                    packet['missingInputs'].append('TIMEFRAME_UNSUPPORTED')
            if scope.get('objectType')=='options_selection' and isinstance(scope.get('legsJson'),str):
                try:
                    import json
                    references=json.loads(scope['legsJson'])
                    if isinstance(references,list) and 1<=len(references)<=4:
                        model_legs=references
                except ValueError:
                    packet['missingInputs'].append('OPTION_LEG_REFERENCES_INVALID')
            if model_legs:
                requests.append(('options.valuation','/options-api/v1/research/valuation',None))
            replies=await asyncio.gather(*(read(path,params,{'legs':model_legs} if name=='options.valuation' else None) for name,path,params in requests),return_exceptions=True)
            now=self.clock()
            packet['capturedAt']=now.isoformat()
            for (name,path,params),value in zip(requests,replies):
                if isinstance(value,BaseException):
                    packet['missingInputs'].append(name.upper().replace('.','_')+'_UNAVAILABLE')
                    continue
                if name=='market.price':
                    stamp=parse_time(value.get('timestamp'))
                    if stamp and stamp>now:
                        packet['missingInputs'].append('PRICE_SOURCE_CLOCK_AHEAD');continue
                    if value.get('price') is None:packet['missingInputs'].append('PRICE_MISSING')
                    if stamp is None:packet['missingInputs'].append('PRICE_SOURCE_TIME_UNKNOWN')
                    value=dict(value,sourceAgeSeconds=(now-stamp).total_seconds() if stamp else None)
                if name=='market.bars':
                    closed=[]
                    if not isinstance(value.get('items'),list):
                        packet['missingInputs'].append('BARS_PAYLOAD_INVALID');continue
                    for bar in value['items']:
                        stamp=parse_time(bar.get('timestamp')) if isinstance(bar,dict) else None
                        if stamp and stamp+timedelta(seconds=interval)<=now:closed.append(bar)
                    closed.sort(key=lambda row:parse_time(row['timestamp']))
                    value=dict(value,nativeCount=value.get('count'),items=closed[-64:],count=len(closed[-64:]),selection='last_64_conservatively_closed_bars',
                               completionCheck='fixed interval end <= capturedAt; may omit calendar/session-specific closed bars')
                    if not closed:packet['missingInputs'].append('CLOSED_BARS_MISSING')
                    if len(closed)<64:packet['missingInputs'].append('BAR_LOOKBACK_PARTIAL')
                if name=='market.indicators':
                    try:
                        value=project_indicators(value,now=now,interval=interval)
                    except ValueError:
                        packet['missingInputs'].append('INDICATORS_PAYLOAD_INVALID');continue
                if name in {'market.news','market.provider_news'}:
                    items=[]
                    articles=value.get('items',value.get('articles',[]))
                    if not isinstance(articles,list):
                        packet['missingInputs'].append('NEWS_PAYLOAD_INVALID');continue
                    for article in articles:
                        if not isinstance(article,dict):continue
                        stamp=parse_time(article.get('published_at') or article.get('publishedAt') or article.get('timestamp'))
                        if stamp and stamp>now:
                            packet['missingInputs'].append('FUTURE_NEWS_EXCLUDED');continue
                        items.append({key:article[key] for key in ('article_id','articleId','provider_code','source','source_url','title','published_at','publishedAt','timestamp') if key in article})
                    value={key:value[key] for key in ('scope','symbol','coverage','as_of') if key in value}|dict(items=items[:8],coverageLimitation='Native subscribed feed only; absence is not proof that no market event exists.')
                part(name,path,value,source='options' if name=='options.valuation' else 'market-data',
                     limits=['Selected native indicator points only; original asOf and point times remain authoritative. Empty series provides no indicator value.'] if name=='market.indicators' else None)
        return self.finish(packet)

    @staticmethod
    def finish(packet):
        while len(canonical(packet).encode())>60000 and packet['parts']:
            removed=packet['parts'].pop()
            packet['missingInputs'].append(removed['kind'].upper().replace('.','_')+'_CONTEXT_BUDGET_EXCLUDED')
        packet['missingInputs']=sorted(set(packet['missingInputs']))
        packet['evidenceRefs']=[part['id'] for part in packet['parts']]
        packet['contextHash']=hashlib.sha256(canonical(packet).encode()).hexdigest()
        return packet
