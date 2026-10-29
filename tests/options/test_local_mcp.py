from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
import pytest

from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.local_mcp import TOOLS, mcp_write_required
from src.options_service.application import create_app


@pytest.fixture
def client():
    service = N(read=AsyncMock(return_value=dict(basket_id='owned', status='DRAFT')),
        start=AsyncMock(return_value=dict(round_id='round', state='PREPARING')),
        confirm=AsyncMock(return_value=dict(plan_id='plan', version=1)),
        guard=N(current=AsyncMock(), guard=AsyncMock()))
    app = create_app(service, jwt_secret='isolated-test-secret', worker_enabled=False)
    token = create_access_token('alice', secret='isolated-test-secret', expire_minutes=5, roles=['admin'])
    browser = TestClient(app, headers={'Authorization':'Bearer '+token})
    return browser, service


def call(client, name, arguments=None, identity=1):
    return client.post('/options-api/v1/mcp', json=dict(jsonrpc='2.0', id=identity,
        method='tools/call', params=dict(name='local_options_'+name, arguments=arguments or {})))


def test_transport_requires_existing_local_authentication(client):
    browser, service = client
    result = browser.post('/options-api/v1/mcp', headers={'Authorization':''},
        json=dict(jsonrpc='2.0',id=1,method='tools/list'))
    assert result.status_code == 401
    service.read.assert_not_awaited()


def test_catalog_binds_all_existing_command_models(client):
    browser, service = client
    init = browser.post('/options-api/v1/mcp', json=dict(jsonrpc='2.0', id=1,
        method='initialize', params=dict(protocolVersion='2025-03-26'))).json()['result']
    assert init['serverInfo']['name'] == 'ati-local-options'
    tools = browser.post('/options-api/v1/mcp', json=dict(jsonrpc='2.0',id=2,method='tools/list')).json()['result']['tools']
    assert len(tools) == len(TOOLS)
    assert {'local_options_save_plan','local_options_plan_defaults','local_options_revise_prices'} <= {item['name'] for item in tools}
    catalog = {item['name']:item for item in tools}
    for item in tools:
        Draft202012Validator.check_schema(item['inputSchema'])
    schema = catalog['local_options_start']['inputSchema']
    assert {'basket_id','body','idempotency_key'} <= set(schema['required'])
    assert 'expected_version' in schema['properties']['body']['properties']
    assert 'plan_hash' in schema['properties']['body']['properties']
    preferences=catalog['local_options_save_preferences']['inputSchema']['properties']['body']
    assert 'exit_profile' in preferences['required']
    assert preferences['properties']['exit_profile']['anyOf']==[{'enum':['T07','T08','T09'],'type':'string'},{'type':'null'}]
    assert catalog['local_options_start']['annotations']['readOnlyHint'] is False
    assert catalog['local_options_preflight']['annotations']['readOnlyHint'] is True
    snapshot = catalog['local_options_account_snapshot']
    assert snapshot['annotations']['readOnlyHint'] is True
    assert snapshot['inputSchema']['properties']['refresh']['type'] == 'boolean'
    assert snapshot['inputSchema']['properties']['refresh']['default'] is False
    assert snapshot['inputSchema']['additionalProperties'] is False
    for name in ('workspace','market_history','import_history','import_reference','order_identity','funnel'):
        assert catalog['local_options_'+name]['annotations']['readOnlyHint'] is True
    assert 'Risk' in init['instructions']
    service.start.assert_not_awaited()


@pytest.mark.parametrize('name,method,path', [
    ('account_reconciliation', 'GET', '/accounts/current/reconciliation'),
    ('reconcile_account', 'POST', '/accounts/current/reconcile'),
])
def test_removed_account_reconciliation_has_no_mcp_or_rest_entry(client, name, method, path):
    browser, service = client
    assert call(browser, name).json()['error']['code'] == -32602
    assert browser.request(method, '/options-api/v1' + path).status_code == 404
    service.guard.current.assert_not_awaited()
    service.start.assert_not_awaited()


