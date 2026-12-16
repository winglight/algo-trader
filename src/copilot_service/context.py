"""Bounded evidence from native APIs and public market news.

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
from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token, require_fixed_bar_timeframe_seconds
from .chart_live import CURRENT_BAR_PATH, PRICE_PATH, project_current_bar
from .conditional_advice import (ATR_PERIOD, BAR, HISTORICAL_BAR_PATH, VERIFIED_BAR_PATH, closed_bar_boundary,
                                 conditional_chart, conditional_chart_request, recent_closed_sequence, stamp)
from .generation import canonical
from .hold_rationale import LOOKBACK as CHART_LOOKBACK
from .market_research import NEWS_URL, higher_chart_timeframes, mentioned_index, plan_market_research


def parse_time(value):
    if not isinstance(value,str):return None
    try:
        result=datetime.fromisoformat(value.replace('Z','+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo is not None else None
    except ValueError:
        return None


def completed_rows(items, interval, cutoff):
    rows = []
    for bar in items:
        start = parse_time(bar.get('timestamp')) if isinstance(bar, dict) else None
        if not start or bar.get('is_closed') is False:
            continue
        end = parse_time(bar.get('end')) if bar.get('is_closed') is True else None
        if start <= cutoff and (end or start + interval) <= cutoff:
            rows.append(bar)
    return sorted(rows, key=lambda row: parse_time(row['timestamp']))


def usable_recent_bars(value, symbol, cutoff):
    try:
        if value['symbol'] != symbol:
            return False
        recent_closed_sequence(dict(value, windowEnd=cutoff.isoformat(),
                                   items=completed_rows(value['items'], BAR, cutoff)), cutoff)
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return False
    return True


def project_indicators(value, *, now, interval, retain=24):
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
                         dict(points=closed[-retain:], nativePointCount=len(item['points']),
                              closedPointCount=len(closed), retainedPointCount=len(closed[-retain:])))
    return {key: value[key] for key in ('schemaVersion', 'symbol', 'timeframe', 'revision', 'asOf') if key in value} | dict(
        series=projected, nativeSeriesCount=len(series), retainedSeriesCount=len(projected),
        selection=f'last_{retain}_conservatively_closed_points_per_series',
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
    def __init__(self,resolve_url,jwt_secret,*,transport=None,news=None,clock=lambda:datetime.now(timezone.utc)):
        self.resolve_url,self.jwt_secret,self.transport,self.clock=resolve_url,jwt_secret,transport,clock
        self.news=news

    async def capture(self,scope,*,username,roles,question=None,price_subscription=None):
        packet = await self._capture_once(scope, username=username, roles=roles, question=question,
                                          price_subscription=price_subscription)
        if not conditional_chart_request(packet['scope'], question):
            return packet
        first_boundary = closed_bar_boundary(stamp(packet['captureStartedAt']))
        if closed_bar_boundary(stamp(packet['capturedAt'])) > first_boundary:
            # History was requested with a cutoff before the close. Re-read the
            # chart and quote once before sending the frozen evidence to the model.
            try:
                return await asyncio.wait_for(
                    self._capture_once(packet['scope'], username=username, roles=roles, question=question,
                                       price_subscription=price_subscription), timeout=5)
            except TimeoutError:
                pass
        return packet

    async def _capture_once(self,scope,*,username,roles,question,price_subscription=None):
        now=self.clock()
        if question and not scope.get('instrument') and not scope.get('objectType'):
            symbol=mentioned_index(question)
            if symbol:
                scope=dict(scope,instrument=symbol)
        research=plan_market_research(question,scope.get('instrument'),now)
        packet=dict(schema='ati.copilot.context/1',captureStartedAt=now.isoformat(),capturedAt=now.isoformat(),atomicSnapshot=False,scope=scope,parts=[],missingInputs=[],executionAuthority=False)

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

        async def read_news():
            data=await self.news.search(research)
            if not data['returnedFeeds']:
                packet['missingInputs'].append('MARKET_EXTERNAL_NEWS_UNAVAILABLE')
            elif not data['items']:
                packet['missingInputs'].append('MARKET_EXTERNAL_NEWS_EMPTY')
            if 0 < data['returnedFeeds'] < data['requestedFeeds']:
                packet['missingInputs'].append('MARKET_EXTERNAL_NEWS_PARTIAL')
            part('market.external_news',NEWS_URL,data,source='google-news-rss',limits=[
                'Public search headlines and publisher links via Google News. Article bodies are not retrieved. Publication time may differ from event time.',
            ])

        if research:
            part('market.research_window','',research.window(),source='analysis-request')
        if research and research.queries and self.news:
            await asyncio.gather(self._capture_native(packet,part,research,now,username,roles,question=question,
                                                      price_subscription=price_subscription),read_news())
            # Keep public catalyst evidence if the combined chart snapshot reaches its cap.
            packet['parts'].sort(key=lambda item: item['kind'] not in {'market.research_window','market.external_news'})
        else:
            if research and research.queries:
                packet['missingInputs'].append('MARKET_EXTERNAL_NEWS_UNAVAILABLE')
            await self._capture_native(packet,part,research,now,username,roles,question=question,
                                       price_subscription=price_subscription)
        packet['capturedAt']=self.clock().isoformat()
        return self.finish(packet)

    async def _capture_native(self,packet,part,research,now,username,roles,*,question,price_subscription):
        scope=packet['scope']
        base=await self.resolve_url()
        if not base:
            packet['missingInputs'].append('NATIVE_CONTEXT_UNAVAILABLE')
            return
        token=create_access_token(username,secret=self.jwt_secret,expire_minutes=1,roles=roles)
        async with httpx.AsyncClient(base_url=base,transport=self.transport,timeout=15,trust_env=False,
                headers={'Authorization':'Bearer '+token}) as client:
            async def read(path,params=None,body=None):
                # Exact paths are built below; redirects cannot change the peer.
                timeout = httpx.Timeout(15, read=140) if params and params.get('wait_for_backfill') == 'true' else 15
                async with client.stream('POST' if body is not None else 'GET',path,params=params,timeout=timeout,**({'json':body} if body is not None else {})) as response:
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
                return
            timeframe=scope.get('timeframe')
            if not isinstance(timeframe,str) or not timeframe:
                if not research or not research.timeframes:
                    packet['missingInputs'].append('TIMEFRAME_REQUIRED')
                timeframe=None
            requests = []
            if price_subscription is None:
                requests.append(('market.price', PRICE_PATH, {'symbol': symbol}))
            elif price_subscription[0]:
                requests.append(('market.price', PRICE_PATH, {
                    'subscription_id': price_subscription[0], 'snapshot': 'false', 'include_identity': 'true',
                }))
            else:
                packet['missingInputs'].append('MARKET_PRICE_SUBSCRIPTION_UNAVAILABLE')
            chart_chat = question and scope.get('domain') in {'chart', 'trading'}
            plan_chart = conditional_chart_request(dict(scope, instrument=symbol, timeframe=timeframe), question)
            if chart_chat and timeframe:
                live_params = dict(symbol=symbol, timeframe=timeframe, force_refresh='false')
                if conditional_chart(symbol.strip().upper(), timeframe):
                    live_params['forming'] = 'true'
                requests.append(('market.current_bar', CURRENT_BAR_PATH,
                                 live_params))

            def add_chart(frame, *, suffix='', end=now, backfill=False, indicators=True):
                interval=require_fixed_bar_timeframe_seconds(frame)
                start=end-timedelta(seconds=min(interval*128,366*86400))
                params = dict(symbol=symbol, timeframe=frame, start=start.isoformat(), end=end.isoformat())
                if backfill:
                    params['wait_for_backfill'] = 'true'
                else:
                    params['schedule_backfill'] = 'false'
                requests.append(('market.bars'+suffix,HISTORICAL_BAR_PATH,params))
                if indicators:
                    requests.append(('market.indicators'+suffix,'/market/indicators/snapshot',dict(symbol=symbol,timeframe=frame)))

            researched_primary=False
            if research:
                for frame in research.timeframes:
                    end=min(now,research.end) if research.start < research.end else now
                    primary=end==now and normalize_workflow_timeframe_token(timeframe)==frame
                    add_chart(timeframe if primary else frame,suffix='' if primary else '.'+frame,end=end,backfill=True)
                    researched_primary|=primary
            if timeframe and not researched_primary:
                try:
                    add_chart(timeframe)
                except ValueError:
                    packet['missingInputs'].append('TIMEFRAME_UNSUPPORTED')
            if chart_chat and not (research and research.timeframes):
                for higher in higher_chart_timeframes(timeframe):
                    add_chart(higher, suffix='.'+higher, indicators=False)
            requests.append(('market.news','/market/news',{'symbol':symbol,'limit':8}))
            if not plan_chart or (research and research.queries):
                requests.append(('market.provider_news','/market/news/historical',{'symbol':symbol,'limit':8}))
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

            async def read_part(name, path, params):
                if name != 'market.bars' or not plan_chart or params.get('wait_for_backfill') == 'true':
                    return path, await read(path, params, {'legs': model_legs} if name == 'options.valuation' else None), None
                try:
                    cached = await read(path, params)
                except (httpx.HTTPError, ValueError) as error:
                    cached = error
                cutoff = parse_time(params['end'])
                symbol_key = symbol.strip().upper()
                if isinstance(cached, dict) and usable_recent_bars(cached, symbol_key, cutoff):
                    return path, cached, None

                # Anchor concurrent requests to the same last closed slot. The
                # native endpoint shares in-flight reads for identical ranges.
                end = closed_bar_boundary(cutoff)
                start = end - max(CHART_LOOKBACK, ATR_PERIOD + 1) * BAR
                try:
                    verified = await asyncio.wait_for(read(VERIFIED_BAR_PATH, dict(
                        symbol=symbol_key, timeframe=timeframe, start=start.isoformat(), end=end.isoformat())), timeout=8)
                    coverage = verified['sourceCoverage']
                    if (coverage['complete'] is True and coverage['symbol'] == symbol_key
                            and require_fixed_bar_timeframe_seconds(coverage['timeframe']) == BAR.total_seconds()
                            and parse_time(coverage['start']) == start and parse_time(coverage['end']) == end
                            and usable_recent_bars(verified, symbol_key, cutoff)):
                        return VERIFIED_BAR_PATH, verified, cached if isinstance(cached, dict) else None
                except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError, httpx.HTTPError, TimeoutError):
                    pass
                packet['missingInputs'].append('MARKET_RECENT_CLOSED_BARS_UNAVAILABLE')
                return path, cached, None

            replies=await asyncio.gather(*(read_part(name,path,params) for name,path,params in requests),return_exceptions=True)
            now=self.clock()
            for (name,path,params),value in zip(requests,replies):
                code=name.upper().replace('.','_')
                cached_history=None
                if isinstance(value, tuple):
                    path,value,cached_history=value
                if isinstance(value,BaseException):
                    packet['missingInputs'].append(code+'_UNAVAILABLE')
                    continue
                if name=='market.price':
                    if price_subscription is not None and (
                            (value.get('subscription_id'), value.get('contract_id'), value.get('local_symbol')) != price_subscription
                            or value.get('symbol') != symbol.strip().upper()):
                        packet['missingInputs'].append('MARKET_PRICE_CONTRACT_MISMATCH')
                        continue
                    stamp=parse_time(value.get('timestamp'))
                    if stamp and stamp>now:
                        packet['missingInputs'].append('PRICE_SOURCE_CLOCK_AHEAD');continue
                    if value.get('price') is None:packet['missingInputs'].append('PRICE_MISSING')
                    if stamp is None:packet['missingInputs'].append('PRICE_SOURCE_TIME_UNKNOWN')
                    # The canonical latest-price payload intentionally omits
                    # symbol; bind the exact instrument queried by this capture.
                    value=dict(value, symbol=symbol.strip().upper(),
                               sourceAgeSeconds=(now-stamp).total_seconds() if stamp else None)
                if name=='market.current_bar':
                    value=project_current_bar(value, symbol, timeframe, now)
                    if value is None:
                        packet['missingInputs'].append('MARKET_CURRENT_BAR_UNAVAILABLE');continue
                if name.startswith('market.bars'):
                    interval=timedelta(seconds=require_fixed_bar_timeframe_seconds(params['timeframe']))
                    cutoff=min(now,parse_time(params['end']))
                    supplemental=name!='market.bars'
                    retain=32 if supplemental else 64
                    if (not isinstance(value.get('items'),list)
                            or ('timeframe' in value and normalize_workflow_timeframe_token(value['timeframe'])
                                != normalize_workflow_timeframe_token(params['timeframe']))):
                        packet['missingInputs'].append(code+'_INVALID' if supplemental else 'BARS_PAYLOAD_INVALID');continue
                    live_history=cached_history if path == VERIFIED_BAR_PATH else value
                    if (not supplemental and 'MARKET_CURRENT_BAR_UNAVAILABLE' in packet['missingInputs']
                            and live_history and live_history.get('symbol') == symbol.strip().upper()
                            and live_history.get('timeframe') and isinstance(live_history.get('items'), list)):
                        # The shared chart cache may have an explicit open bar even when
                        # the latest-bar read has no suitable subscription snapshot.
                        forming = []
                        for row in live_history['items']:
                            if (not isinstance(row, dict) or row.get('is_closed') is not False
                                    or row.get('symbol', live_history['symbol']) != live_history['symbol']):
                                continue
                            native = dict(row, status='ok', symbol=live_history['symbol'],
                                          timeframe=row.get('timeframe', live_history['timeframe']))
                            current = project_current_bar(native, symbol, timeframe, now)
                            if current is not None:
                                forming.append(current)
                        if len(forming) == 1:
                            part('market.current_bar', HISTORICAL_BAR_PATH, forming[0])
                            packet['missingInputs'].remove('MARKET_CURRENT_BAR_UNAVAILABLE')
                    closed=completed_rows(value['items'], interval, cutoff)
                    if supplemental:
                        fields=('timestamp','end','is_closed','open','high','low','close','volume')
                        closed=[{key:bar[key] for key in fields if key in bar} for bar in closed]
                    value=dict(value,timeframe=params['timeframe'],nativeCount=value.get('count'),items=closed[-retain:],count=len(closed[-retain:]),
                               selection=f'last_{retain}_conservatively_closed_bars',windowEnd=cutoff.isoformat(),
                               completionCheck='Native finalized bar end or timestamp plus fixed interval must be within the data window. May omit session-specific closed bars.')
                    if not closed:packet['missingInputs'].append(code+'_EMPTY' if supplemental else 'CLOSED_BARS_MISSING')
                    if not supplemental and len(closed)<(max(CHART_LOOKBACK, ATR_PERIOD + 1) if path == VERIFIED_BAR_PATH else 64):
                        packet['missingInputs'].append('BAR_LOOKBACK_PARTIAL')
                if name.startswith('market.indicators'):
                    supplemental=name!='market.indicators'
                    cutoff=min(now,research.end) if supplemental and research.start < research.end else now
                    try:
                        value=project_indicators(value,now=cutoff,interval=require_fixed_bar_timeframe_seconds(params['timeframe']),retain=4 if supplemental else 24)
                        value.setdefault('timeframe',params['timeframe'])
                        if supplemental:
                            value['windowEnd']=cutoff.isoformat()
                    except ValueError:
                        packet['missingInputs'].append(code+'_INVALID' if supplemental else 'INDICATORS_PAYLOAD_INVALID');continue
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
                     limits=['Selected native indicator points only; original asOf and point times remain authoritative. Empty series provides no indicator value.'] if name.startswith('market.indicators') else None)

    @staticmethod
    def finish(packet):
        while len(canonical(packet).encode())>60000 and packet['parts']:
            removed=packet['parts'].pop()
            packet['missingInputs'].append(removed['kind'].upper().replace('.','_')+'_CONTEXT_BUDGET_EXCLUDED')
        packet['missingInputs']=sorted(set(packet['missingInputs']))
        packet['evidenceRefs']=[part['id'] for part in packet['parts']]
        packet['contextHash']=hashlib.sha256(canonical(packet).encode()).hexdigest()
        return packet
