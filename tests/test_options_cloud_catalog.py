"""The normal saved-selection import waits for signing through Gateway SSE."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.options_service.cloud_catalog import OptionsCloudCatalog


@pytest.mark.asyncio
async def test_saved_selection_waits_for_signing_as_event_stream(monkeypatch):
    seen=[]
    def upstream(request):
        seen.append(request.url.path)
        assert request.headers['authorization']=='Bearer bound-cloud-user'
        if request.method=='POST':
            return httpx.Response(202,json={'resource_id':'packet'})
        if request.url.path.endswith('/events'):
            assert request.headers['accept']=='text/event-stream'
            return httpx.Response(200,headers={'Content-Type':'text/event-stream'},
                content=b'event: bundle.delivery\ndata: {"payload_summary":{"state":"AVAILABLE"}}\n\n')
        if request.url.path.endswith('/download'):
            return httpx.Response(200,json=dict(transport_version='1.0',content_type='application/ati-options+json',
                jws='transport-only-test',request_id='signed-request'))
        return httpx.Response(200,json={'state':'QUEUED'})
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(upstream),**kwargs))
    importer=SimpleNamespace(verifier=SimpleNamespace(audience=SimpleNamespace(instance_id='local',environment='PAPER')),receive=AsyncMock(return_value={'import_id':'received'}))
    catalog=OptionsCloudCatalog(None,importer,{'x-ati-cloud-gateway-url':'http://cloud-gateway:8200','x-ati-cloud-authorization':'Bearer bound-cloud-user'})
    assert await catalog.import_selection('selection','local-user')=={'import_id':'received'}
    assert len(seen)==4
    assert importer.receive.await_args.args[1]=='local-user'