def test_execution_instructions_keep_preparation_independent_and_use_current_save_path(client):
    browser, _ = client
    manual = browser.post('/options-api/v1/mcp', json=dict(jsonrpc='2.0', id=1,
        method='initialize', params={})).json()['result']['instructions']
    assert "Use the system's current bound account; do not ask the user to select it again" in manual
    assert 'Research, imports, drafts, model valuation and pricing preparation do not require account_readiness,' in manual
    assert 'The standalone account-reconciliation tools and routes have been removed; never require that step.' in manual
    assert 'refresh=true collects Account evidence without activation or execution authority. It is not a prerequisite.' in manual
    assert 'The save_plan path does not require review_plan, prepare_plan or confirm_plan.' in manual
    assert 'OptionPlanSpec is account-independent' in manual
    assert 'no execution_target, generation or broker contract bindings' in manual
    assert 'separate OptionExecutionSpec retained by that round' in manual
    assert 'A Runner reconnect never invalidates the plan' in manual
    assert 'no old plan/account generation equality is an entry prerequisite' in manual
    assert 'extended-hours underlying observations plus native' in manual
    assert 'After open, revalidate against actual current option quotes' in manual
    assert 'ati-shared-sdk/docs/options/mcp-operating-contract.md' in manual
    assert 'Use context/capabilities/limits, then preflight for EVERY selected basket' not in manual


@pytest.mark.parametrize('refresh', [False, True])
def test_native_account_snapshot_preserves_current_scope_and_observation_clocks(client, refresh):
    from ati_shared_sdk.common.options.models import ExecutionTarget
    browser, service = client
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='current-account',
        profile_id='current-profile', expected_generation=39)
    observation = dict(execution_target=target.model_dump(mode='json'), as_of='2026-10-23T12:00:00Z',
        received_at='2026-10-23T12:00:01Z', quality_reasons=['SOURCE_STALE'])
    snapshot = N(observation=N(execution_target=target), model_dump=lambda **kw: dict(observation=observation))
    service.guard.current.return_value = target
    service.account = N(snapshot=AsyncMock(return_value=snapshot))
    service.risk = N(activate_account=AsyncMock())
    result = call(browser, 'account_snapshot', dict(refresh=True) if refresh else {}).json()['result']['structuredContent']
    assert result['ok'] and result['data']['snapshot']['observation'] == observation
    assert result['data']['execution_authority'] is False
    assert result['data']['refresh_requested'] is refresh
    service.account.snapshot.assert_awaited_once_with(target, refresh=refresh)
    service.risk.activate_account.assert_not_awaited()
    service.start.assert_not_awaited()


def test_native_account_snapshot_rejects_context_drift_and_preserves_native_refusal(client):
    from ati_shared_sdk.common.options.models import ExecutionTarget
    browser, service = client
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='current-account',
        profile_id='current-profile', expected_generation=39)
    changed = target.model_copy(update={'expected_generation': 40})
    service.guard.current.side_effect = [target, changed]
    service.account = N(snapshot=AsyncMock(return_value=N(observation=N(execution_target=target))))
    result = call(browser, 'account_snapshot', dict(refresh=True)).json()['result']['structuredContent']
    assert result['data']['error']['code'] == 'EXECUTION_TARGET_CHANGED'
    service.guard.current.side_effect = None
    service.guard.current.return_value = target
    service.account.snapshot.side_effect = OptionDomainError('BROKER_CONNECTION_UNAVAILABLE', 'Native read failed.', status=503)
    result = call(browser, 'account_snapshot', dict(refresh=True)).json()['result']['structuredContent']
    assert not result['ok'] and result['http_status'] == 503
    assert result['data']['error']['code'] == 'BROKER_CONNECTION_UNAVAILABLE'
    assert call(browser, 'account_snapshot', dict(account_id='another')).json()['error']['code'] == -32602
    assert call(browser, 'account_snapshot', dict(refresh='true')).json()['error']['code'] == -32602
    service.start.assert_not_awaited()


def test_preparation_workspace_and_history_keep_the_original_scope_and_queries(client, monkeypatch):
    browser, service = client
    workspace = AsyncMock(return_value=dict(basis='RETAINED_PLAN', execution_authority=False))
    history = AsyncMock(return_value=dict(bars=[], complete=False, next_cursor='retained-next', coverage='PARTIAL'))
    monkeypatch.setattr('src.options_service.application.workspace_page',workspace)
    monkeypatch.setattr('src.options_service.application.history_page',history)
    result=call(browser,'workspace',dict(basket_id='owned',plan_id='plan')).json()['result']['structuredContent']
    assert result['ok'] and result['data']['basis']=='RETAINED_PLAN'
    workspace.assert_awaited_once_with(service,'owned','alice','plan')
    query=dict(basket_id='owned',draft_version=3,history_date='2026-10-16',timeframe='5Min',limit=50,cursor='original-cursor')
    result=call(browser,'market_history',query).json()['result']['structuredContent']
    assert result['ok'] and result['data']['next_cursor']=='retained-next' and not result['data']['complete']
    args=history.await_args.args
    assert args[:3]==(service,'owned','alice')
    assert args[3].model_dump(mode='json')=={k:v for k,v in dict(plan_id=None,time_from=None,time_to=None,**query).items() if k!='basket_id'}
    history.side_effect=OptionDomainError('BASKET_NOT_FOUND','Not owned',status=404)
    refused=call(browser,'market_history',query).json()['result']['structuredContent']
    assert not refused['ok'] and refused['http_status']==404
    service.start.assert_not_awaited()


