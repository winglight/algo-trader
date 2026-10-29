"""Unknown/stale permission evidence must not be reported as current denial."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.account_views import account_capabilities


def setup():
    target=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='fixture',profile_id='fixture',expected_generation=1)
    now=datetime.now(timezone.utc)
    adapter=dict(observed_at=utc_string(now-timedelta(seconds=1)),expires_at=utc_string(now+timedelta(seconds=30)),
        discovery={'status':'IMPLEMENTED'},quotes={'status':'IMPLEMENTED'},calendar={'status':'IMPLEMENTED'},
        shapes=[dict(structure='LONG_CALL',route='NATIVE',capability={'status':'IMPLEMENTED'},net_tick='0.01',max_legs=1,max_ratio=1,native_combo=False)])
    permissions=dict(snapshot_at=adapter['observed_at'],valid_until=adapter['expires_at'],readiness_reasons=[],advisory_reasons=[],trading_entitlement='ALLOWED')
    account=N(model_dump=lambda **kwargs:permissions,permits_structure=lambda shape:True,trading_permission_available=True)
    service=N(guard=N(current=AsyncMock(return_value=target),guard=AsyncMock()),account=N(capabilities=AsyncMock(return_value=account)),proposals=N(market=N(capabilities=AsyncMock(return_value=adapter)),feed='OPRA'))
    return service,permissions,account


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',['transport','stale'])
async def test_unavailable_evidence_remains_unknown_without_false_denial(failure):
    service,permissions,account=setup()
    if failure=='transport':service.account.capabilities.side_effect=OptionDomainError('ACCOUNT_EVIDENCE_TRANSPORT_UNAVAILABLE','Unavailable',status=503)
    else:
        permissions['valid_until']=utc_string(datetime.now(timezone.utc)-timedelta(seconds=1))
        account.permits_structure=lambda shape:False;account.trading_permission_available=False;permissions['trading_entitlement']='DENIED'
    with patch('src.options_service.account_views.dataclass_to_payload',lambda value:value),patch('ati_shared_sdk.common.options.market_reads.select_option_feed',return_value='OPRA'):
        result=await account_capabilities(service)
    assert result['entry_authorized'] is False
    assert result['structures'][0]['capability_ready'] is True
    assert result['structures'][0]['reason_codes']==[]
    assert result['account']['error_code']==('ACCOUNT_EVIDENCE_TRANSPORT_UNAVAILABLE' if failure=='transport' else 'CAPABILITY_EXPIRED')


@pytest.mark.asyncio
async def test_account_shell_skips_remote_permissions_without_fabricating_evidence():
    service, _, _ = setup()
    with patch('src.options_service.account_views.dataclass_to_payload', lambda value: value), patch(
            'ati_shared_sdk.common.options.market_reads.select_option_feed', return_value='OPRA'):
        result = await account_capabilities(service, include_permissions=False)
    service.account.capabilities.assert_not_awaited()
    service.proposals.market.capabilities.assert_awaited_once()
    assert result['account'] == dict(state='NOT_REQUESTED', error_code=None,
        observed_at=None, expires_at=None, evidence=None)
    assert result['adapter']['state'] == 'CURRENT'
    assert result['entry_authorized'] is False


@pytest.mark.asyncio
async def test_current_broker_denial_is_displayed_without_blocking_route():
    service,permissions,account=setup();account.permits_structure=lambda shape:False
    account.trading_permission_available=False;permissions['trading_entitlement']='DENIED'
    with patch('src.options_service.account_views.dataclass_to_payload',lambda value:value),patch('ati_shared_sdk.common.options.market_reads.select_option_feed',return_value='OPRA'):
        result=await account_capabilities(service)
    assert result['account']['state']=='CURRENT'
    assert result['account']['evidence']['trading_entitlement']=='DENIED'
    assert result['structures'][0]['reason_codes']==[]
    assert result['entry_authorized'] is False



@pytest.mark.asyncio
@pytest.mark.parametrize('structure', ['LONG_CALL', 'PUT_DEBIT_VERTICAL', 'IRON_CONDOR'])
async def test_adapter_support_never_claims_funding_or_start_eligibility(structure):
    service, _, _ = setup()
    service.proposals.market.capabilities.return_value['shapes'][0].update(
        structure=structure, max_legs=4 if structure=='IRON_CONDOR' else 2, native_combo=True)
    # A capability read has no plan or funding policy. Do not substitute the
    # four-structure fallback allowlist for an account-specific policy.
    service.risk=N(prepare=AsyncMock(),evaluate=AsyncMock())
    with patch('src.options_service.account_views.dataclass_to_payload', lambda value:value), patch(
            'ati_shared_sdk.common.options.market_reads.select_option_feed', return_value='OPRA'):
        result=await account_capabilities(service)
    shape=result['structures'][0]
    assert shape['capability_ready'] is True and shape['reason_codes']==[]
    for scope in (result,shape):
        assert scope['capability_scope']=='ADAPTER_ONLY'
        assert scope['funding_model_state']=='NOT_EVALUATED'
        assert scope['start_eligibility']=='NOT_EVALUATED'
    assert 'FUNDING_MODEL_SCOPE' in result['unverified']
    assert result['entry_authorized'] is False
    service.risk.prepare.assert_not_awaited()
    service.risk.evaluate.assert_not_awaited()


def test_real_mcp_capabilities_roundtrip_keeps_scope_fields_and_validates_output():
    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator
    from ati_shared_sdk.common.http_security import create_access_token
    from src.options_service.application import create_app
    service, _, _ = setup()
    app=create_app(service,jwt_secret='isolated-test-secret',worker_enabled=False)
    token=create_access_token('alice',secret='isolated-test-secret',expire_minutes=5,roles=['admin'])
    client=TestClient(app,headers={'Authorization':'Bearer '+token})
    catalog=client.post('/options-api/v1/mcp',json=dict(jsonrpc='2.0',id=1,method='tools/list')).json()['result']['tools']
    with patch('src.options_service.account_views.dataclass_to_payload',lambda value:value),patch(
            'ati_shared_sdk.common.options.market_reads.select_option_feed',return_value='OPRA'):
        result=client.post('/options-api/v1/mcp',json=dict(jsonrpc='2.0',id=2,method='tools/call',
            params=dict(name='local_options_capabilities',arguments={}))).json()['result']['structuredContent']
    Draft202012Validator(next(t for t in catalog if t['name']=='local_options_capabilities')['outputSchema']).validate(result)
    assert result['ok'] is True
    assert result['data']['capability_scope']=='ADAPTER_ONLY'
    assert result['data']['structures'][0]['funding_model_state']=='NOT_EVALUATED'
    assert result['data']['start_eligibility']=='NOT_EVALUATED'
