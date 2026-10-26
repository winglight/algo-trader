import asyncio
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.risk_service.routes.exposure import router

PATH = "/internal/exposure/v1/reservations"
TOKENS = {"orders": "o" * 32, "risk": "r" * 32, "options": "p" * 32, "account": "a" * 32}
TARGET = ExecutionTarget(broker="ALPACA", environment="PAPER", account_id="paper", profile_id="profile", expected_generation=1)


def app_for(service=None, tokens=TOKENS):
    app = FastAPI()
    app.state.exposure_service = service
    app.state.options_service_auth = OptionServiceAuth(tokens)
    app.state.auth_optional = True
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    return app


def query(target=TARGET):
    return {**target.model_dump(), "execution_target": account_key(target)}


@pytest.mark.parametrize("suffix,method", [("", "POST"), ("/id/claim", "POST"), ("/id/release", "POST"), ("/id", "GET")])
@pytest.mark.parametrize("role,status", [(None, 401), ("invalid", 401), ("risk", 403), ("account", 403), ("options", 403)])
def test_only_orders_can_reach_admission(suffix, method, role, status):
    async def scenario():
        service = AsyncMock()
        headers = {"X-Service-Name": "orders"}
        if role: headers["authorization"] = "Bearer " + TOKENS.get(role, "invalid")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://risk") as http:
            response = await http.request(method, PATH + suffix, params=query() if method == "GET" else None, headers=headers)
            assert response.status_code == status and not service.mock_calls
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["duplicate-json", "float", "extra", "query", "duplicate-query", "extra-query", "hash", "get-body"])
def test_strict_boundaries_reject_overrides_before_service(case):
    async def scenario():
        service = AsyncMock()
        headers = {"authorization": "Bearer " + TOKENS["orders"]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://risk") as http:
            if case in {"duplicate-json", "float", "extra", "query"}:
                body = dict(context=TARGET.model_dump(), command_id="claim", order_id="order", order_payload_hash="a"*64, expected_version=1)
                if case == "float": body["expected_version"] = 1.0
                if case == "extra": body["protection_ready"] = True
                if case == "duplicate-json":
                    response = await http.post(PATH + "/id/claim", content='{"context":{},"context":{}}', headers=headers)
                else:
                    response = await http.post(PATH + "/id/claim", json=body, headers=headers, params={"cash": "999"} if case == "query" else None)
            else:
                params = list(query().items())
                if case == "duplicate-query": params.append(("profile_id", "other"))
                if case == "extra-query": params.append(("cash_available", "999"))
                if case == "hash": params = [(k, "f"*64 if k == "execution_target" else v) for k, v in params]
                response = await http.request("GET", PATH + "/id", params=params, headers=headers, content=b'{}' if case == "get-body" else None)
            assert response.status_code == (409 if case == "hash" else 422)
            assert not service.mock_calls
    asyncio.run(scenario())


def test_missing_credentials_or_storage_fail_closed():
    async def scenario():
        for app, code in [(app_for(tokens={}), "SERVICE_AUTH_UNCONFIGURED"), (app_for(), "EXPOSURE_STORAGE_UNAVAILABLE")]:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://risk") as http:
                response = await http.get(PATH + "/id", params=query(), headers={"authorization": "Bearer " + TOKENS["orders"]})
                assert response.status_code == 503 and response.json()["error"]["code"] == code
    asyncio.run(scenario())


def test_removed_account_reconciliation_route_cannot_mutate_admission():
    from src.risk_service.routes.exposure import activation_router
    async def scenario():
        app = app_for()
        activation = AsyncMock()
        app.state.account_admission_activation = activation
        app.include_router(activation_router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://risk') as http:
            response = await http.post('/internal/exposure/v1/accounts/reconcile',
                headers={'authorization': 'Bearer ' + TOKENS['options']},
                json=dict(context=TARGET.model_dump(), command_id='retired-command'))
        assert response.status_code == 404
        assert not activation.mock_calls
    asyncio.run(scenario())
