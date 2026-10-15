"""Reports call service APIs and never read another service's database."""
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ati_shared_sdk.common.orders_api import OrderServiceResponseError
from ati_shared_sdk.common.screeners_api import ScreenersServiceClient
from src.strategy_spec_service.reports_api import account_report, router
from tests.orders.performance_fixtures import FactsRepository, performance_client, shared_close


@pytest.mark.asyncio
async def test_combinations_use_discovered_screeners_api_and_forward_gateway_secret():
    class Repository:
        async def list_packages(self):
            return [{"id": 4, "name": "Strategy", "latest_version_id": 5, "latest_version_label": "v1"}]

        async def get_package(self, identifier):
            raise AssertionError("missing Screeners definition must stop preview first")

        @property
        def session_factory(self):
            raise AssertionError("SPEC must not create another service's repository")

    async def resolve():
        return "http://discovered-screeners"

    async def serve(request):
        assert request.url.host == "discovered-screeners"
        assert request.headers["X-Screeners-Gateway-Secret"] == "test-secret"
        if request.url.path == "/screeners/definitions":
            return httpx.Response(200, json={"items": [{"screener_id": "scan", "name": "Screener"}]})
        return httpx.Response(404, json={"detail": {"code": "screener_definition_not_found"}})

    app = FastAPI()
    app.state.strategy_spec_repository = Repository()
    app.state.strategy_spec_service = object()
    app.state.screeners_client = ScreenersServiceClient(
        base_url_resolver=resolve, gateway_secret="test-secret", transport=httpx.MockTransport(serve),
    )
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://spec") as client:
        result = await client.get("/spec/reports/v2/options")
        assert result.status_code == 200
        assert result.json() == {
            "screeners": [{"screenerId": "scan", "name": "Screener"}],
            "strategies": [{"packageId": 4, "name": "Strategy", "versionLabel": "v1"}],
        }
        missing = await client.post("/spec/reports/v2/combinations/preview", json={"screenerId": "missing", "packageId": 4})
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_account_report_missing_orders_does_not_fall_back_to_local_sql():
    class Repository:
        async def fetch_all(self, *args):
            raise AssertionError("Orders owns accounting queries")

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(strategy_spec_repository=Repository())))
    with pytest.raises(HTTPException) as failure:
        await account_report(request, grain="day", anchor_date=date(2026, 10, 1))
    assert failure.value.status_code == 503


@pytest.mark.asyncio
async def test_orders_ledger_api_preserves_account_scope_conflict():
    rows = shared_close()
    rows[0]["account"] = "OTHER"
    client = performance_client(FactsRepository(rows))
    try:
        with pytest.raises(OrderServiceResponseError) as failure:
            await client.get_performance_ledger()
        assert failure.value.status_code == 409
        assert failure.value.detail == "AMBIGUOUS_ACCOUNT_SCOPE"
    finally:
        await client.aclose()
