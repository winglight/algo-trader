from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as N

import httpx
import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.cloud_catalog import OptionsCloudCatalog


def catalog(monkeypatch,pages,imported):
    requests,queries=[],[]
    class Session:
        async def execute(self,sql,params):
            queries.append((sql,params))
            identities={value for name,value in params.items() if name.startswith('id')}
            return N(mappings=lambda:N(all=lambda:[dict(selection_id=identity,**row)
                for identity,row in imported.items() if identity in identities]))
    @asynccontextmanager
    async def sessions():
        yield Session()
    def upstream(request):
        requests.append(request)
        assert request.headers['authorization']=='Bearer bound'
        return httpx.Response(200,json=deepcopy(pages[request.url.params.get('cursor','first')]))
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(upstream),**kwargs))
    return OptionsCloudCatalog(N(sessions=sessions),None,dict(
        **{'x-ati-cloud-gateway-url':'https://cloud.test','x-ati-cloud-authorization':'Bearer bound'})),requests,queries


@pytest.mark.asyncio
async def test_hidden_imported_page_does_not_hide_unimported_next_page(monkeypatch):
    service,requests,queries=catalog(monkeypatch,{
        'first':dict(items=[dict(selection_id='old')],next_cursor='next'),
        'next':dict(items=[dict(selection_id='fresh')],next_cursor='remaining')},
        {'old':dict(import_id='import',status='ACCEPTED',basket_id='basket',basket_status='ARCHIVED')})
    result=await service.listing('owner',limit=20)
    assert [item['selection_id'] for item in result['items']]==['fresh']
    assert result['next_cursor']=='remaining'
    assert result['hidden_imported_count']==result['hidden_archived_count']==1
    assert len(requests)==2
    assert all(params['subject']=='owner' and 'b.subject=i.subject' in sql for sql,params in queries)


@pytest.mark.asyncio
async def test_all_archived_imports_are_explained_and_never_reopened(monkeypatch):
    service,requests,_=catalog(monkeypatch,{'first':dict(items=[dict(selection_id='old')],next_cursor=None)},
        {'old':dict(import_id='import',status='ACCEPTED',basket_id='basket',basket_status='ARCHIVED')})
    hidden=await service.listing('owner')
    assert hidden['items']==[] and hidden['hidden_archived_count']==1
    included=await service.listing('owner',include_imported=True)
    assert included['items'][0]['imported']
    assert included['items'][0]['local_basket_status']=='ARCHIVED'
    assert included['items'][0]['local_basket_id']=='basket'
    assert len(requests)==2 and all(request.method=='GET' for request in requests)


@pytest.mark.asyncio
async def test_repeated_cloud_cursor_is_reported_instead_of_looping(monkeypatch):
    service,requests,_=catalog(monkeypatch,{
        'first':dict(items=[],next_cursor='same'),'same':dict(items=[],next_cursor='same')}, {})
    with pytest.raises(OptionDomainError,match='CLOUD_CURSOR_INVALID'):
        await service.listing('owner')
    assert len(requests)==2
