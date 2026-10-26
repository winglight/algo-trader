"""Frozen bid/ask reads use native pages, not per-leg model detail calls."""
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import httpx
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.cloud_catalog import OptionsCloudCatalog
from tests.options.test_import_reference_net import legs


def fixture(monkeypatch, pages):
    source = legs()
    for leg in source:
        leg['contract']['expiry'] = source[0]['contract']['expiry']
        leg['contract']['right'] = 'C'
    selection = dict(selection_id='s', snapshot_id='frozen', legs=source)
    packet = dict(bundle=dict(selections=[selection, {**selection, 'selection_id': 'same-snapshot'}]))
    requests = []
    async def read(request):
        requests.append(request)
        assert request.url.path == '/strategy-studio/options/v1/snapshots/frozen/contracts'
        assert request.url.params['expiry'] == source[0]['contract']['expiry']
        assert request.url.params['right'] == 'C' and request.url.params['limit'] == '200'
        assert request.headers['authorization'] == 'Bearer fixture'
        return httpx.Response(200, json=deepcopy(pages[request.url.params.get('cursor', 'first')]))
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(read)))
    importer = N(get=AsyncMock(return_value=packet))
    service = OptionsCloudCatalog(N(), importer, {'x-ati-cloud-gateway-url': 'http://cloud.test',
        'x-ati-cloud-authorization': 'Bearer fixture'})
    records = [dict(contract_id=leg['contract']['contract_id'], expiry=leg['contract']['expiry'],
        right='C', bid='1', ask='1.2', quote_at='2026-10-23T19:59:00Z') for leg in source]
    return service, requests, packet, records


@pytest.mark.asyncio
async def test_shared_native_page_preserves_leg_order_and_source_time(monkeypatch):
    pages = {}
    service, requests, packet, records = fixture(monkeypatch, pages)
    original = deepcopy(packet)
    pages['first'] = dict(items=list(reversed(records)), next_cursor='unused-next-page')
    result = await service.reference('owned-import', 'owner')
    assert len(requests) == 1, 'Both legs and both selections share one native read'
    assert len(result['items']) == 2
    for item in result['items']:
        assert item['quotes'] == [{key: value for key, value in record.items() if key not in {'expiry','right'}} for record in records]
        assert item['price_basis'] == 'RETAINED_REFERENCE_ONLY'
        assert item['local_review_entry_signed_price'] is None
    assert packet == original
    service.importer.get.assert_awaited_once_with('owned-import', 'owner')


@pytest.mark.asyncio
async def test_reads_only_until_all_requested_contracts_are_found(monkeypatch):
    pages = {}
    service, requests, _, records = fixture(monkeypatch, pages)
    pages.update(first=dict(items=[records[0]], next_cursor='next'), next=dict(items=[records[1]], next_cursor='unneeded'))
    assert (await service.reference('owned', 'owner'))['items'][0]['quotes'] == [{key: value for key, value in record.items() if key not in {'expiry','right'}} for record in records]
    assert [request.url.params.get('cursor') for request in requests] == [None, 'next']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,code', [('missing', 'OBJECT_NOT_FOUND'), ('cursor', 'CLOUD_CURSOR_INVALID'),
    ('quote', 'SNAPSHOT_QUOTE_MISSING'), ('scope', 'CLOUD_REFERENCE_RESPONSE_INVALID')])
async def test_missing_or_invalid_reference_is_not_fabricated(monkeypatch, mode, code):
    pages = {}
    service, _, _, records = fixture(monkeypatch, pages)
    if mode == 'missing':
        pages['first'] = dict(items=[], next_cursor=None)
    elif mode == 'cursor':
        pages.update(first=dict(items=[], next_cursor='next'), next=dict(items=[], next_cursor='next'))
    else:
        records[0]['quote_at' if mode == 'quote' else 'expiry'] = None if mode == 'quote' else '2099-01-01'
        pages['first'] = dict(items=records, next_cursor=None)
    with pytest.raises(OptionDomainError) as caught:
        await service.reference('owned', 'owner')
    assert caught.value.code == code