@pytest.mark.parametrize('window,code', [
    (dict(history_date='2026-10-26', time_from='2026-10-26T13:30:00Z', time_to='2026-10-26T13:40:00Z'), 'CHART_WINDOW_INVALID'),
    (dict(time_from='2026-10-26T13:30:00Z'), 'CHART_WINDOW_INVALID'),
    (dict(time_to='2026-10-26T13:40:00Z'), 'CHART_WINDOW_INVALID'),
    (dict(time_from='13:30', time_to='13:40'), 'TIME_INVALID'),
    (dict(time_from='2026-10-26T13:40:00Z', time_to='2026-10-26T13:30:00Z'), 'CHART_WINDOW_INVALID'),
    (dict(time_from='2026-10-26T13:30:00Z', time_to='2026-10-27T13:30:01Z'), 'CHART_WINDOW_INVALID'),
])
def test_history_window_errors_are_validation_before_dispatch(client, monkeypatch, window, code):
    browser, service = client
    history = AsyncMock()
    monkeypatch.setattr('src.options_service.application.history_page', history)
    response = call(browser, 'market_history', dict(basket_id='owned', draft_version=3, **window)).json()['result']
    assert response['isError'] is True
    assert response['structuredContent']['http_status'] == 422
    assert response['structuredContent']['data']['error']['code'] == code
    assert 'LOCAL_COMMAND_OUTCOME_UNKNOWN' not in str(response)
    history.assert_not_awaited()
    service.guard.current.assert_not_awaited()
    service.start.assert_not_awaited()


@pytest.mark.parametrize('window', [
    {}, dict(history_date='2026-10-26'),
    dict(time_from='2026-10-26T13:30:00Z', time_to='2026-10-26T13:40:00Z'),
])
def test_valid_history_windows_dispatch_unchanged_and_preserve_owner_refusal(client, monkeypatch, window):
    browser, service = client
    history = AsyncMock(return_value=dict(bars=[], coverage='PARTIAL'))
    monkeypatch.setattr('src.options_service.application.history_page', history)
    arguments = dict(basket_id='owned', plan_id='plan', **window)
    result = call(browser, 'market_history', arguments).json()['result']['structuredContent']
    assert result['ok'] and result['http_status'] == 200
    args = history.await_args.args
    assert args[:3] == (service, 'owned', 'alice')
    assert all(args[3].model_dump(mode='json')[key] == value for key,value in window.items())
    history.side_effect = OptionDomainError('BASKET_NOT_FOUND', 'Not owned', status=404)
    refused = call(browser, 'market_history', arguments).json()['result']['structuredContent']
    assert not refused['ok'] and refused['http_status'] == 404
    assert refused['data']['error']['code'] == 'BASKET_NOT_FOUND'


def test_history_tool_explains_mutually_exclusive_windows(client):
    browser, _ = client
    result = browser.post('/options-api/v1/mcp', json=dict(jsonrpc='2.0', id=1, method='tools/list')).json()
    tool = next(item for item in result['result']['tools'] if item['name'] == 'local_options_market_history')
    assert 'never combine' in tool['description']
    assert 'both time_from and time_to' in tool['description']
    assert 'UTC RFC3339' in tool['description']


