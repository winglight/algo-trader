"""The admitted send flow across actual HTTP services and isolated MariaDB.

Account facts, configured fee bounds and the final broker are explicit fixtures.
The Orders/Risk/Runner services, clients, connection fence and journals are real.
"""

import asyncio
import json
import re
from contextlib import AsyncExitStack
from dataclasses import replace, asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from algo_trader_broker_sdk import OrderResult
from algo_trader_broker_sdk.serialization import trade_update_to_payload
from algo_trader_broker_adapter_alpaca_paper.adapter import AlpacaPaperAdapter
from algo_trader_broker_adapter_alpaca_paper.clients import AlpacaClients
from algo_trader_broker_adapter_alpaca_paper.settings import AlpacaPaperSettings
from algo_trader_broker_adapter_alpaca_paper.raw_stream import CapturedTradeFrame
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot, OptionAccountClient
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate
from ati_shared_sdk.common.options.exposure_client import ExposureClient
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.protection import OptionProtectionClient
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.dispatch_client import OrdersDispatchClient, RiskDispatchClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.dispatch_routes import router as dispatch_router
from src.broker_runner.admission_control import RunnerAdmissionControl, ordinary_entry
from src.broker_runner.options_context_repository import OptionContextRepository
from src.broker_runner.options_routes import router as context_router
from src.broker_runner.stock_dispatch import GuardedStockDispatch, StockDispatchRepository
from src.broker_runner.stock_control import GuardedStockControl, StockControlRepository
from src.broker_runner.trade_update_journal import TradeUpdateJournal, unsolicited_trade_update
from src.orders.repository import OrderRepository
from ati_shared_sdk.common.orders import OrderStatus, OrderSide, OrderSource
from ati_shared_sdk.common.options.cash_reduction import CashReductionQuery
from src.orders.config import OrdersServiceSettings
from src.orders.options_lease_service import RunnerOptionContextGuard
from src.orders.exposure_providers import build_cash_admission
from src.orders.options_groups import OptionOrderGroupRepository
from src.orders.options_group_service import OptionGroupService
from src.orders.routes.exposure_dispatch import router as orders_router
from src.orders.service import OrderExecutionService, OrderExecutionError
from src.orders.cash_callback_settlement import CashCallbackSettlement
from src.orders.stock_reflection import CashReflectionRepository
from src.risk_service.routes.exposure import dispatch_router as risk_router, activation_router
from src.risk_service.exposure_activation import AccountAdmissionActivation, AccountAdmissionPolicies
from src.account.options_service import OptionAccountEvidenceService
from src.account.options_projection import RunnerAccountEvidence
from tests.account.test_options_api_security import app_for as account_app
from tests.account.test_options_repository_mariadb import copy, evidence
from tests.broker_runner.test_options_context_mariadb import runtime
from tests.orders.test_exposure_planner_mariadb import environment
from tests.risk_service.test_exposure_api_security import TOKENS
from tests.risk_service.test_exposure_http_mariadb import budget

pytestmark = pytest.mark.integration


def app(*routers):
    result = FastAPI()
    result.state.options_service_auth = OptionServiceAuth({**TOKENS, "broker-runner": "b" * 32})
    result.add_exception_handler(OptionDomainError, option_error_response)
    for router in routers: result.include_router(router)
    return result


