"""Isolated native catch-up method contracts; no sockets or broker calls."""
import ast
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage

source=Path(__file__).parents[1]/'src/server/market_stream.py'
tree=ast.parse(source.read_text())
cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='MarketSubscriptionStreamManager')
method=next(n for n in cls.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='catch_up_chart')
parse=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_parse_bar_timestamp')
ns=dict(asyncio=asyncio,datetime=datetime,timedelta=timedelta,timezone=timezone,Mapping=Mapping,Any=Any)
exec(compile(ast.Module(body=[parse,method],type_ignores=[]),str(source),'exec'),ns)
TARGET=ExecutionTarget(account_id='fixture-account',broker='IBKR',environment='PAPER',profile_id='fixture',expected_generation=1)

def setup():
    now=datetime.now(timezone.utc)
    handle=SimpleNamespace(symbol='SPY',timeframe='1m',stop_event=asyncio.Event())
    manager=SimpleNamespace(_source_epoch=0,_chart_deliveries={},_client=object(),_lock=asyncio.Lock(),_handles={'sub':handle},
        _client_topics={('owner','sub'):{'market.bar-SPY'}},_hub=SimpleNamespace(send_direct=AsyncMock()))
    details=SimpleNamespace(record=SimpleNamespace(subscription_id='sub',symbol='SPY',timeframe='1m',sec_type='STK'),topics={'market.bar-SPY'})
    cursor=dict(version=1,request_id='r1',after=(now-timedelta(minutes=5)).isoformat().replace('+00:00','Z'),context=TARGET.model_dump(mode='json'))
    async def reader(**kw):
        if kw['mode']=='context':return TARGET.model_dump(mode='json')
        return UnderlyingHistoryPage(context=TARGET,underlying='SPY',time_from=kw['start'].isoformat().replace('+00:00','Z'),time_to=kw['end'].isoformat().replace('+00:00','Z'),timeframe='1Min',source='IBKR:native_stock_market',observed_at=kw['end'].isoformat().replace('+00:00','Z'),coverage='PARTIAL',bars=[dict(time=(kw['start']+timedelta(minutes=i)).isoformat().replace('+00:00','Z'),open='1',high='2',low='1',close='2',volume='7') for i in range(4)])
    return manager,details,cursor,reader

def test_multi_minute_native_window_and_original_source_volume():
    async def run():
        m,d,c,r=setup();reader=AsyncMock(side_effect=r)
        await ns['catch_up_chart'](m,'owner',d,c,native_reader=reader)
        reader.assert_awaited_once()
        messages=[x.args[1] for x in m._hub.send_direct.call_args_list]
        payload=messages[0]['payload']
        assert len(payload['bars'])==4 and payload['bars'][0]['volume']=='7'
        assert payload['source']=='IBKR:native_stock_market' and payload['received_at']
        assert payload['bars'][0]['timestamp']==c['after'] and messages[-1]['ok']
    asyncio.run(run())

@pytest.mark.parametrize('change',['source','owner','frame','handle'])
def test_change_during_native_await_suppresses_snapshot(change):
    async def run():
        m,d,c,r=setup()
        async def mutate(**kw):
            result=await r(**kw)
            if change=='source':m._source_epoch+=1
            elif change=='owner':m._client_topics.clear()
            elif change=='frame':m._handles['sub'].timeframe='5m'
            else:m._handles.clear()
            return result
        await ns['catch_up_chart'](m,'owner',d,c,native_reader=mutate)
        messages=[x.args[1] for x in m._hub.send_direct.call_args_list]
        assert len(messages)==1 and messages[0]['ok'] is False
    asyncio.run(run())

@pytest.mark.parametrize('change',['old','future','symbol','options','frame','context'])
def test_invalid_scope_or_window_never_reads_native(change):
    async def run():
        m,d,c,r=setup();reader=AsyncMock(side_effect=r)
        if change=='old':c['after']=(datetime.now(timezone.utc)-timedelta(days=2)).isoformat().replace('+00:00','Z')
        elif change=='future':c['after']=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat().replace('+00:00','Z')
        elif change=='symbol':d.record.symbol='QQQ'
        elif change=='options':d.record.sec_type='OPT'
        elif change=='frame':d.record.timeframe='5m'
        else:c['context']=None
        await ns['catch_up_chart'](m,'owner',d,c,native_reader=reader)
        reader.assert_not_awaited();assert m._hub.send_direct.call_args.args[1]['ok'] is False
    asyncio.run(run())