def test_import_preparation_reads_reuse_review_binding_and_original_references(client, monkeypatch):
    browser, service = client
    service.imports=object()
    service.repository=object()
    history=AsyncMock(return_value=dict(bars=[],coverage='NONE',complete=True,next_cursor=None))
    reference=AsyncMock(return_value=dict(basis='FROZEN_RESEARCH_NOT_EXECUTABLE',items=[]))
    monkeypatch.setattr('src.options_service.application.import_history_page',history)
    monkeypatch.setattr('src.options_service.cloud_catalog.OptionsCloudCatalog',lambda *args: N(reference=reference))
    query=dict(import_id='packet',selection_id='selection',contract_id='contract',history_date='2026-10-16',limit=50)
    result=call(browser,'import_history',query).json()['result']['structuredContent']
    assert result['ok'] and result['data']['bars']==[] and result['data']['coverage']=='NONE'
    args=history.await_args.args
    assert args[:4]==(service,service.imports,'packet','alice')
    assert args[4].selection_id=='selection' and args[4].contract_id=='contract' and args[4].limit==50
    result=call(browser,'import_reference',dict(import_id='packet')).json()['result']['structuredContent']
    assert result['ok'] and result['data']['basis']=='FROZEN_RESEARCH_NOT_EXECUTABLE'
    reference.assert_awaited_once_with('packet','alice')
    service.start.assert_not_awaited()


@pytest.mark.parametrize('name,arguments',[
    ('workspace',dict(basket_id='owned')),
    ('market_history',dict(basket_id='owned',draft_version=1,limit=501)),
    ('market_history',dict(basket_id='owned',draft_version=1,timeframe='tick')),
    ('import_history',dict(import_id='packet',selection_id='selection',history_date='2026-10-16')),
    ('import_reference',dict(import_id='packet',subject='other')),
])
def test_preparation_reads_reject_incomplete_or_unbounded_arguments(client,name,arguments):
    browser, service=client
    assert call(browser,name,arguments).json()['error']['code']==-32602
    assert not mcp_write_required(dict(method='tools/call',params=dict(name='local_options_'+name)))
    service.start.assert_not_awaited()


def test_owned_reads_reuse_rest_subject_and_preserve_business_refusal(client):
    browser, service = client
    result = call(browser,'basket',dict(basket_id='owned',observe_binding=True)).json()['result']
    assert result['structuredContent']['data']['basket_id'] == 'owned'
    service.read.assert_awaited_once_with('owned','alice')
    service.read.side_effect = OptionDomainError('BASKET_NOT_FOUND','Not owned',status=404)
    result = call(browser,'basket',dict(basket_id='other',observe_binding=True)).json()['result']
    assert result['isError'] is True
    assert result['structuredContent']['data']['error']['code'] == 'BASKET_NOT_FOUND'


@pytest.mark.parametrize('arguments', [dict(basket_id='../accounts/current'),
    dict(basket_id='owned',subject='other'), dict(basket_id='owned',body={})])
def test_read_rejects_path_injection_identity_override_and_extra_body(client, arguments):
    browser, service = client
    assert call(browser,'basket',arguments).json()['error']['code'] == -32602
    service.read.assert_not_awaited()


def test_archive_reuses_owned_repository_cas_and_retains_active_round_refusal(client):
    browser, service = client
    service.repository = N(archive=AsyncMock(return_value=dict(status='ARCHIVED', resource_version=8)))
    body = dict(expected_version=7, restore=False)
    result = call(browser,'archive_basket',dict(basket_id='owned',body=body,idempotency_key='archive-once')).json()['result']
    assert result['structuredContent']['data']['status'] == 'ARCHIVED'
    args = service.repository.archive.await_args.args
    assert args[0] == 'owned' and args[1].model_dump() == body
    assert args[2:] == ('alice','archive-once')
    service.repository.archive.side_effect = OptionDomainError('BASKET_ACTIVE','Active round must finish.',status=409)
    refused = call(browser,'archive_basket',dict(basket_id='owned',body=body,idempotency_key='archive-active')).json()['result']
    assert refused['isError'] and refused['structuredContent']['http_status'] == 409
    assert mcp_write_required(dict(method='tools/call',params=dict(name='local_options_archive_basket')))
    service.start.assert_not_awaited()


def test_confirm_reuses_exact_cas_review_hash_and_stable_command_key(client):
    browser, service = client
    body = dict(expected_version=7,review_id='a'*64,review_hash='b'*64)
    result = call(browser,'confirm_plan',dict(basket_id='owned',body=body,idempotency_key='same-command')).json()['result']
    assert result['isError'] is False
    args = service.confirm.call_args.args
    assert args[0] == 'owned' and args[1].model_dump() == body
    assert args[2:] == ('alice','same-command')
    assert call(browser,'confirm_plan',dict(basket_id='owned',body=body)).json()['error']['code'] == -32602
    assert service.confirm.await_count == 1


