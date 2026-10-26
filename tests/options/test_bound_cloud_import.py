"""The bound login supplies request-scoped trust, including after a Local restart."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import httpx
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exchange import SelectionDelivery
from ati_shared_sdk.common.options.models import SelectionBundlePayload
from src.options_service.cloud_catalog import OptionsCloudCatalog
from src.options_service.imports import LocalImportService


def fixture():
    scope=dict(tenant_id='tenant',owner_user_id='owner',instance_id='local',environment='PAPER',audience='research-audience')
    selection=json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())['selection']
    selection.update(target_at=None,view=None)
    selection['content_hash']=content_hash('OptionSelection',selection)
    # Use an original clock before this golden fixture's economic expiry.
    now=datetime(2026,10,5,14,tzinfo=timezone.utc)
    raw=dict(schema='options.exchange/2.0',kind='SELECTION_BUNDLE',bundle_id='bundle',iss='studio',aud=scope['audience'],
        tenant_id='tenant',instance_id='local',environment='PAPER',jti='delivery',iat=int(now.timestamp()),nbf=int(now.timestamp()),
        exp=int((now+timedelta(minutes=5)).timestamp()),payload_hash='0'*64,selections=[selection])
    raw['payload_hash']=content_hash('SelectionBundlePayload',raw)
    delivery=SelectionDelivery(payload=SelectionBundlePayload.model_validate(raw),request_id='request')
    return scope,delivery,now


@pytest.mark.asyncio
async def test_bound_login_download_verifies_content_without_installing_global_trust(monkeypatch):
    scope,delivery,now=fixture(); seen=[]; received=[]
    importer=LocalImportService(N(sessions=N()),reader=None,market=N(),guard=N(current=AsyncMock(side_effect=RuntimeError('broker offline')),guard=AsyncMock(side_effect=RuntimeError('broker offline'))),feed=None)
    def upstream(request):
        assert request.headers['authorization']=='Bearer bound'
        seen.append(request.url.path)
        if request.url.path.endswith('/local-import-context'):
            assert dict(request.url.params)==dict(instance_id='local',environment='PAPER')
            return httpx.Response(200,json=scope)
        if request.method=='POST':return httpx.Response(202,json=dict(resource_id='bundle'))
        if request.url.path.endswith('/download'):return httpx.Response(200,json=delivery.model_dump(mode='json'))
        return httpx.Response(200,json=dict(state='AVAILABLE'))
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(upstream),**kwargs))
    async def receive(self,request,subject,command):
        self.reader.clock=lambda:now
        payload=self.reader.read(request.delivery)
        received.append(dict(delivery=request.delivery.model_dump(mode='json'),cloud_scope=self.cloud_scope))
        assert subject=='local-user' and payload.instance_id=='local'
        return dict(import_id='received')
    monkeypatch.setattr(LocalImportService,'receive',receive)
    catalog=OptionsCloudCatalog(importer.repository,importer,{'x-ati-cloud-gateway-url':'https://gateway.test','x-ati-cloud-authorization':'Bearer bound',
        'x-ati-local-instance-id':'local','x-ati-local-cloud-user-id':'owner','x-ati-local-cloud-tenant-id':'tenant'})
    assert await catalog.import_selection('selection','local-user')==dict(import_id='received')
    importer.guard.current.assert_not_awaited()
    importer.guard.guard.assert_not_awaited()
    assert importer.reader is None and importer.cloud_scope is None
    assert len(seen)==4 and received[0]['cloud_scope']['gateway_url']=='https://gateway.test'
    # A restarted review worker reconstructs trust from checksummed retained metadata.
    monkeypatch.setattr('ati_shared_sdk.common.options.exchange.datetime',N(now=lambda tz:now))
    assert importer.read_retained(received[0]).instance_id=='local'
    broken={**received[0], 'cloud_scope':{**scope,'environment':'LIVE'}}
    with pytest.raises(OptionDomainError,match='EXCHANGE_AUDIENCE_MISMATCH'):
        importer.read_retained(broken)


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value',[('owner_user_id','other'),('tenant_id','other'),('instance_id','other'),('environment','LIVE')])
async def test_changed_cloud_binding_or_environment_refuses_before_bundle_creation(monkeypatch,field,value):
    scope,_,_=fixture(); scope[field]=value
    importer=LocalImportService(N(sessions=N()),reader=None,market=N(),guard=N(current=AsyncMock(side_effect=RuntimeError('broker offline')),guard=AsyncMock(side_effect=RuntimeError('broker offline'))),feed=None)
    seen=[]
    def upstream(request):
        seen.append(request)
        return httpx.Response(200,json=scope)
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(upstream),**kwargs))
    catalog=OptionsCloudCatalog(importer.repository,importer,{'x-ati-cloud-gateway-url':'https://gateway.test','x-ati-cloud-authorization':'Bearer bound',
        'x-ati-local-instance-id':'local','x-ati-local-cloud-user-id':'owner','x-ati-local-cloud-tenant-id':'tenant'})
    with pytest.raises(OptionDomainError,match='CLOUD_BINDING_MISMATCH'):
        await catalog.import_selection('selection','user')
    assert len(seen)==1 and seen[0].method=='GET'
    assert importer.reader is None


def test_uploaded_envelope_cannot_supply_its_own_cloud_scope():
    from pydantic import ValidationError
    from src.options_service.imports import ReceiveImport
    scope,delivery,_=fixture()
    with pytest.raises(ValidationError):
        ReceiveImport.model_validate(dict(delivery=delivery.model_dump(mode='json'),cloud_scope=scope))


def test_obsolete_signed_file_format_is_not_accepted():
    from pydantic import ValidationError
    from src.options_service.imports import ReceiveImport
    with pytest.raises(ValidationError):
        ReceiveImport.model_validate(dict(envelope=dict(jws='obsolete')))
