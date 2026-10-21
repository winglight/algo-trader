"""The bound login supplies request-scoped trust, including after a Local restart."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exchange import sign_selection_bundle
from ati_shared_sdk.common.options.models import ExecutionTarget, SelectionBundlePayload
from src.options_service.cloud_catalog import OptionsCloudCatalog
from src.options_service.imports import LocalImportService


def fixture():
    key=Ed25519PrivateKey.generate()
    scope=dict(tenant_id='tenant',owner_user_id='owner',instance_id='local',environment='PAPER',audience='research-audience',
        issuer='studio',kid='key',public_key_pem=key.public_key().public_bytes(serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo).decode())
    selection=json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())['selection']
    selection.update(target_at=None,view=None)
    selection['content_hash']=content_hash('OptionSelection',selection)
    # Use an original clock before this golden fixture's economic expiry.
    now=datetime(2026,10,5,14,tzinfo=timezone.utc)
    raw=dict(schema='options.exchange/1.0',kind='SELECTION_BUNDLE',bundle_id='bundle',iss='studio',aud=scope['audience'],
        tenant_id='tenant',instance_id='local',environment='PAPER',jti='delivery',iat=int(now.timestamp()),nbf=int(now.timestamp()),
        exp=int((now+timedelta(minutes=5)).timestamp()),payload_hash='0'*64,selections=[selection],rights=dict(
            license_reference='rights',purpose='LOCAL_REVIEW',exported_fields=['selections'],retain_until=utc_string(now+timedelta(days=1)),raw_market_data_included=False))
    raw['payload_hash']=content_hash('SelectionBundlePayload',raw)
    signed=sign_selection_bundle(SelectionBundlePayload.model_validate(raw),private_key=key,kid='key',request_id='request')
    return scope,signed,now


@pytest.mark.asyncio
async def test_bound_login_download_verifies_signature_without_installing_global_trust(monkeypatch):
    scope,signed,now=fixture(); seen=[]; received=[]
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='paper',profile_id='ibkr_paper',expected_generation=1)
    importer=LocalImportService(N(sessions=N()),verifier=None,market=N(),guard=N(current=AsyncMock(return_value=target),guard=AsyncMock()),feed=None)
    def upstream(request):
        assert request.headers['authorization']=='Bearer bound'
        seen.append(request.url.path)
        if request.url.path.endswith('/local-import-context'):
            assert dict(request.url.params)==dict(instance_id='local',environment='PAPER')
            return httpx.Response(200,json=scope)
        if request.method=='POST':return httpx.Response(202,json=dict(resource_id='bundle'))
        if request.url.path.endswith('/download'):return httpx.Response(200,json=signed.model_dump(mode='json'))
        return httpx.Response(200,json=dict(state='AVAILABLE'))
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(upstream),**kwargs))
    async def receive(self,request,subject,command):
        self.verifier.clock=lambda:now
        payload=self.verifier.verify(request.envelope)
        received.append(dict(envelope=request.envelope.model_dump(mode='json'),cloud_trust=self.cloud_trust))
        assert subject=='local-user' and payload.instance_id=='local'
        return dict(import_id='received')
    monkeypatch.setattr(LocalImportService,'receive',receive)
    catalog=OptionsCloudCatalog(importer.repository,importer,{'x-ati-cloud-gateway-url':'https://gateway.test','x-ati-cloud-authorization':'Bearer bound',
        'x-ati-local-instance-id':'local','x-ati-local-cloud-user-id':'owner','x-ati-local-cloud-tenant-id':'tenant'})
    assert await catalog.import_selection('selection','local-user')==dict(import_id='received')
    assert importer.verifier is None and importer.cloud_trust is None
    assert len(seen)==4 and received[0]['cloud_trust']['gateway_url']=='https://gateway.test'
    # A restarted review worker reconstructs trust from checksummed retained metadata.
    monkeypatch.setattr('ati_shared_sdk.common.options.exchange.datetime',N(now=lambda tz:now))
    assert importer.verify_retained(received[0]).instance_id=='local'
    broken={**received[0], 'cloud_trust':{**scope,'environment':'LIVE'}}
    with pytest.raises(OptionDomainError,match='EXCHANGE_AUDIENCE_MISMATCH'):
        importer.verify_retained(broken)


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value',[('owner_user_id','other'),('tenant_id','other'),('instance_id','other'),('environment','LIVE')])
async def test_changed_cloud_binding_or_environment_refuses_before_bundle_creation(monkeypatch,field,value):
    scope,_,_=fixture(); scope[field]=value
    target=N(environment='PAPER')
    importer=LocalImportService(N(sessions=N()),verifier=None,market=N(),guard=N(current=AsyncMock(return_value=target),guard=AsyncMock()),feed=None)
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
    assert importer.verifier is None


def test_uploaded_envelope_cannot_supply_its_own_cloud_trust():
    from pydantic import ValidationError
    from src.options_service.imports import ReceiveImport
    scope,signed,_=fixture()
    with pytest.raises(ValidationError):
        ReceiveImport.model_validate(dict(envelope=signed.model_dump(mode='json'),cloud_trust=scope))


@pytest.mark.asyncio
async def test_unpaired_direct_file_reception_stays_closed():
    from src.options_service.imports import ReceiveImport
    _,signed,_=fixture()
    importer=LocalImportService(N(sessions=N()),verifier=None,market=None,guard=None,feed=None)
    with pytest.raises(OptionDomainError,match='EXCHANGE_UNCONFIGURED'):
        await importer.receive(ReceiveImport(envelope=signed),'owner','command')