def test_start_forwards_only_the_exact_confirmed_plan_and_does_not_confirm(client):
    browser, service = client
    body = dict(expected_version=7,plan_hash='a'*64,trade_date='2026-10-20',
        execution_target=dict(broker='ALPACA',environment='PAPER',account_id='synthetic',
            profile_id='synthetic-profile',expected_generation=3))
    result = call(browser,'start',dict(basket_id='owned',body=body,idempotency_key='stable-start')).json()['result']
    assert result['structuredContent']['data']['round_id'] == 'round'
    args = service.start.call_args.args
    assert args[0] == 'owned' and args[1].model_dump() == body
    assert args[2:] == ('alice','stable-start')
    service.confirm.assert_not_awaited()


def test_command_notifications_never_dispatch(client):
    browser, service = client
    assert call(browser,'confirm_plan',dict(basket_id='owned'),identity=None).status_code == 400
    service.confirm.assert_not_awaited()


@pytest.mark.parametrize('name,write', [('local_options_preflight',False),('local_options_baskets',False),
    ('local_options_review_plan',True),('local_options_start',True),('invented',True)])
def test_gateway_admission_uses_server_registry_not_caller_hints(name,write):
    assert mcp_write_required(dict(method='tools/call',params=dict(name=name,readOnly=True))) is write


def test_unknown_child_outcome_does_not_retry_or_leak_exception(client):
    browser, service = client
    service.confirm.side_effect = RuntimeError('password=private-internal-data')
    result = call(browser,'confirm_plan',dict(basket_id='owned',body=dict(
        expected_version=1,review_id='a'*64,review_hash='b'*64),idempotency_key='stable'))
    assert result.json()['result']['structuredContent']['error']['code'] == 'LOCAL_COMMAND_OUTCOME_UNKNOWN'
    assert 'private-internal-data' not in result.text
    assert service.confirm.await_count == 1


def test_native_journal_sync_is_bounded_and_has_no_order_authority(client):
    from ati_shared_sdk.common.options.models import ExecutionTarget
    from ati_shared_sdk.common.options.broker_journal import JournalSyncReceipt
    browser,service=client
    target=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='synthetic',profile_id='profile',expected_generation=19)
    service.guard.current.return_value=target
    service.orders=N(sync_events=AsyncMock(return_value=JournalSyncReceipt(context=target,consumed_sequence=100,
        observed_runner_head=120,has_more=True,replayed_receipts=0,unresolved_receipts=0,replay_sequence=0)))
    arguments=dict(body=dict(context=target.model_dump(mode='json')),idempotency_key='observe-events-1')
    value=call(browser,'sync_journal',arguments).json()['result']['structuredContent']
    assert value['ok'] and value['data']['execution_authority'] is False
    assert value['data']['progress']['has_more'] is True
    service.orders.sync_events.assert_awaited_once_with(target)
    service.start.assert_not_awaited()
    service.confirm.assert_not_awaited()
    arguments['body']['after_sequence']=120
    assert call(browser,'sync_journal',arguments).json()['error']['code']==-32602


def test_issue_review_and_retest_schema_cannot_accept_claimed_passes(client,monkeypatch):
    browser,service=client
    from ati_shared_sdk.common.options.models import ExecutionTarget
    service.guard.current.return_value=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='paper-fixture',profile_id='profile',expected_generation=1)
    service.repository=object()
    page=AsyncMock(return_value=dict(execution_review=dict(issues=[],execution_authority=False)))
    monkeypatch.setattr('src.options_service.funnel_review.funnel_period_page',page)
    read=call(browser,'execution_issues',dict(trade_date='2026-10-23')).json()['result']['structuredContent']
    assert read['ok'] and read['data']==dict(issues=[],execution_authority=False)
    catalog=browser.post('/options-api/v1/mcp',json=dict(jsonrpc='2.0',id=1,method='tools/list')).json()['result']['tools']
    schema=next(t for t in catalog if t['name']=='local_options_record_issue_retest')['inputSchema']
    assert 'verification_status' not in schema['properties']['body']['properties']
    assert not Draft202012Validator(schema).is_valid(dict(body=dict(issue_id='greeks',round_id='round',note='Try a false pass',verification_status='PAPER_RECOVERY_PASSED'),idempotency_key='test'))
    service.start.assert_not_awaited()
    service.confirm.assert_not_awaited()
