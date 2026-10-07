"""Explicit synthetic native quotes behind real Runner and Market HTTP routes.

The in-memory capability response exercises the certified branch; it is not
written to an account registry and is not broker certification evidence.
"""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionMarketSnapshot, OptionQuote, QualificationBatch, QualificationResult
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.market import OptionMarketClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.options_routes import router as runner_router
from src.market_data.options_service import OptionMarketService
from src.market_data.routes.options import router as market_router
from tests.broker_sdk.test_options_contract import capability


@asynccontextmanager
async def market_environment(spec, tokens):
    target = spec.execution_target
    class Native:
        adapter_id = "alpaca_paper"
        long_bid = "2.5"
        def bind_option_account(self, verified):
            assert verified.broker == target.broker
        async def option_capabilities(self, scope):
            now = datetime.now(timezone.utc)
            return replace(capability(scope, "PAPER_CERTIFIED"), observed_at=utc_string(now), expires_at=utc_string(now + timedelta(seconds=30)))
        async def qualify_option_contracts(self, request):
            frozen = {binding.contract_id: binding for binding in spec.bindings}
            now = utc_string(datetime.now(timezone.utc))
            return QualificationBatch(tuple(QualificationResult(contract.canonical_id, "EXACT",
                BrokerOptionBinding(self.adapter_id, "0.2.0rc1", "paper", target.account_id, contract.canonical_id,
                    frozen[contract.canonical_id].provider_contract_id, frozen[contract.canonical_id].local_symbol,
                    frozen[contract.canonical_id].exchange, now, "fixture-metadata"), contract, ()) for contract in request.contracts), now)
        async def option_snapshot(self, request):
            now = utc_string(datetime.now(timezone.utc))
            long_id = next(leg.contract.contract_id for leg in spec.legs if leg.ratio > 0)
            quotes = tuple(OptionQuote(binding.canonical_id, self.long_bid if binding.canonical_id == long_id else "1.1",
                "2.6" if binding.canonical_id == long_id else "1.2", 10, 10, now, now, "ALPACA", request.feed,
                "EXECUTABLE", target.account_id, None, None, None, None, None, None, None, None, None) for binding in request.bindings)
            return OptionMarketSnapshot("fixture-" + now, quotes, (), True, 0, now)
    native = Native()
    async def guard(scope):
        assert (scope.execution_target, scope.account, scope.profile_id, scope.expected_generation) == (
            account_key(target), target.account_id, target.profile_id, target.expected_generation)
        return native, "fixture-native-account"
    async def verified(scope):
        await guard(scope)
        return native, SimpleNamespace(broker=target.broker)
    runner_app, market_app = FastAPI(), FastAPI()
    credentials = {**tokens, "market": "m" * 32}
    for app in (runner_app, market_app):
        app.state.options_service_auth = OptionServiceAuth(credentials)
        app.add_exception_handler(OptionDomainError, option_error_response)
    runner_app.state.option_context = SimpleNamespace(guard=guard, verified_account=verified)
    runner_app.include_router(runner_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=runner_app), base_url="http://runner") as runner_http:
        resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://runner")))
        runner = BrokerRunnerClient(resolver, options_service_token=credentials["market"])
        runner._client, runner._base_url = runner_http, "http://runner"
        market_app.state.option_market_service = OptionMarketService(runner)
        market_app.include_router(market_router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=market_app), base_url="http://market") as market_http:
            yield SimpleNamespace(client=OptionMarketClient("http://market", service_token=tokens["risk"], client=market_http), native=native)
