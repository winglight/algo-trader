"""Reports call service APIs and never read another service's database."""
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ati_shared_sdk.common.orders_api import OrderServiceResponseError
from ati_shared_sdk.common.screeners_api import ScreenersServiceClient
from src.strategy_spec_service.reports_api import account_report, router
from src.screeners.application import ScreenersResources, create_app as create_screeners_app
from src.screeners.service import ScreenersService
from src.screeners.settings import ScreenersSettings
from tests.orders.performance_fixtures import FactsRepository, performance_client, shared_close


@pytest.mark.asyncio
async def test_combinations_call_screeners_directly_with_current_user_token():
    class Repository:
        async def list_packages(self):
            return [{"id": 4, "name": "Strategy", "latest_version_id": 5, "latest_version_label": "v1"}]

        async def get_package(self, identifier):
            raise AssertionError("missing Screeners definition must stop preview first")

        async def list_definitions(self):
            return [{"screener_id": "scan", "name": "Screener"}]

        async def get_definition(self, identifier):
            raise KeyError("screener_definition_not_found")

        @property
        def session_factory(self):
            raise AssertionError("SPEC must not create another service's repository")

    async def resolve():
        return "http://discovered-screeners"

    screeners = create_screeners_app(
        settings=ScreenersSettings(admin_preview_enabled=True, gateway_shared_secret="unused-legacy-secret"),
        resources=ScreenersResources(),
    )
    screeners_service = object.__new__(ScreenersService)
    screeners_service.repository = Repository()
    screeners.state.screeners_service = screeners_service
    tokens = []

    @screeners.middleware("http")
    async def observe(request, call_next):
        assert request.url.hostname == "discovered-screeners"
        assert "X-Screeners-Gateway-Secret" not in request.headers
        tokens.append(request.headers.get("Authorization"))
        return await call_next(request)

    app = FastAPI()
    app.state.strategy_spec_repository = Repository()
    app.state.strategy_spec_service = object()
    app.state.screeners_client = ScreenersServiceClient(
        base_url_resolver=resolve, transport=httpx.ASGITransport(app=screeners),
    )
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://spec") as client:
        result = await client.get("/spec/reports/v2/options", headers={"Authorization": "Bearer current-user"})
        assert result.status_code == 200
        assert result.json() == {
            "screeners": [{"screenerId": "scan", "name": "Screener"}],
            "strategies": [{"packageId": 4, "name": "Strategy", "versionLabel": "v1"}],
        }
        missing = await client.post("/spec/reports/v2/combinations/preview", json={"screenerId": "missing", "packageId": 4}, headers={"Authorization": "Bearer refreshed-user-token"})
        assert missing.status_code == 404
    assert tokens == ["Bearer current-user", "Bearer refreshed-user-token"]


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
