import asyncio
import json
import httpx
import pytest
from ati_shared_sdk.common.http_security import verify_token
from src.copilot_service.native_spec import NativeSpecClient
from src.copilot_service.repository import CopilotError


def test_native_identity_exchange_preserves_binding_and_has_no_retry():
    seen=[]
    async def resolve():return 'http://native-proxy'
    def failure(request):
        seen.append(request)
        claims=verify_token(request.headers['authorization'].removeprefix('Bearer '),'fixture-secret')
        assert claims['sub']=='local-owner' and claims['roles']==['reader']
        assert 'x-ati-cloud-authorization' not in request.headers
        assert json.loads(request.content)['productBinding']=={'installationId':'fixture'}
        raise httpx.ReadTimeout('Synthetic unknown response',request=request)
    client=NativeSpecClient(resolve,'fixture-secret',transport=httpx.MockTransport(failure))
    with pytest.raises(CopilotError,match='COPILOT_ADOPTION_OUTCOME_UNKNOWN'):
        asyncio.run(client.adopt({'requestId':'same-key'},username='local-owner',roles=['reader'],expected_binding={'installationId':'fixture'}))
    assert len(seen)==1


@pytest.mark.parametrize('response,code',[
    (httpx.Response(403,json={'detail':{'code':'PRODUCT_NOT_ENTITLED'}}),'PRODUCT_NOT_ENTITLED'),
    (httpx.Response(200,text='{broken',headers={'Content-Type':'application/json'}),'COPILOT_ADOPTION_OUTCOME_UNKNOWN'),
    (httpx.Response(200,json={'ok':True}),'COPILOT_ADOPTION_OUTCOME_UNKNOWN')])
def test_refusal_and_unconfirmed_receipts_are_not_success(response,code):
    async def resolve():return 'http://native-proxy'
    client=NativeSpecClient(resolve,'fixture-secret',transport=httpx.MockTransport(lambda request:response))
    with pytest.raises(CopilotError,match=code):
        asyncio.run(client.adopt({},username='owner',roles=[],expected_binding={}))