def test_initial_subscription_only_context_and_cancel_propagates():
    async def run():
        m,d,c,r=setup();c['after']=None;reader=AsyncMock(side_effect=r)
        await ns['catch_up_chart'](m,'owner',d,c,native_reader=reader)
        assert reader.call_args.kwargs['mode']=='context'
        assert m._hub.send_direct.call_args.args[1]['context']==c['context']
        async def cancelled(**kw):raise asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):await ns['catch_up_chart'](m,'owner',d,c,native_reader=cancelled)
    asyncio.run(run())

def test_failure_does_not_stop_live_handle_or_fall_back_to_cache():
    async def run():
        m,d,c,r=setup();reader=AsyncMock(side_effect=ValueError('sensitive native error'))
        await ns['catch_up_chart'](m,'owner',d,c,native_reader=reader)
        assert not m._handles['sub'].stop_event.is_set()
        status=m._hub.send_direct.call_args.args[1]
        assert status['code']=='CHART_CATCHUP_UNAVAILABLE' and 'sensitive' not in str(status)
    asyncio.run(run())

def test_slow_socket_does_not_hold_global_subscription_lock():
    async def run():
        m,d,c,r=setup();started=asyncio.Event();release=asyncio.Event()
        async def slow(*args):started.set();await release.wait()
        m._hub.send_direct=slow
        task=asyncio.create_task(ns['catch_up_chart'](m,'owner',d,c,native_reader=r))
        await started.wait()
        async with asyncio.timeout(.2):
            async with m._lock:pass
        release.set();await task
        assert not m._chart_deliveries
    asyncio.run(run())

def test_optional_proxy_protocol_is_explicitly_guarded():
    route=source.parent/'routes/websocket.py'
    text=route.read_text()
    assert "if payload.get('chart_catchup') is not None:" in text
    assert "params['expected_context'] = expected_context" in text
    assert "{'json':params}" in text
    assert "'source':'ib'" not in text
    assert 'fetch_historical(' not in source.read_text()[source.read_text().index('async def catch_up_chart'):source.read_text().index('async def remove_topics')]

@pytest.mark.parametrize('failure',['source','owner'])
def test_delivery_revocation_sends_no_success_receipt(failure):
    async def run():
        m,d,c,r=setup();started=asyncio.Event();messages=[]
        async def slow(client,message):
            if message['type']=='event':started.set();await asyncio.Future()
            messages.append(message)
        m._hub.send_direct=slow
        task=asyncio.create_task(ns['catch_up_chart'](m,'owner',d,c,native_reader=r))
        await started.wait()
        if failure=='source':m._source_epoch+=1
        else:m._client_topics.clear()
        for pending in list(m._chart_deliveries):pending.cancel()
        await task
        assert messages and all(msg.get('ok') is not True for msg in messages)
    asyncio.run(run())

@pytest.mark.parametrize('revocation',['source','owner','handle'])
@pytest.mark.parametrize('phase',['snapshot','receipt'])
def test_real_revocation_paths_cancel_inflight_snapshot_and_receipt(revocation,phase):
    import logging
    from collections import Counter
    from types import MethodType
    # Execute the actual lifecycle methods rather than manually cancelling sends.
    lifecycle=['_revoke_chart_deliveries','_schedule_stop_locked','stop_streams','release_client','resume_sources']
    functions=[n for n in cls.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in lifecycle]
    namespace=dict(ns,LOGGER=logging.getLogger('fixture'),_StreamHandle=object,Iterable=__import__('typing').Iterable)
    exec(compile(ast.Module(body=functions,type_ignores=[]),str(source),'exec'),namespace)
    async def run():
        m,d,c,r=setup();entered=asyncio.Event();messages=[]
        handle=m._handles['sub'];handle.subscription_id='sub';handle.task=None
        handle.topic_counts=Counter({'market.bar-SPY':1})
        m._diagnostics={};m._client_subscriptions={'owner':{'sub'}}
        for name in lifecycle:setattr(m,name,MethodType(namespace[name],m))
        # Source resumption must not start unrelated background work in this test.
        m._start_stream_task=lambda h:None
        async def send(client,message):
            target=message['type']=='event' if phase=='snapshot' else message.get('ok') is True
            if target:entered.set();await asyncio.Future()
            messages.append(message)
        m._hub.send_direct=send
        task=asyncio.create_task(ns['catch_up_chart'](m,'owner',d,c,native_reader=r))
        await asyncio.wait_for(entered.wait(),.2)
        if revocation=='source':await m.resume_sources()
        elif revocation=='owner':await m.release_client('owner')
        else:await m.stop_streams(['sub'])
        await asyncio.wait_for(task,.2)
        assert all(message.get('ok') is not True for message in messages),messages
        assert messages[-1]['ok'] is False
        if phase=='snapshot':assert not any(message['type']=='event' for message in messages)
        else:assert sum(message['type']=='event' for message in messages)==1
        assert not m._chart_deliveries
    asyncio.run(run())
