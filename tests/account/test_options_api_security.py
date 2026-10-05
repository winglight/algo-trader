import asyncio
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.account.routes.options import option_error_response, router


TARGET = ExecutionTarget(account_id="paper-a", broker="ALPACA", environment="PAPER", profile_id="profile-a", expected_generation=1)
PATH = "/internal/options/v1/accounts/paper-a"
TOKENS = {"options": "p" * 32, "orders": "o" * 32, "risk": "r" * 32, "market": "m" * 32}


def app_for(service=None, tokens=TOKENS):
    app = FastAPI()
    app.state.option_account_service = service
    app.state.options_service_auth = OptionServiceAuth(tokens)
    app.state.auth_optional = True  # legacy anonymous mode must not bypass this API
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    return app


def query(target=TARGET):
    return {**target.model_dump(), "execution_target": account_key(target)}


def body(**updates):
    return dict(context=TARGET.model_dump(), max_age_ms=5000, refresh=True, include_positions=True, include_open_orders=True, **updates)


@pytest.mark.parametrize("token,status,code", [(None, 401, "SERVICE_AUTH_REQUIRED"), ("bad", 401, "SERVICE_AUTH_INVALID"),
    (TOKENS["market"], 403, "SERVICE_SCOPE_DENIED")])
def test_unauthenticated_or_wrong_service_never_calls_account_or_broker(token, status, code):
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test") as client:
            headers = {"authorization": "Bearer " + token, "X-Service-Name": "risk"} if token else {}
            result = await client.post(PATH + "/snapshots", json=body(), headers=headers)
            assert result.status_code == status and result.json()["error"]["code"] == code
            assert service.mock_calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("payload", [body(cash_available="999999"), {**body(), "include_positions": 1},
    {**body(), "max_age_ms": 5001}, {**body(), "include_open_orders": False}, {**body(), "context": {"account_id": "paper-a"}}])
def test_body_cannot_supply_balances_or_weaken_snapshot_requirements(payload):
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test") as client:
            result = await client.post(PATH + "/snapshots", json=payload, headers={"authorization": "Bearer " + TOKENS["options"]})
            assert result.status_code == 422
            assert service.mock_calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("payload", ['{"context":{},"context":{}}', '{"max_age_ms":5000.0}'])
def test_duplicate_keys_and_float_json_are_rejected(payload):
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test") as client:
            result = await client.post(PATH + "/snapshots", content=payload, headers={"authorization": "Bearer " + TOKENS["options"], "content-type": "application/json"})
            assert result.status_code == 422 and service.mock_calls == []
    asyncio.run(scenario())


def test_url_body_and_query_must_match_one_complete_target():
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test",
                headers={"authorization": "Bearer " + TOKENS["risk"]}) as client:
            result = await client.post(PATH.replace("paper-a", "other") + "/snapshots", json=body())
            assert result.status_code == 409
            result = await client.get(PATH + "/positions", params={**query(), "execution_target": "a" * 64})
            assert result.status_code == 409
            result = await client.get(PATH + "/positions", params={"execution_target": account_key(TARGET)})
            assert result.status_code == 422
            result = await client.get(PATH + "/positions", params={**query(), "expected_generation": "1.0"})
            assert result.status_code == 422
            assert service.mock_calls == []
    asyncio.run(scenario())


def test_missing_storage_or_service_credentials_fail_closed():
    async def scenario():
        for tokens, code in [(TOKENS, "ACCOUNT_EVIDENCE_UNAVAILABLE"), ({}, "SERVICE_AUTH_UNCONFIGURED")]:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(tokens=tokens)), base_url="http://test") as client:
                result = await client.post(PATH + "/snapshots", json=body(), headers={"authorization": "Bearer " + TOKENS["orders"]})
                assert result.status_code == 503 and result.json()["error"]["code"] == code
    asyncio.run(scenario())


def test_account_app_registers_private_options_routes_without_legacy_auth_bypass(monkeypatch):
    from src.account.application import create_app
    from src.account.config import AccountServiceSettings
    from src.account.resources import AccountServiceResources
    monkeypatch.setenv("ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER", "false")
    app = create_app(AccountServiceSettings(service_registry_enabled=False), AccountServiceResources(options_service_tokens={}))
    assert "/internal/options/v1/accounts/{account_id}/snapshots" in {route.path for route in app.routes}
    assert app.state.option_account_service is None
