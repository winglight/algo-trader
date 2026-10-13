from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.cloud_catalog import OptionsCloudCatalog


@pytest.mark.asyncio
async def test_cloud_timeout_reports_unavailability_without_changing_retained_import(monkeypatch):
    original = httpx.AsyncClient
    def unavailable(request):
        raise httpx.ReadTimeout('upstream unavailable', request=request)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs:
        original(**kwargs, transport=httpx.MockTransport(unavailable)))
    importer = SimpleNamespace(receive=AsyncMock())
    catalog = OptionsCloudCatalog(SimpleNamespace(), importer, {
        'x-ati-cloud-gateway-url':'http://cloud.test',
        'x-ati-cloud-authorization':'Bearer fixture'})
    with pytest.raises(OptionDomainError) as caught:
        await catalog.listing('owner')
    assert caught.value.code == 'CLOUD_TRANSPORT_UNAVAILABLE'
    assert caught.value.status == 503
    importer.receive.assert_not_awaited()
