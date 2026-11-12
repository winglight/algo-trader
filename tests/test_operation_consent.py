"""Broad OAuth scopes never authorize tools added after owner consent."""
from copy import deepcopy
from src.server import local_automation as gateway
from src.server.operation_registry import ceiling,legacy_ceiling,consented,revision
from tests.test_local_automation import app,client,hub,delegated,rpc
from src.server.local_mcp_policy import RUNTIME_SCOPES,AUTOMATION_PATH
from tests.test_local_mcp_oauth import ORIGIN,OAUTH_PATH


def call(client,tokens,method,params=None):
    params=params or {}
    return rpc(client,tokens,name=params.get('name'),args=params.get('arguments'),method=method)


def test_new_tool_same_scope_is_not_discovered_or_callable(client,hub,monkeypatch):
    client_id,tokens=delegated(client,scopes=RUNTIME_SCOPES)
    name='local_runtime_new_prepare_operation'
    monkeypatch.setitem(gateway.BY_NAME,name,gateway.definition(name,'A new prepare operation',scope='prepare'))
    monkeypatch.setitem(gateway.TOOL_SCOPES,name,frozenset({'local-runtime:prepare'}))
    response=call(client,tokens,'tools/list')
    assert response.status_code==200
    assert name not in {item['name'] for item in response.json()['result']['tools']}
    denied=call(client,tokens,'tools/call',{'name':name,'arguments':{}})
    assert denied.status_code==403
    refreshed=client.post(OAUTH_PATH+'/token',data={'grant_type':'refresh_token','client_id':client_id,'resource':ORIGIN+AUTOMATION_PATH,'refresh_token':tokens['refresh_token']})
    assert refreshed.status_code==200,refreshed.text
    assert call(client,refreshed.json(),'tools/call',{'name':name,'arguments':{}}).status_code==403
    # A new explicit consent captures the new operation.
    _,new_tokens=delegated(client,scopes=RUNTIME_SCOPES)
    assert name in {item['name'] for item in call(client,new_tokens,'tools/list').json()['result']['tools']}


def test_expanded_contract_invalidates_old_permission_even_with_same_tool_name(client,hub,monkeypatch):
    _,tokens=delegated(client,scopes=RUNTIME_SCOPES)
    old=revision()
    value=deepcopy(gateway.BY_NAME['local_runtime_import'])
    value['description']+=' Expanded write authority requires new owner consent.'
    monkeypatch.setitem(gateway.BY_NAME,'local_runtime_import',value)
    assert revision()!=old
    assert call(client,tokens,'tools/call',{'name':'local_runtime_import','arguments':{}}).status_code==403
    listed=call(client,tokens,'tools/list').json()['result']['tools']
    assert 'local_runtime_import' not in {item['name'] for item in listed}
    assert 'local_runtime_status' in {item['name'] for item in listed}


def test_legacy_ceiling_is_frozen_to_checked_in_contracts(monkeypatch):
    prior=set(legacy_ceiling(RUNTIME_SCOPES,ORIGIN+AUTOMATION_PATH))
    name='local_runtime_future_read'
    monkeypatch.setitem(gateway.BY_NAME,name,gateway.definition(name,'Future read'))
    monkeypatch.setitem(gateway.TOOL_SCOPES,name,frozenset({'local-runtime:read'}))
    current=ceiling(RUNTIME_SCOPES,ORIGIN+AUTOMATION_PATH)
    assert current[name] not in legacy_ceiling(RUNTIME_SCOPES,ORIGIN+AUTOMATION_PATH)
    assert prior==set(legacy_ceiling(RUNTIME_SCOPES,ORIGIN+AUTOMATION_PATH))
