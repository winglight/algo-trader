"""Unknown/stale permission evidence must not be reported as current denial."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.account_views import account_capabilities


def setup():
    fixture=json.loads((Path(__file__).resolve().parents[2]/'data/options/acceptance/fixtures/local-preflight-chain.json').read_text())
    target=ExecutionTarget.model_validate(fixture['spec']['execution_target']);now=datetime.now(timezone.utc)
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
    assert result['structures'][0]['capability_ready'] is False
    assert result['structures'][0]['reason_codes']==['CAPABILITY_EVIDENCE_UNAVAILABLE']
    assert result['account']['error_code']==('ACCOUNT_EVIDENCE_TRANSPORT_UNAVAILABLE' if failure=='transport' else 'CAPABILITY_EXPIRED')


@pytest.mark.asyncio
async def test_actual_current_denied_permission_remains_denied():
    service,permissions,account=setup();account.permits_structure=lambda shape:False
    account.trading_permission_available=False;permissions['trading_entitlement']='DENIED'
    with patch('src.options_service.account_views.dataclass_to_payload',lambda value:value),patch('ati_shared_sdk.common.options.market_reads.select_option_feed',return_value='OPRA'):
        result=await account_capabilities(service)
    assert result['account']['state']=='CURRENT'
    assert result['structures'][0]['reason_codes']==['ACCOUNT_PERMISSION_DENIED','TRADING_ENTITLEMENT_DENIED']
    assert result['entry_authorized'] is False
