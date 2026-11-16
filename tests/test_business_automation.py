import asyncio
from copy import deepcopy
import httpx
import jsonschema
import pytest
from fastapi import Depends,HTTPException,Request
from ati_shared_sdk.common.http_security import get_current_user
from src.server import business_automation as business
from src.server.operation_registry import legacy_ceiling,operations
from src.server.local_mcp_policy import RUNTIME_SCOPES,AUTOMATION_PATH
from tests.test_local_automation import app,client,hub,delegated,rpc,result
from tests.test_local_mcp_oauth import ORIGIN
from tests.product_fixture import authorize_products


def test_exact_native_paths_bounded_history_and_no_broker_or_metadata_overrides():
    method,path,body=business.request_parts('local_market_bars',dict(symbol='ES&symbol=other',timeframe='5m',start='2026-11-01T00:00:00Z',end='2026-11-02T00:00:00Z'))
    assert method=='GET' and 'symbol=ES%26symbol%3Dother' in path and 'schedule_backfill=false' in path and body is None
    with pytest.raises(ValueError):business.request_parts('local_market_bars',dict(symbol='ES',timeframe='5m',start='2025-01-01T00:00:00Z',end='2026-11-02T00:00:00Z'))
    with pytest.raises(jsonschema.ValidationError):business.request_parts('local_account_positions',{'account':'injected'})
    intent=dict(intentId='original-key',symbol='QQQ',side='buy',quantity=1,orderType='limit',limitPrice=1,ts='2026-11-12T00:00:00Z',source='agent')
    assert business.request_parts('local_order_intent',dict(intent=intent,idempotencyKey='original-key'))==('POST','/orders/intent',intent)
    for changed in [dict(intent,account='injected'),dict(intent,source='risk'),dict(intent,source='manual'),dict(intent,trace={'strategyId':'system-strategy'}),dict(intent,metadata={'risk_override':True})]:
        with pytest.raises(jsonschema.ValidationError):business.request_parts('local_order_intent',dict(intent=changed,idempotencyKey='original-key'))
    with pytest.raises(ValueError):business.request_parts('local_order_intent',dict(intent=intent,idempotencyKey='different-key'))
    legacy=set(legacy_ceiling(RUNTIME_SCOPES,ORIGIN+AUTOMATION_PATH))
    assert not {item['id'] for name,item in operations().items() if name in business.BY_NAME}&legacy


def test_native_account_warning_is_not_rewritten_as_zero_or_flat_and_refusal_is_preserved():
    def response(request):
        if request.url.path=='/account/positions':return httpx.Response(200,json={'items':[]},headers={'X-Account-Service-Status':'native source unavailable'})
        return httpx.Response(409,json={'detail':{'code':'NATIVE_RISK_REFUSAL'}})
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(response),base_url='http://native') as client:
            value=await business.call(client,'local_account_positions',{})
            assert value['nativeResult']=={'items':[]} and value['dataComplete'] is False
            assert value['nativeWarnings']==['native source unavailable']
            with pytest.raises(business.NativeRefused) as rejection:await business.call(client,'local_order_cancel',dict(orderId=1,idempotencyKey='cancel-key'))
            assert rejection.value.public()==dict(code='NATIVE_RISK_REFUSAL',nativeStatus=409,executionAuthority=False)
    asyncio.run(check())


def test_read_only_catalog_matches_native_handlers_without_refresh_or_mark_loaded_side_effects():
    import re
    from fastapi import FastAPI
    from src.server.routes import include_routes
    app=FastAPI();include_routes(app)
    def normalized(path):return re.sub(r'\{[^}]+\}','{}',path)
    native={(method,normalized(route.path)):route for route in app.routes for method in getattr(route,'methods',[]) if getattr(route,'include_in_schema',False)}
    for item in business.TOOLS:
        metadata=item['x-ati-native']
        if metadata['module']!='runtime':continue
        method,path=metadata['method'],metadata['path']
        assert (method,normalized(path)) in native,(item['name'],method,path)
        if method=='GET':
            handler=native[method,normalized(path)]
            required={field.alias for field in handler.dependant.query_params if field.required}
            assert required<=set(item['inputSchema']['required'])|set(metadata['fixed']),(item['name'],required)
    for name,forbidden in [('local_market_latest_bar','force_refresh'),('local_market_availability','refresh'),('local_data_cache_summary','refresh'),('local_indicator_detail','markLoaded')]:
        assert forbidden not in business.BY_NAME[name]['inputSchema']['properties']
        assert business.BY_NAME[name]['x-ati-native']['fixed'][forbidden]=='false'
    with pytest.raises(ValueError):business.request_parts('local_pnl_overview',{'start':'2026-11-12','end':'2026-11-11'})


def test_new_business_tools_use_actual_native_auth_and_known_refusal_is_not_repeated(client,hub):
    seen=[]
    @hub.get('/market/price/latest')
    async def price(symbol:str,user=Depends(get_current_user)):
        seen.append(('read',symbol,user.username));return dict(price='100',timestamp='2026-11-12T00:00:00Z')
    @hub.delete('/orders/{identity}')
    async def cancel(identity:int,user=Depends(get_current_user)):
        seen.append(('cancel',identity,user.username));raise HTTPException(409,detail={'code':'NATIVE_CANCEL_REFUSED'})
    _,tokens=delegated(client,scopes=RUNTIME_SCOPES)
    assert result(rpc(client,tokens,'local_market_price',{'symbol':'QQQ'}))['timestamp']=='2026-11-12T00:00:00Z'
    args=dict(orderId=1,idempotencyKey='same-cancel-key')
    for _ in range(2):
        response=rpc(client,tokens,'local_order_cancel',args).json()['result']
        assert response['isError'] and 'NATIVE_CANCEL_REFUSED' in response['content'][0]['text']
    assert [item[0] for item in seen]==['read','cancel']
    assert all(item[-1]=='fixture-admin' for item in seen)


def test_copilot_catalog_filters_deployment_and_current_rights_without_scope_amplification(client,hub,monkeypatch):
    monkeypatch.setenv('ATI_COPILOT_ENABLED','true')
    authorize_products(hub.state.license_manager,monkeypatch,copilot=True)
    _,tokens=delegated(client,scopes=RUNTIME_SCOPES)
    def names():return {tool['name'] for tool in rpc(client,tokens,method='tools/list').json()['result']['tools']}
    assert {'local_copilot_generate','local_copilot_messages'}<=names()
    state=hub.state.license_manager.load_state();state['runtime_lease']['license_status']='revoked';hub.state.license_manager.save_state(state)
    assert 'local_copilot_generate' not in names() and 'local_copilot_messages' in names()
    assert rpc(client,tokens,'local_copilot_generate',{}).status_code==403
    monkeypatch.setenv('ATI_COPILOT_ENABLED','false')
    assert not any(name.startswith('local_copilot_') for name in names())
    assert 'local_market_price' in names()
