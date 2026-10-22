"""Explicit synthetic native quotes behind real Runner and Market HTTP routes.

The in-memory capability response exercises the certified branch; it is not
written to an account registry and is not broker certification evidence.
"""

from contextlib import asynccontextmanager
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import msgpack
from fastapi import FastAPI

from algo_trader_broker_adapter_alpaca_paper import AlpacaPaperAdapter
from algo_trader_broker_adapter_alpaca_paper.clients import AlpacaClients
from algo_trader_broker_adapter_alpaca_paper.settings import AlpacaPaperSettings
from algo_trader_broker_sdk.options import QualificationResult, OptionVerifiedAccount
from algo_trader_broker_sdk.options_capabilities import require_options_extension
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.market import OptionMarketClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.options_routes import router as runner_router
from src.broker_runner.options_stream_routes import router as stream_router
from src.broker_runner.option_underlying_routes import router as underlying_router
from src.broker_runner.stream_manager import BrokerStreamManager
from src.broker_runner.option_dispatch_routes import router as dispatch_router
from src.broker_runner.option_dispatch import GuardedOptionDispatch, OptionDispatchRepository
from src.broker_runner.options_context import RunnerOptionContext
from src.broker_runner.options_lifecycle import OptionLifecycleArchive
from src.market_data.options_service import OptionMarketService
from src.market_data.routes.options import router as market_router
from tests.broker_sdk.test_options_contract import capability
from tests.options_http_fixture import options_http_client


class QuoteBus:
    """Replace only Redis I/O; keep Runner envelopes and SDK lease handling."""
    def __init__(self):
        self.queues = {}

    async def publish(self, channel, payload):
        if channel in self.queues:
            await self.queues[channel].put(payload)

    async def listen(self, channel):
        queue = self.queues[channel] = asyncio.Queue()
        bus = self
        class Listener:
            def __aiter__(self): return self
            async def __anext__(self): return await queue.get()
            async def aclose(self): bus.queues.pop(channel, None)
        return Listener()


class QuoteSocket:
    """Native MsgPack socket fixture, underneath the official SDK auth/stream."""
    def __init__(self, native, bindings, spec):
        self.native, self.bindings = native, bindings
        self.long_id = next(leg.contract.contract_id for leg in spec.legs if leg.ratio > 0)
        self.queue, self.symbols, self.closed = None, set(), False

    async def recv(self):
        if self.queue is None:
            self.queue = asyncio.Queue()
            return msgpack.packb([dict(T="success", msg="connected")])
        return await self.queue.get()

    async def send(self, raw):
        message = msgpack.unpackb(raw if isinstance(raw, bytes) else b"".join(raw))
        if message["action"] == "auth":
            await self.queue.put(msgpack.packb([dict(T="success", msg="authenticated")]))
        elif message["action"] == "subscribe":
            self.symbols.update(message["quotes"])
            now = datetime.now(timezone.utc)
            await self.queue.put(msgpack.packb([dict(T="q", S=symbol,
                t=msgpack.Timestamp(int(now.timestamp()), now.microsecond * 1000),
                bp=float(self.native.long_bid) if self.bindings[symbol].contract_id == self.long_id else 1.1,
                ap=2.6 if self.bindings[symbol].contract_id == self.long_id else 1.2, bs=10, **{"as": 10})
                for symbol in message["quotes"]]))
        elif message["action"] == "unsubscribe":
            self.symbols.difference_update(message["quotes"])
        else:
            raise AssertionError("Unexpected native socket operation")

    async def close(self):
        self.closed = True


