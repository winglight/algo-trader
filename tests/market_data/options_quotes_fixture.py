"""Explicit synthetic native quotes behind real Runner and Market HTTP routes.

The in-memory capability response exercises the certified branch; it is not
written to an account registry and is not broker certification evidence.
"""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from fastapi import FastAPI

from algo_trader_broker_adapter_alpaca_paper import AlpacaPaperAdapter
from algo_trader_broker_adapter_alpaca_paper.clients import AlpacaClients
from algo_trader_broker_adapter_alpaca_paper.settings import AlpacaPaperSettings
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionMarketSnapshot, OptionQuote, QualificationBatch, QualificationResult, OptionVerifiedAccount
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.market import OptionMarketClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.options_routes import router as runner_router
from src.broker_runner.option_dispatch_routes import router as dispatch_router
from src.broker_runner.option_dispatch import GuardedOptionDispatch, OptionDispatchRepository
from src.broker_runner.options_context import RunnerOptionContext
from src.market_data.options_service import OptionMarketService
from src.market_data.routes.options import router as market_router
from tests.broker_sdk.test_options_contract import capability


@asynccontextmanager
async def market_environment(spec, tokens, *, dispatch_sessions=None, dispatch_authority=None):
    target = spec.execution_target
    submitted = []
    bindings = {item.local_symbol: item for item in spec.bindings}
    def broker_response(request):
        # Only the external broker response is synthetic. The adapter, gate,
        # exact JSON POST and response parser execute their production code.
        assert request.method == "POST" and str(request.url) == "https://paper-api.alpaca.markets/v2/orders"
        payload = json.loads(request.content)
        assert payload["order_class"] == "mleg" and payload["qty"] == "2" and payload["limit_price"] == "-0.2"
        assert [item["position_intent"] for item in payload["legs"]] == ["sell_to_close", "buy_to_close"]
        assert all(item["ratio_qty"] == "1" for item in payload["legs"])
        submitted.append(payload)
        now = utc_string(datetime.now(timezone.utc))
        return httpx.Response(201, json=dict(id=str(uuid4()), client_order_id=payload["client_order_id"],
            order_class="mleg", asset_class="", qty=payload["qty"], status="accepted", updated_at=now, created_at=now,
            legs=[dict(id=str(uuid4()), asset_id=bindings[item["symbol"]].provider_contract_id,
                asset_class="us_option", symbol=item["symbol"], side=item["side"], position_intent=item["position_intent"],
                qty=str(int(payload["qty"]) * int(item["ratio_qty"])), filled_qty="0") for item in payload["legs"]]))
    settings = {"alpaca_api_key_id": "fixture-key", "alpaca_secret_key": "fixture-secret"}
    class Backend(AlpacaClients):
        async def get_account(self):
            return {"id": "fixture-native-account"}
    class Native(AlpacaPaperAdapter):
        long_bid = "2.5"
        def __init__(self):
            super().__init__(settings, backend=Backend(AlpacaPaperSettings.from_mapping(settings), option_http_transport=httpx.MockTransport(broker_response)))
            self._connected, self._account_id = True, "fixture-native-account"
            self.submitted = submitted
            self.raw_events = []
            self.qualified = {}
        async def retain(self, event):
            self.raw_events.append(event)
        async def resolve(self, native_id, symbol):
            result = self.qualified[native_id]
            assert result.binding.local_symbol == symbol
            return result
        async def option_capabilities(self, scope):
            now = datetime.now(timezone.utc)
            return replace(capability(scope, "PAPER_CERTIFIED"), observed_at=utc_string(now), expires_at=utc_string(now + timedelta(seconds=30)))
        async def qualify_option_contracts(self, request):
            frozen = {binding.contract_id: binding for binding in spec.bindings}
            now = utc_string(datetime.now(timezone.utc))
            batch = QualificationBatch(tuple(QualificationResult(contract.canonical_id, "EXACT",
                BrokerOptionBinding(self.adapter_id, "0.2.0rc1", "paper", target.account_id, contract.canonical_id,
                    frozen[contract.canonical_id].provider_contract_id, frozen[contract.canonical_id].local_symbol,
                    frozen[contract.canonical_id].exchange, now, "fixture-metadata"), contract, ()) for contract in request.contracts), now)
            self.qualified.update({item.binding.broker_contract_id: item for item in batch.results})
            return batch
        async def option_snapshot(self, request):
            now = utc_string(datetime.now(timezone.utc))
            long_id = next(leg.contract.contract_id for leg in spec.legs if leg.ratio > 0)
            quotes = tuple(OptionQuote(binding.canonical_id, self.long_bid if binding.canonical_id == long_id else "1.1",
                "2.6" if binding.canonical_id == long_id else "1.2", 10, 10, now, now, "ALPACA", request.feed,
                "EXECUTABLE", target.account_id, None, None, None, None, None, None, None, None, None) for binding in request.bindings)
            return OptionMarketSnapshot("fixture-" + now, quotes, (), True, 0, now)
    native = Native()
    native.set_option_event_handler(OptionVerifiedAccount(RunnerOptionContext.scope(target), target.broker, "fixture-native-account"), native.retain)
    async def guard(scope):
        assert (scope.execution_target, scope.account, scope.profile_id, scope.expected_generation) == (
            account_key(target), target.account_id, target.profile_id, target.expected_generation)
        return native, "fixture-native-account"
    async def verified(scope):
        await guard(scope)
        return native, OptionVerifiedAccount(scope, target.broker, "fixture-native-account")
    runner_app, market_app = FastAPI(), FastAPI()
    credentials = {**tokens, "market": "m" * 32}
    for app in (runner_app, market_app):
        app.state.options_service_auth = OptionServiceAuth(credentials)
        app.add_exception_handler(OptionDomainError, option_error_response)
    runtime = SimpleNamespace(guard=guard, verified_account=verified, _bound=("fixture", target), _nonce="fixture",
        active_adapter=lambda: native, active_profile=lambda: target.profile_id)
    runtime.guarded_option_order = MethodType(RunnerOptionContext.guarded_option_order, runtime)
    runner_app.state.option_context = runtime
    runner_app.include_router(runner_router)
    if dispatch_sessions is not None:
        runner_app.state.option_dispatch_service = GuardedOptionDispatch(OptionDispatchRepository(dispatch_sessions), runtime, orders=dispatch_authority)
        runner_app.include_router(dispatch_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=runner_app), base_url="http://runner") as runner_http:
        resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://runner")))
        runner = BrokerRunnerClient(resolver, options_service_token=credentials["market"])
        runner._client, runner._base_url = runner_http, "http://runner"
        orders_runner = BrokerRunnerClient(resolver, options_service_token=credentials["orders"])
        orders_runner._client, orders_runner._base_url = runner_http, "http://runner"
        market_app.state.option_market_service = OptionMarketService(runner)
        market_app.include_router(market_router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=market_app), base_url="http://market") as market_http:
            yield SimpleNamespace(client=OptionMarketClient("http://market", service_token=tokens["risk"], client=market_http), native=native, orders_runner=orders_runner)
