import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.orders.routes.options_events import router
from tests.orders.test_options_leases_api import TARGET, TOKENS

PATH = "/internal/options/v1/order-groups/broker-events/sync"


def app():
    result = FastAPI()
    result.add_exception_handler(OptionDomainError, option_error_response)
    result.state.options_service_auth = OptionServiceAuth(TOKENS)
    result.state.option_journal_collector = SimpleNamespace(collect=AsyncMock(return_value={"consumed_sequence": 0, "unresolved_receipts": 0}))
    result.include_router(router)
    return result


def test_only_options_and_risk_can_request_server_owned_collection():
    async def scenario():
        application = app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://orders") as http:
            for role in (None, "account", "market", "orders", "options", "risk"):
                headers = {"X-Service": "risk"}
                if role: headers["authorization"] = "Bearer " + TOKENS[role]
                response = await http.post(PATH, json={"context": TARGET.model_dump(mode="json"), "limit": 50}, headers=headers)
                assert response.status_code == (200 if role in ("options", "risk") else 401 if role is None else 403)
            assert application.state.option_journal_collector.collect.await_count == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["scope", "events", "cursor", "limit", "boolean", "duplicates", "floats"])
def test_caller_cannot_inject_broker_facts_or_skip_consumer_cursor(case):
    async def scenario():
        application = app()
        body = {"context": TARGET.model_dump(mode="json"), "limit": 50}
        if case == "scope": del body["context"]["expected_generation"]
        if case == "events": body["events"] = []
        if case == "cursor": body["after_sequence"] = 100
        if case == "limit": body["limit"] = 1000
        if case == "boolean": body["limit"] = True
        raw = canonical_bytes(body)
        if case == "duplicates": raw = b'{"limit":1,"limit":2}'
        if case == "floats": raw = raw.replace(b'"limit":50', b'"limit":50.0')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://orders") as http:
            response = await http.post(PATH, content=raw, headers={"authorization": "Bearer " + TOKENS["risk"]})
            assert response.status_code == 422
            application.state.option_journal_collector.collect.assert_not_awaited()
    asyncio.run(scenario())


def test_missing_collector_reports_unavailable_without_fabricating_an_empty_complete_feed():
    async def scenario():
        application = app()
        application.state.option_journal_collector = None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://orders") as http:
            response = await http.post(PATH, json={"context": TARGET.model_dump(mode="json"), "limit": 50},
                headers={"authorization": "Bearer " + TOKENS["risk"]})
            assert response.status_code == 503 and response.json()["error"]["code"] == "BROKER_JOURNAL_UNAVAILABLE"
    asyncio.run(scenario())