@asynccontextmanager
async def market_environment(spec, tokens, *, dispatch_sessions=None, dispatch_authority=None, lifecycle_sessions=None):
    target = spec.execution_target
    submitted = []
    bindings = {item.local_symbol: item for item in spec.bindings}
    contracts = {}
    for leg in spec.legs:
        binding = next(item for item in spec.bindings if item.contract_id == leg.contract.contract_id)
        underlying_id = str(uuid4())
        contracts[binding.provider_contract_id] = dict(id=binding.provider_contract_id, symbol=binding.local_symbol,
            underlying_symbol=leg.contract.underlying, root_symbol=leg.contract.underlying, underlying_asset_id=underlying_id,
            expiration_date=leg.contract.expiry, type="call" if leg.contract.right == "C" else "put", style="american",
            strike_price=leg.contract.strike, multiplier="100", size="100", tradable=True, status="active", ppind=True,
            deliverables=[dict(type="equity", symbol=leg.contract.underlying, asset_id=underlying_id, amount="100",
                allocation_percentage="100", delayed_settlement=False, settlement_type="T+1", settlement_method="CCC")])
    def broker_response(request):
        if request.method == "GET":
            path, params = request.url.path, request.url.params
            if path == "/v2/account/activities":
                assert params["direction"] == "desc"
                assert set(params["activity_types"].split(",")) <= {"OPEXC", "OPASN", "OPEXP", "OPTRD", "FEE", "CFEE", "FILL"}
                rows = [row for row in native.lifecycle_records + native.fee_records if row["activity_type"] in params["activity_types"].split(",")]
                if "page_token" in params:
                    rows = rows[next(index for index, row in enumerate(rows) if row["id"] == params["page_token"]) + 1:]
                return httpx.Response(200, json=rows[:int(params["page_size"])])
            if path == "/v2/calendar":
                assert params["start"] == params["end"] and params["date_type"] == "TRADING"
                return httpx.Response(200, json=[dict(date=params["start"], open="09:30", close="16:00")])
            if path == "/v2/account":
                return httpx.Response(200, json=dict(id="fixture-native-account", currency="USD", equity="10000.123456789012",
                    cash="9000", buying_power="20000", options_buying_power="8000", options_approved_level=3,
                    options_trading_level=3, status="ACTIVE", trading_blocked=False, account_blocked=False, trade_suspended_by_user=False))
            if path == "/v2/options/contracts":
                assert params["show_deliverables"] == "true"
                items = [item for item in contracts.values() if item["underlying_symbol"] == params["underlying_symbols"]]
                if "expiration_date" in params: items = [item for item in items if item["expiration_date"] == params["expiration_date"]]
                if "strike_price_gte" in params: items = [item for item in items if item["strike_price"] == params["strike_price_gte"]]
                return httpx.Response(200, json=dict(option_contracts=items, next_page_token=None))
            if path.startswith("/v2/options/contracts/"):
                native_id = path.rsplit("/", 1)[1]
                return httpx.Response(200, json=next(item for item in contracts.values() if native_id in (item["id"], item["symbol"])))
            if path == "/v1beta1/options/snapshots":
                assert request.url.host == "data.alpaca.markets" and params["feed"] in {"opra", "indicative"}
                now = utc_string(datetime.now(timezone.utc))
                long_id = next(leg.contract.contract_id for leg in spec.legs if leg.ratio > 0)
                return httpx.Response(200, json=dict(snapshots={symbol: dict(latestQuote=dict(t=now,
                    bp=native.long_bid if bindings[symbol].contract_id == long_id else "1.1",
                    ap="2.6" if bindings[symbol].contract_id == long_id else "1.2", bs=10, **{"as": 10}),
                    greeks=dict(delta=0.55, gamma=0.01, theta=-0.1, vega=0.2, rho=0.01), impliedVolatility=0.25)
                    for symbol in params["symbols"].split(",")}, next_page_token=None))
            if path in {"/v1beta1/options/bars", "/v1beta1/options/trades"}:
                assert "feed" not in params and "adjustment" not in params
                assert params["start"] == "2026-10-06T14:00:00Z" and params["end"] == "2026-10-06T14:00:59.999999999Z"
                symbols = params["symbols"].split(",")
                if path.endswith("bars"):
                    assert params["timeframe"] == "1Min" and params["limit"] == "1"
                    second = "page_token" in params
                    return httpx.Response(200, json=dict(bars={symbols[int(second)]: [dict(t=params["start"],
                        o="1.123456789012", h="1.2", l="1", c="1.15", v=20)]}, next_page_token=None if second else "bars-page-2"))
                return httpx.Response(200, json=dict(trades={symbols[0]: [dict(t="2026-10-06T14:00:01.123456789Z", p="1.15", s=2)]}, next_page_token=None))
            if path == "/v2/positions":
                return httpx.Response(200, json=[dict(asset_id=binding.provider_contract_id, symbol=binding.local_symbol,
                    asset_class="us_option", qty=str(native.actual[leg.leg_id]), side="long" if native.actual[leg.leg_id] > 0 else "short",
                    cost_basis="0") for leg in spec.legs for binding in spec.bindings
                    if binding.contract_id == leg.contract.contract_id and native.actual[leg.leg_id]])
            if path == "/v2/orders":
                records = list(native.order_records.values())
                if params["status"] == "open": records = [item for item in records if item["status"] not in {"filled", "canceled", "expired", "rejected"}]
                if params["status"] == "all": assert params["asset_class"] == "us_option" and params["direction"] == "desc"
                return httpx.Response(200, json=records)
            if path.startswith("/v2/orders/"):
                return httpx.Response(200, json=native.order_records[path.rsplit("/", 1)[1]])
            raise AssertionError("Unexpected broker read: " + str(request.url))
        if request.method == "DELETE":
            parent = request.url.path.rsplit("/", 1)[1]
            assert request.url.path == "/v2/orders/" + parent and parent in native.order_records
            native.cancellations.append(parent)
            native.order_records[parent]["status"] = "pending_cancel"
            return httpx.Response(204)
        # Only the external broker response is synthetic. The adapter, gate,
        # exact JSON POST and response parser execute their production code.
        assert request.method == "POST" and str(request.url) == "https://paper-api.alpaca.markets/v2/orders"
        payload = json.loads(request.content)
        if payload["order_class"] == "simple":
            assert payload["qty"] == "1" and payload["position_intent"] in {"sell_to_close", "buy_to_close"}
            assert payload["limit_price"] == ("1.4" if payload["position_intent"] == "sell_to_close" else "1.3")
            submitted.append(payload)
            now = utc_string(datetime.now(timezone.utc))
            body = dict(id=str(uuid4()), client_order_id=payload["client_order_id"], order_class="simple", asset_class="us_option",
                asset_id=bindings[payload["symbol"]].provider_contract_id, symbol=payload["symbol"], side=payload["side"],
                position_intent=payload["position_intent"], qty=payload["qty"], filled_qty="0", status="accepted", updated_at=now, created_at=now)
            native.order_records[body["id"]] = body
            return httpx.Response(201, json=body)
        assert payload["order_class"] == "mleg"
        opening = payload["legs"][0]["position_intent"].endswith("_open")
        assert payload["qty"] in {"1", "2"}
        assert payload["limit_price"] in ({"1.5", "1.6"} if opening else {"-1.2","-0.1"} if os.getenv("ATI_OPTIONS_T08_STAGE_FLOW_TEST")=="true" else {"-0.2", "-0.25"}), payload["limit_price"]
        assert [item["position_intent"] for item in payload["legs"]] == (["buy_to_open", "sell_to_open"] if opening else ["sell_to_close", "buy_to_close"])
        assert all(item["ratio_qty"] == "1" for item in payload["legs"])
        submitted.append(payload)
        now = utc_string(datetime.now(timezone.utc))
        body = dict(id=str(uuid4()), client_order_id=payload["client_order_id"],
            order_class="mleg", asset_class="", qty=payload["qty"], status="accepted", updated_at=now, created_at=now,
            legs=[dict(id=str(uuid4()), asset_id=bindings[item["symbol"]].provider_contract_id,
                asset_class="us_option", symbol=item["symbol"], side=item["side"], position_intent=item["position_intent"],
                qty=str(int(payload["qty"]) * int(item["ratio_qty"])), filled_qty="0") for item in payload["legs"]])
        native.order_records[body["id"]] = body
        return httpx.Response(201, json=body)
    settings = {"alpaca_api_key_id": "fixture-key", "alpaca_secret_key": "fixture-secret"}
    stock_streams = []
    class StockStream:
        def __init__(self, kind):
            self.kind, self.closed, self.sent = kind, False, False
        def __aiter__(self): return self
        async def __anext__(self):
            if self.closed: raise StopAsyncIteration
            if self.sent: await asyncio.Future()
            self.sent = True
            now = datetime.now(timezone.utc)
            return dict(timestamp=now, bid_price=600.10, ask_price=600.12, bid_size=10, ask_size=12) if self.kind == 'quotes' else dict(timestamp=now, price=600.11, size=20)
        async def close(self): self.closed = True
    class Backend(AlpacaClients):
        async def get_asset(self, symbol):
            assert symbol == 'SPY'
            return dict(id='fixture-spy-stock', symbol=symbol, asset_class='us_equity', status='active', tradable=True, exchange='ARCA')
        async def get_bars(self, symbol, *, timeframe, start, end):
            assert symbol == 'SPY' and start == datetime(2026,10,6,14,tzinfo=timezone.utc) and end == datetime(2026,10,6,14,1,tzinfo=timezone.utc)
            return [dict(timestamp=start, open=600.125, high=600.25, low=600.10, close=600.20, volume=1000)]
        async def stream_stock(self, symbol, kind):
            assert symbol == 'SPY' and kind in {'quotes', 'trades'}
            stream = StockStream(kind)
            stock_streams.append(stream)
            return stream
        async def get_snapshot(self, symbol):
            assert symbol == 'SPY'
            return dict(latest_quote=dict(timestamp=datetime.now(timezone.utc),bid_price=600.10,ask_price=600.12,bid_size=10,ask_size=12))
        async def get_account(self):
            return {"id": "fixture-native-account"}
    class Native(AlpacaPaperAdapter):
        long_bid = "2.5"
        def __init__(self):
            super().__init__(settings, backend=Backend(AlpacaPaperSettings.from_mapping(settings), option_http_transport=httpx.MockTransport(broker_response)))
            self._connected, self._account_id = True, "fixture-native-account"
            self.submitted = submitted
            self.raw_events = []
            self.order_records = {}
            self.cancellations = []
            self.lifecycle_records = []
            self.fee_records = []
            self.actual = {leg.leg_id: 0 for leg in spec.legs}
        async def retain(self, event):
            self.raw_events.append(event)
        async def resolve(self, native_id, symbol):
            binding, contract, _ = self._option_catalog[native_id]
            assert binding.local_symbol == symbol
            return QualificationResult(contract.canonical_id, "EXACT", binding, contract, ())
        async def option_capabilities(self, scope):
            # Certification remains an explicit fixture. All catalog/quote and
            # account reads below this boundary use the actual native adapter.
            actual = await super().option_capabilities(scope)
            assert actual.quotes.status == "IMPLEMENTED"
            assert actual.greeks.status == "IMPLEMENTED"
            # Native read support is IMPLEMENTED without account certification;
            # the certified execution capability below remains a test fixture.
            assert actual.greeks.reason_codes == ()
            certified = capability(scope, "PAPER_CERTIFIED")
            single = replace(certified.shapes[0], structure="LONG_CALL", max_legs=1, native_combo=False)
            return replace(certified, adapter_version=actual.adapter_version, feeds=actual.feeds, history_feeds=actual.history_feeds, default_history_feed=actual.default_history_feed, default_feed=os.getenv("ATI_OPTIONS_TEST_PAPER_FEED") or actual.default_feed, shapes=certified.shapes + (single,),
                # Synthetic evidence is already one second old when received.
                # Host and container DB clocks can differ by milliseconds;
                # retain the real expiry and all production freshness checks.
                observed_at=utc_string(utc_datetime(actual.observed_at)-timedelta(seconds=1)), expires_at=actual.expires_at)
    native = Native()
    assert require_options_extension(native) is native
    bus, sockets = QuoteBus(), []
    async def connect(url, **kwargs):
        assert url in {"wss://stream.data.alpaca.markets/v1beta1/opra", "wss://stream.data.alpaca.markets/v1beta1/indicative"}
        assert kwargs["extra_headers"]["Content-Type"] == "application/msgpack"
        socket = QuoteSocket(native, bindings, spec)
        sockets.append(socket)
        return socket
    manager = BrokerStreamManager(adapter_id=native.adapter_id, channel_prefix="fixture-options", publisher=bus)
    native.set_option_event_handler(OptionVerifiedAccount(RunnerOptionContext.scope(target), target.broker, "fixture-native-account"), native.retain)
    async def guard(scope):
        assert (scope.execution_target, scope.account, scope.profile_id, scope.expected_generation) == (
            account_key(target), target.account_id, target.profile_id, target.expected_generation)
        return native, "fixture-native-account"
    async def verified(scope):
        await guard(scope)
        return native, OptionVerifiedAccount(scope, target.broker, "fixture-native-account")
    async def retained_qualification(checked, adapter_id, native_id, symbol):
        assert checked == target and adapter_id == native.adapter_id
        return await native.resolve(native_id, symbol)
    runner_app, market_app = FastAPI(), FastAPI()
    credentials = {**tokens, "market": "m" * 32}
    for app in (runner_app, market_app):
        app.state.options_service_auth = OptionServiceAuth(credentials)
        app.add_exception_handler(OptionDomainError, option_error_response)
    runtime = SimpleNamespace(guard=guard, current_account=verified, _bound=("fixture", target), _nonce="fixture",
        active_adapter=lambda: native, active_profile=lambda: target.profile_id,
        normalizer=SimpleNamespace(_resolve=retained_qualification,
                                   save_qualifications=AsyncMock(), replay=AsyncMock()),
        scope=RunnerOptionContext.scope, recovery_context=AsyncMock(return_value=None))
    runtime.guarded_option_order = MethodType(RunnerOptionContext.guarded_option_order, runtime)
    runner_app.state.option_context = runtime
    runner_app.state.stream_manager = manager
    runner_app.include_router(runner_router)
    runner_app.include_router(stream_router)
    runner_app.include_router(underlying_router)
    if lifecycle_sessions is not None or dispatch_sessions is not None:
        runner_app.state.option_lifecycle_archive = OptionLifecycleArchive(lifecycle_sessions or dispatch_sessions)
    if dispatch_sessions is not None:
        runner_app.state.option_dispatch_service = GuardedOptionDispatch(OptionDispatchRepository(dispatch_sessions), runtime, orders=dispatch_authority)
        runner_app.include_router(dispatch_router)
    async with options_http_client(runner_app, "http://runner") as runner_http:
        resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://runner")))
        runner = BrokerRunnerClient(resolver, options_service_token=credentials["market"])
        runner._client, runner._base_url = runner_http, "http://runner"
        runner._pubsub = bus
        orders_runner = BrokerRunnerClient(resolver, options_service_token=credentials["orders"])
        orders_runner._client, orders_runner._base_url = runner_http, "http://runner"
        account_runner = BrokerRunnerClient(resolver, options_service_token=credentials["account"])
        account_runner._client, account_runner._base_url = runner_http, "http://runner"
        market_app.state.option_market_service = OptionMarketService(runner)
        market_app.include_router(market_router)
        async with options_http_client(market_app, "http://market") as market_http:
            with patch("alpaca.data.live.websocket.websockets_legacy.connect", connect):
                try:
                    yield SimpleNamespace(client=OptionMarketClient("http://market", service_token=tokens["risk"], client=market_http), native=native,
                        runner_app=runner_app, service=market_app.state.option_market_service, orders_runner=orders_runner, account_runner=account_runner, market_runner=runner, manager=manager, sockets=sockets, bus=bus, stock_streams=stock_streams)
                finally:
                    await manager.stop_all()
                    await native._backend.close()