@pytest.mark.parametrize("broker", ["ALPACA", "IBKR"])
def test_cash_order_runs_through_orders_risk_account_runner_and_retains_one_native_receipt(broker, monkeypatch):
    adapter_id = "ibkr_paper" if broker == "IBKR" else "alpaca_paper"
    entry_native_id = "990" if broker == "IBKR" else "00000000-0000-4000-8000-000000000001"
    close_native_id = "991" if broker == "IBKR" else "00000000-0000-4000-8000-000000000004"
    instrument_id = "IBKR:100" if broker == "IBKR" else "ALPACA:00000000-0000-4000-8000-000000000002"
    async def scenario():
        async with environment(broker=broker) as env, AsyncExitStack() as stack:
            sql = (Path(__file__).resolve().parents[2] / "data/algo_trader.sql").read_text()
            identity = digest(env.target.account_id)
            from src.broker_runner.account_security import account_ref_hash
            native = ("DU-fixture-" if broker == "IBKR" else "fixture-") + identity
            verified_identity = account_ref_hash(f"options:{broker}:PAPER", native)
            async with env.sessions() as session:
                profile_schema = sql.split("CREATE TABLE IF NOT EXISTS broker_account_fund_state", 1)[0]
                profile_schema = "\n".join(line for line in profile_schema.splitlines() if not line.lstrip().startswith("--"))
                for statement in profile_schema.split(";"):
                    if statement.strip():
                        await session.execute(statement)
                for name in ("RUNNER_CONTEXT", "NATIVE_DISPATCH"):
                    block = sql.split(f"-- ATI_OPTIONS_V9_{name}_BEGIN")[1].split(f"-- ATI_OPTIONS_V9_{name}_END")[0]
                    block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                    for statement in block.split(";"):
                        if statement.strip(): await session.execute(statement)
                await session.execute(re.search(r"CREATE TABLE IF NOT EXISTS order_fills \([\s\S]*?\n\);", sql).group())
                await session.execute("""INSERT INTO option_broker_account_identity (account_id,broker,environment,native_identity_hash)
                    VALUES (:account,:broker,'PAPER',:hash)""", {"account": env.target.account_id, "hash": verified_identity, "broker": broker})
                await session.execute("UPDATE orders SET adapter_id=:adapter,adapter_metadata=:meta WHERE id IN (:entry,:closing)",
                    {"adapter": adapter_id, "meta": json.dumps({"schemaVersion": 1, "native": {}}),
                     "entry": env.order.id, "closing": env.other.id})
            try:
                delivery_native = {}
                context, selection, adapter, profile, _, selected = runtime(OptionContextRepository(env.sessions), identity, broker=broker)
                profile.profile_id = selected[0] = env.target.profile_id
                connection = await context.establish(replace(selection, profile_id=env.target.profile_id))
                assert connection.scope.account == env.target.account_id
                adapter.submission_gate_version = 1
                from tests.broker_sdk.test_options_contract import capability
                async def current_capabilities(scope):
                    now = datetime.now(timezone.utc)
                    return replace(capability(scope, "IMPLEMENTED"), adapter_id=adapter_id,
                        observed_at=utc_string(now), expires_at=utc_string(now + timedelta(seconds=30)))
                adapter.option_capabilities = current_capabilities
                async def native(request, gate):
                    if request.position_effect == 'CLOSE':
                        await (ib_fixture.validate(request) if broker == "IBKR" else native_adapter._validate_stock_order(request))
                    await gate.prepare()
                    gate.consume()
                    assert request.account == adapter.native and request.symbol == "SPY" and request.limit_price == 20
                    delivery = delivery_native and request.client_order_id == delivery_native['ref']
                    return OrderResult(adapter_id=adapter_id, adapter_order_id=delivery_native['native_id'] if delivery else close_native_id if request.side == "SELL" else entry_native_id, status="Submitted",
                        filled=0, remaining=request.quantity, avg_fill_price=None, contract={"symbol": "SPY", "secType": "STK"})
                adapter.place_stock_order_guarded = AsyncMock(side_effect=native)
                adapter.submit_option_order_guarded = AsyncMock()
                adapter.cancel_option_order_guarded = AsyncMock()
                adapter._backend = SimpleNamespace(get_asset=AsyncMock(return_value={
                    "id": "00000000-0000-4000-8000-000000000002", "class": "us_equity", "status": "active",
                    "tradable": True, "exchange": "ARCA", "fractionable": True}))
                adapter.qualify_contract = MethodType(AlpacaPaperAdapter.qualify_contract, adapter)
                adapter.request_contract_details = MethodType(AlpacaPaperAdapter.request_contract_details, adapter)
                adapter.qualify_cash_stock = MethodType(AlpacaPaperAdapter.qualify_cash_stock, adapter)
                if broker == "IBKR":
                    from algo_trader_broker_adapter_ibkr_paper import IBKRPaperAdapter
                    adapter.qualify_cash_stock = MethodType(IBKRPaperAdapter.qualify_cash_stock, adapter)
                    adapter.request_contract_details = AsyncMock(return_value=[dict(contract=dict(symbol="SPY",
                        secType="STK", currency="USD", conId=100), minTick="0.01", minSize="1", sizeIncrement="1")])

                # Production proof queries use the actual DB clock. Refresh
                # this old fixture's observations before starting the flow.
                env.now[0] = datetime.now(timezone.utc)
                env.repo.clock = lambda: datetime.now(timezone.utc)
                env.account.clock = lambda: datetime.now(timezone.utc)
                end = utc_string(env.now[0] + timedelta(seconds=30))
                observed, owned, caps = evidence(env.target, env.now[0])
                observed = copy(observed, snapshot_id="native-flow", source_checkpoint="native-flow")
                owned = copy(owned, checkpoint="native-flow")
                env.value = AccountEvidenceSnapshot.model_validate(await env.account.record(observed, owned, caps))
                await env.repo.install_snapshot(budget(env.value))
                fees = copy(env.fees, instrument_id=instrument_id, expires_at=end)
                policies_json = json.dumps([dict(broker=env.target.broker, environment=env.target.environment,
                    account_id=env.target.account_id, symbol="SPY", policy_id=env.policy.policy_id,
                    revision=1, fees=fees.model_dump(mode="json"))])

                runner_app = app(context_router, dispatch_router)
                runner_app.state.option_context = context
                runner_app.state.admission_control = RunnerAdmissionControl(context)
                orders_app = app(orders_router)
                env.app.include_router(risk_router)
                env.app.include_router(activation_router)
                env.app.state.options_service_auth = orders_app.state.options_service_auth
                runner_http = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"))
                orders_http = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=orders_app), base_url="http://orders"))
                resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://runner")))
                runner = BrokerRunnerClient(resolver, options_service_token=TOKENS["orders"])
                runner._client, runner._base_url = runner_http, "http://runner"
                risk_runner = BrokerRunnerClient(resolver, options_service_token=TOKENS["risk"])
                risk_runner._client, risk_runner._base_url = runner_http, "http://runner"
                async with ordinary_entry(runner_app, adapter):
                    pass  # The original entry remains available before coordination.
                guard = RunnerOptionContextGuard(runner)
                class FreshBroker:
                    values = None
                    spent = Decimal(0)
                    projection = None
                    delivery_positions = None
                    delivery_events = []
                    delivery_ownership = None
                    async def guard_target(self, target):
                        await guard.guard(target)
                    async def option_account_observation(self, target):
                        native = await self.projection.option_account_observation(target) if self.projection is not None else None
                        env.now[0] = datetime.now(timezone.utc)
                        self.values = evidence(target, env.now[0])
                        snapshot = native.snapshot_id if native is not None else "activation-native-" + str(self.spent)
                        overrides = {} if self.delivery_positions is None else dict(
                            positions=[copy(item,broker_as_of=utc_string(env.now[0]),received_at=utc_string(env.now[0])).model_dump(mode='json') for item in self.delivery_positions],
                            lifecycle_events=[item.model_dump(mode='json') for item in self.delivery_events])
                        return copy(self.values[0], snapshot_id=snapshot, source_checkpoint=snapshot, **overrides,
                            cash_executions=native.cash_executions if native is not None else [],
                            stock_inventory=None if native is None else native.stock_inventory,
                            cash_available=str(Decimal(self.values[0].cash_available) - self.spent),
                            option_buying_power=str(Decimal(self.values[0].option_buying_power) - self.spent))
                    async def option_account_capabilities(self, target):
                        if self.values is None:
                            await self.option_account_observation(target)
                        return self.values[2]
                broker_source = FreshBroker()
                async def ownership(target):
                    if broker_source.delivery_ownership is not None:
                        return await broker_source.delivery_ownership.option_ownership(target)
                    _, current_ownership, _ = evidence(target, datetime.now(timezone.utc))
                    return copy(current_ownership, checkpoint="activation-native")
                account_source = OptionAccountEvidenceService(env.account, broker=broker_source,
                    orders=SimpleNamespace(option_ownership=ownership))
                account_http = await stack.enter_async_context(httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=account_app(account_source)), base_url="http://account"))
                remote_account = OptionAccountClient("http://account", service_token=TOKENS["risk"], client=account_http)
                env.service.account = remote_account
                orders_app.state.exposure_dispatch_repository = env.dispatch_repo
                orders_app.state.exposure_dispatch_guard = guard
                admission = build_cash_admission(env.dispatch_repo, policies_json=policies_json, runner=runner,
                    guard=guard, account=remote_account, risk=env.client)
                env.order.adapter_id = adapter_id
                env.submission.order_source = OrderSource.OPTIONS
                runner_app.state.stock_dispatch_service = GuardedStockDispatch(StockDispatchRepository(env.sessions), context,
                    orders=OrdersDispatchClient("http://orders", service_token="b" * 32, client=orders_http),
                    risk=RiskDispatchClient("http://risk", service_token="b" * 32, client=env.client._client))
                service = OrderExecutionService(OrderRepository(env.sessions), OrdersServiceSettings(), exposure_admission=admission,
                                                guarded_runner_client=runner, ib_client_factory=lambda: runner)
                callbacks = TradeUpdateJournal(env.sessions)
                await callbacks.ensure_schema()
                runner_app.state.stock_control_service = GuardedStockControl(runner_app.state.stock_dispatch_service,
                    StockControlRepository(env.sessions), callbacks)
                env.service.terminal_orders = OptionOrdersClient("http://orders", service_token=TOKENS["risk"], client=orders_http)
                orders_app.state.order_service = service
                orders_app.state.option_group_service = OptionGroupService(OptionOrderGroupRepository(env.sessions),
                    guard=guard, runner=runner, risk=OptionProtectionClient("http://risk",
                        service_token=TOKENS["orders"], client=env.client._client))
                account_policies = AccountAdmissionPolicies(json.dumps([dict(account=env.scope.model_dump(),
                    policy_id="main-flow-account", revision=1, source_ref="explicit-synthetic-risk-bound",
                    cash_estimator_certification="PAPER_CERTIFIED", baseline_open_risk_cash="0",
                    max_open_risk_cash="100", bp_limit_cash="10000", as_of=utc_string(env.now[0]), expires_at=end)]))
                env.service.certified_sources.clear()
                env.app.state.account_admission_activation = AccountAdmissionActivation(env.service, policies=account_policies,
                    orders=OptionOrdersClient("http://orders", service_token=TOKENS["risk"], client=orders_http), runner=risk_runner)
                async with env.sessions() as session:
                    await session.execute("UPDATE account_exposure_budget SET options_enabled=FALSE,all_order_writers_admission_version=0 WHERE account_key=:key",
                        {"key": env.scope.key})
                activation_client = ExposureClient("http://risk", service_token=TOKENS["options"], client=env.client._client)
                activate = AccountAdmissionActivate(context=env.target, command_id="main-flow-activate")
                receipt = await activation_client.activate_account(activate)
                assert receipt.options_enabled and receipt.all_order_writers_admission_version == 1
                assert await activation_client.activate_account(activate) == receipt
                # A retained activation is not authority after the operator
                # removes this account from the current server allowlist.
                installed_rules = account_policies.rules
                account_policies.rules = ()
                with pytest.raises(OptionDomainError, match="ADMISSION_POLICY_UNAVAILABLE"):
                    async with env.sessions() as session:
                        env.repo._ready(await env.repo._lock(session, env.scope.key), env.repo._now())
                account_policies.rules = installed_rules
                async with env.sessions() as session:
                    env.repo._ready(await env.repo._lock(session, env.scope.key), env.repo._now())
                with pytest.raises(OptionDomainError, match="ACCOUNT_ADMISSION_REQUIRED"):
                    async with ordinary_entry(runner_app, adapter):
                        raise AssertionError("Ordinary entry bypassed coordinated admission")
                async def send(intent):
                    return await service._submit_to_ib(submission=env.submission, sec_type="STK", exchange="SMART",
                        currency="USD", tif="DAY", admission_intent=intent)
                result = await admission.dispatch(env.order, env.submission, send)
                assert result.adapter_order_id == entry_native_id
                await service._finalise_submission(await service.repository.get_by_id(env.order.id),
                    env.submission, result, "STK", "SMART", "DAY")
                retained = await env.dispatch_repo.get(env.target, env.order.id)
                assert retained["phase"] == "ACKNOWLEDGED" and retained["native_dispatch"].stock.quantity == "1"
                assert retained["estimate"].instrument.instrument_id == fees.instrument_id
                assert retained["estimate"].instrument.price_step == "0.01" and retained["estimate"].required_cash == "22"
                if broker == "ALPACA":
                    adapter._backend.get_asset.assert_awaited_once_with("SPY")
                else:
                    adapter.request_contract_details.assert_awaited_once()
                env.policies.resolve.assert_not_awaited()
                env.instruments.qualify.assert_not_awaited()
                assert (await env.client.get(retained["reservation_id"], env.target)).status == "COMMITTED"
                # Recover the same HTTP command after a process-level service
                # replacement; the original acknowledgement needs no new send.
                runner_app.state.stock_dispatch_service = GuardedStockDispatch(StockDispatchRepository(env.sessions), context, orders=None, risk=None)
                runner_app.state.admission_control = RunnerAdmissionControl(context)
                assert (await runner.admission_fence(env.target)).required
                repeated = await runner.place_guarded_stock_order(retained["native_dispatch"])
                assert repeated == result
                adapter.place_stock_order_guarded.assert_awaited_once()
                deletes, native_position = [], [0]
                close_client_id = env.target.account_id + "-close"
                entry_client_id = retained["native_dispatch"].stock.client_order_id
                execution_id = "0001.fixture.990.01" if broker == "IBKR" else "00000000-0000-4000-8000-000000000003"

                async def fixture_clock():
                    # The simulated broker and archive share a clock. Using
                    # the host clock here races Docker's guest clock.
                    async with env.sessions() as session:
                        clock = (await session.execute('SELECT UTC_TIMESTAMP(6) AS now')).mappings().one()
                    return clock['now'].replace(tzinfo=timezone.utc)

                async def accept_update(update):
                    payload = trade_update_to_payload(update)
                    assert unsolicited_trade_update(payload)
                    if update.adapter_order_id == delivery_native.get('native_id'):
                        message = payload['message']
                        wrong_account = {**payload, 'message': {**message, 'account': 'other-account',
                            'order': {**message['order'], 'account': 'other-account'}}}
                        assert not await service.apply_retained_trade_callback(wrong_account)
                    await callbacks.append(payload)
                    applied = await service.apply_retained_trade_callback(payload)
                    assert applied == (update.client_order_id != "external-position-fixture"), payload

                if broker == "IBKR":
                    from tests.orders.ib_cash_native_fixture import IBCashNativeFixture
                    ib_fixture = IBCashNativeFixture(monkeypatch, adapter.native, deletes)
                    stack.push_async_callback(ib_fixture.close)
                    native_adapter = ib_fixture.adapter

                    async def publish(native_id, reference, side, quantity, status, **values):
                        event_time = await fixture_clock()
                        for update in ib_fixture.publish(native_id, reference, side, quantity, status, **values):
                            await accept_update(replace(update, event_time=event_time))

                    async def observe_position():
                        ib_fixture.position(native_position[0])
                else:
                    def transport(request):
                        assert request.url.host == "paper-api.alpaca.markets"
                        if request.method == "GET" and request.url.path == "/v2/account":
                            return httpx.Response(200, json=dict(id=adapter.native, currency="USD", equity="100",
                                cash="80", buying_power="80", options_buying_power="80"))
                        if request.method == "DELETE" and request.url.path == "/v2/orders/" + entry_native_id:
                            deletes.append(request)
                            return httpx.Response(204)
                        raise AssertionError(f"Unexpected outbound broker request: {request.method} {request.url.path}")

                    settings = dict(alpaca_api_key_id="fixture-key", alpaca_secret_key="fixture-secret")
                    backend = AlpacaClients(AlpacaPaperSettings.from_mapping(settings),
                                            option_http_transport=httpx.MockTransport(transport))
                    backend._trading = SimpleNamespace(get_account=lambda: dict(
                        id=adapter.native, currency="USD", equity="100", cash="80", buying_power="80",
                        options_buying_power="80"))
                    native_adapter = AlpacaPaperAdapter(settings, backend=backend)
                    native_adapter._connected, native_adapter._account_id = True, adapter.native
                    backend.get_asset = adapter._backend.get_asset
                    native_adapter.set_trade_update_handler(accept_update)

                    async def publish(native_id, reference, side, quantity, status, *, filled=0,
                                      execution_id=None, position=None):
                        event = "fill" if execution_id is not None else status
                        order = dict(id=native_id, asset_id=instrument_id.split(":", 1)[1],
                            asset_class="us_equity", order_class="simple", client_order_id=reference,
                            symbol="SPY", side=side.lower(), type="limit", time_in_force="day",
                            qty=str(quantity), limit_price="20", status=status, filled_qty=str(filled))
                        update = dict(order=order, event=event, timestamp=utc_string(await fixture_clock()))
                        if execution_id is not None:
                            update.update(execution_id=execution_id, qty=str(filled), price="20",
                                          position_qty=str(position))
                        frame = CapturedTradeFrame(json.dumps({"stream": "trade_updates", "data": update}).encode(), None)
                        await native_adapter._handle_native_trade_update(frame, native_adapter._stock_callbacks,
                                                                          adapter.native)

                    async def observe_position():
                        if await native_adapter.observed_stock_quantity("SPY") != native_position[0]:
                            await publish("00000000-0000-4000-8000-000000000008", "external-position-fixture",
                                          "BUY", 1, "filled", filled=1, execution_id="external-position-execution",
                                          position=native_position[0])
                        assert await native_adapter.observed_stock_quantity("SPY") == native_position[0]

                async def retain(raw):
                    return sha256(raw).hexdigest()

                async def account_state(scope):
                    return await native_adapter.option_account_state(scope, retain_lifecycle=retain)

                adapter.cash_order_control_version = 1
                adapter.bind_option_account = native_adapter.bind_option_account
                adapter.cancel_cash_order_from_callback = native_adapter.cancel_cash_order_from_callback
                original = await env.client.get(retained["reservation_id"], env.target)
                worker = CashCallbackSettlement(service)
                assert await worker.tick() == []
                assert worker.last_errors[env.order.id] == "CASH_CALLBACK_PENDING"
                assert await env.client.get(retained["reservation_id"], env.target) == original
                await publish(entry_native_id, entry_client_id, "BUY", 1, "new")
                with pytest.raises(OrderExecutionError, match="EXPOSURE_UNRESOLVED"):
                    await service._cancel_record(await service._repository.get_by_id(env.order.id))
                assert (await env.client.get(retained["reservation_id"], env.target)).status == "COMMITTED"
                assert await worker.tick() == []  # Cancel transport acceptance cannot release anything.
                assert len(deletes) == 1
                with pytest.raises(OrderExecutionError, match="EXPOSURE_UNRESOLVED"):
                    await service._cancel_record(await service._repository.get_by_id(env.order.id))
                assert len(deletes) == 1
                # The status arrives before the execution in a cancel/fill race.
                await publish(entry_native_id, entry_client_id, "BUY", 1, "filled", filled=1)
                assert await worker.tick() == []
                assert worker.last_errors[env.order.id] == "EXPOSURE_FILLS_INCOMPLETE"
                assert await env.client.get(retained["reservation_id"], env.target) == original
                native_position[0] = 1
                broker_source.spent = Decimal(20)
                for _ in range(2):
                    await publish(entry_native_id, entry_client_id, "BUY", 1, "filled", filled=1,
                                  execution_id=execution_id, position=native_position[0])
                assert await worker.tick() == [env.order.id], worker.last_errors
                completed = await service._repository.get_by_id(env.order.id)
                assert completed.status == OrderStatus.FILLED and completed.remaining_quantity == 0
                reflection = CashReflectionRepository(env.dispatch_repo)
                assert (await reflection.reflected(env.target, env.order.id)).status == "REFLECTED"
                restarted = CashCallbackSettlement(service)
                assert await restarted.tick() == []  # Persistent settlement removes completed work.
                reflected = await env.client.get(retained["reservation_id"], env.target)
                assert reflected.status == "REFLECTED" and reflected.remaining_bp_cash == original.remaining_bp_cash
                assert reflected.held_risk_cash == retained["receipt"].held_risk_cash and Decimal(reflected.held_risk_cash) > 0
                assert len(deletes) == 1
                async with env.sessions() as session:
                    native_row = (await session.execute("SELECT * FROM broker_cash_cancel WHERE account_key=:key", {"key": env.scope.key})).mappings().one()
                    assert native_row["phase"] == "REQUESTED" and native_row["native_payload"] and native_row["native_hash"]
                    terminal = (await session.execute("SELECT evidence_hash FROM order_cash_reflection WHERE account_key=:key", {"key": env.scope.key})).mappings().one()
                    ledger = await env.repo.get(env.scope, retained["reservation_id"])
                    assert ledger["reflection_evidence_ref"] == terminal["evidence_hash"]
                    assert ledger["release_evidence_ref"] is None
                await worker.tick()
                assert len(deletes) == 1
                assert (await env.client.get(retained["reservation_id"], env.target)).resource_version == reflected.resource_version
                # Continue the same position through the existing controlled
                # send path. Orders reserves original executions; halt only
                # prevents opening, not this independently proved reduction.
                runner_app.state.stock_dispatch_service = GuardedStockDispatch(StockDispatchRepository(env.sessions), context,
                    orders=OrdersDispatchClient("http://orders", service_token="b" * 32, client=orders_http),
                    risk=RiskDispatchClient("http://risk", service_token="b" * 32, client=env.client._client))
                await observe_position()
                close_submission = replace(env.submission, side=OrderSide.SELL, position_effect="CLOSE", reduce_only=True,
                    parent_order_id=str(env.order.id), client_order_id=close_client_id,
                    metrics_owner_id=retained["request"].claim.owner_id)
                env.other.adapter_id, env.other.entry_order_links = adapter_id, []
                current_account = await remote_account.snapshot(env.target, refresh=True)
                await env.repo.refresh_account(current_account)
                async with env.sessions() as session:
                    # At the original activation expiry, only a proved exit
                    # remains admissible. Refresh the copied gate input's funds
                    # timestamp without changing any persisted broker facts.
                    gate_budget = await env.repo._lock(session, env.scope.key)
                    expiry = utc_datetime(installed_rules[0].expires_at).replace(tzinfo=None)
                    gate_budget['as_of'] = expiry
                    with pytest.raises(OptionDomainError, match="ADMISSION_POLICY_UNAVAILABLE"):
                        env.repo._ready(gate_budget, expiry)
                    env.repo._ready(gate_budget, expiry, reducing=True)
                    await session.execute("UPDATE account_exposure_budget SET global_halt=TRUE WHERE account_key=:key", {"key": env.scope.key})
                account_policies.rules = ()
                async def close_send(intent):
                    return await service._submit_to_ib(submission=close_submission, sec_type="STK", exchange="SMART",
                        currency="USD", tif="DAY", admission_intent=intent)
                close_receipt = await admission.dispatch(env.other, close_submission, close_send)
                assert close_receipt.adapter_order_id == close_native_id
                await service._finalise_submission(await service.repository.get_by_id(env.other.id),
                    close_submission, close_receipt, "STK", "SMART", "DAY")
                closing = await env.dispatch_repo.get(env.target, env.other.id)
                assert closing["request"].claim.opening_or_reducing == "REDUCING"
                assert closing["receipt"].held_risk_cash == "0" and closing["estimate"].required_cash == "1"
                proof = await env.service.terminal_orders.cash_reduction(CashReductionQuery(context=env.target,
                    reduction_ref=closing["request"].claim.reduction_ref))
                assert proof.allocation.quantity == 1 and proof.allocation.lots[0].entry_order_id == env.order.id
                # The same owned share cannot be allocated to another close.
                from src.orders.cash_reduction import CashReductionRepository
                with pytest.raises(OptionDomainError, match="CASH_OWNERSHIP_EXCEEDED"):
                    await CashReductionRepository(env.dispatch_repo).prepare(env.target,
                        SimpleNamespace(id=env.other.id + 100000, entry_order_links=[]), close_submission,
                        closing["estimate"].instrument, closing["request"].claim.owner_domain,
                        closing["request"].claim.owner_id, "f" * 64)
                native_position[0] = 0
                closing_execution = "0001.fixture.991.01" if broker == "IBKR" else "00000000-0000-4000-8000-000000000005"
                await publish(close_native_id, close_client_id, "SELL", 1, "new")
                await publish(close_native_id, close_client_id, "SELL", 1, "filled", filled=1,
                              execution_id=closing_execution, position=0)
                assert await worker.tick() == [env.other.id], worker.last_errors
                async with env.sessions() as session:
                    lot = (await session.execute("SELECT * FROM order_cash_close_lot WHERE account_key=:key", {"key": env.scope.key})).mappings().one()
                    assert lot["active_quantity"] == lot["consumed_quantity"] == 1
                flat_receipt = await env.client.get(retained["reservation_id"], env.target)
                assert flat_receipt.status == "RELEASED", worker.last_errors
                assert (await env.client.get(closing["reservation_id"], env.target)).status == "RELEASED"
                async with env.sessions() as session:
                    release = (await session.execute("SELECT * FROM order_cash_risk_release WHERE account_key=:key", {"key": env.scope.key})).mappings().one()
                    assert release["order_id"] == env.order.id
                    active_risk = (await session.execute("SELECT COALESCE(SUM(held_risk_cash),0) AS risk FROM account_exposure_claims WHERE account_key=:key AND status IN ('HELD','COMMITTED','REFLECTED')", {"key": env.scope.key})).mappings().one()
                    assert active_risk["risk"] == 0
                assert not worker.last_errors
                assert await CashCallbackSettlement(service).tick() == []
                assert (await env.client.get(retained["reservation_id"], env.target)).resource_version == flat_receipt.resource_version
                broker_source.projection = RunnerAccountEvidence(SimpleNamespace(option_account_state=account_state,
                    option_recovery_context=AsyncMock(return_value=None)))
                service._broker_manifest_cache = asdict(native_adapter.manifest())
                from tests.orders.delivery_close_main_flow import delivery_exit_main_flow
                await delivery_exit_main_flow(SimpleNamespace(env=env,broker_source=broker_source,remote_account=remote_account,
                    service=service,worker=worker,guard=guard,orders_app=orders_app,orders_http=orders_http,
                    adapter=adapter,adapter_id=adapter_id,delivery_native=delivery_native,publish=publish,
                    native_position=native_position,observe_position=observe_position,broker=broker))
            finally:
                async with env.sessions() as session:
                    for table in ("order_cash_risk_release", "order_cash_close_lot", "order_cash_reduction", "order_cash_reflection", "order_cash_terminal", "order_cash_control", "broker_cash_order_evidence", "broker_cash_cancel"):
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": env.scope.key})
                    await session.execute("DELETE FROM broker_stock_dispatch WHERE account_key=:key", {"key": env.scope.key})
                    if delivery_native.get('local_order_id'):
                        close_id=delivery_native['local_order_id']
                        await session.execute('DELETE FROM order_exposure_dispatch WHERE order_id=:id',{'id':close_id})
                        await session.execute('DELETE FROM order_fills WHERE order_id=:id',{'id':close_id})
                        await session.execute('DELETE FROM orders WHERE id=:id',{'id':close_id})
                    await session.execute("DELETE FROM option_account_lifecycle WHERE account_key=:key", {"key": env.scope.key})
                    await session.execute("DELETE FROM broker_account_admission_fence WHERE account_id=:id", {"id": env.target.account_id})
                    await session.execute("DELETE FROM option_broker_connection WHERE account_id=:id", {"id": env.target.account_id})
                    await session.execute("DELETE FROM option_broker_account_identity WHERE account_id=:id", {"id": env.target.account_id})
    asyncio.run(scenario())
