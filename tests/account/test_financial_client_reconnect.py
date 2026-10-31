"""Cached financial evidence retains its original source after native reconnects."""
from datetime import datetime,timezone
import httpx
import pytest
from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from tests.risk_service.test_settings_backed_admission import snapshot

@pytest.mark.asyncio
@pytest.mark.parametrize('feature',['snapshot','capabilities'])
@pytest.mark.parametrize('foreign',[False,True])
async def test_financial_client_uses_ledger_identity_not_connection_labels(feature,foreign):
    proof=snapshot(now=datetime.now(timezone.utc))
    original=proof.observation.execution_target
    current=original.model_copy(update={'profile_id':'reconnected','expected_generation':92,
        **({'account_id':'foreign-account'} if foreign else {})})
    payload=(proof if feature=='snapshot' else proof.capabilities).model_dump(mode='json')
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,json=payload)),base_url='http://account') as http:
        client=OptionAccountClient('http://account',service_token='trusted-service',client=http)
        if foreign:
            with pytest.raises(OptionDomainError):await getattr(client,feature)(current)
        else:
            result=await getattr(client,feature)(current)
            assert result.model_dump(mode='json')==payload
