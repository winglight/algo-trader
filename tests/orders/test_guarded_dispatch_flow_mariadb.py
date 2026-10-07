"""The admitted send flow across actual HTTP services and isolated MariaDB.

Account facts, qualification/policy and the final broker are explicit fixtures.
The Orders/Risk/Runner services, clients, connection fence and journals are real.
"""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from algo_trader_broker_sdk import OrderResult
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.dispatch_client import OrdersDispatchClient, RiskDispatchClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.dispatch_routes import router as dispatch_router
from src.broker_runner.options_context_repository import OptionContextRepository
from src.broker_runner.options_routes import router as context_router
from src.broker_runner.stock_dispatch import GuardedStockDispatch, StockDispatchRepository
from src.orders.config import OrdersServiceSettings
from src.orders.options_lease_service import RunnerOptionContextGuard
from src.orders.routes.exposure_dispatch import router as orders_router
from src.orders.service import OrderExecutionService
from src.risk_service.routes.exposure import dispatch_router as risk_router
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


def test_cash_order_runs_through_orders_risk_account_runner_and_retains_one_native_receipt():
    async def scenario():
        async with environment() as env, AsyncExitStack() as stack:
            sql = (Path(__file__).resolve().parents[2] / "data/algo_trader.sql").read_text()
            identity = digest(env.target.account_id)
            async with env.sessions() as session:
                for name in ("RUNNER_CONTEXT", "NATIVE_DISPATCH"):
                    block = sql.split(f"-- ATI_OPTIONS_V9_{name}_BEGIN")[1].split(f"-- ATI_OPTIONS_V9_{name}_END")[0]
                    block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                    for statement in block.split(";"):
                        if statement.strip(): await session.execute(statement)
                await session.execute("""INSERT INTO option_broker_account_identity (account_id,broker,environment,native_identity_hash)
                    VALUES (:account,'ALPACA','PAPER',:hash)""", {"account": env.target.account_id, "hash": identity})
            try:
                context, selection, adapter, profile, _, selected = runtime(OptionContextRepository(env.sessions), identity)
                profile.profile_id = selected[0] = env.target.profile_id
                connection = await context.establish(replace(selection, profile_id=env.target.profile_id))
                assert connection.scope.account == env.target.account_id
                adapter.submission_gate_version = 1
                async def native(request, gate):
                    await gate.prepare()
                    gate.consume()
                    assert request.account == adapter.native and request.symbol == "SPY" and request.limit_price == 20
                    return OrderResult(adapter_id="alpaca_paper", adapter_order_id="synthetic-native-order", status="Submitted",
                        filled=0, remaining=1, avg_fill_price=None, contract={"symbol": "SPY", "secType": "STK"})
                adapter.place_stock_order_guarded = AsyncMock(side_effect=native)

                # Production proof queries use the actual DB clock. Refresh
                # this old fixture's observations before starting the flow.
                env.now[0] = datetime.now(timezone.utc)
                end = utc_string(env.now[0] + timedelta(seconds=30))
                observed, owned, caps = evidence(env.target, env.now[0])
                observed = copy(observed, snapshot_id="native-flow", source_checkpoint="native-flow")
                owned = copy(owned, checkpoint="native-flow")
                env.value = AccountEvidenceSnapshot.model_validate(await env.account.record(observed, owned, caps))
                await env.repo.install_snapshot(budget(env.value))
                env.policies.resolve.return_value = copy(env.policy, as_of=utc_string(env.now[0]), expires_at=end,
                    fees=copy(env.fees, expires_at=end))
                env.instruments.qualify.return_value = copy(env.instrument, as_of=utc_string(env.now[0]), expires_at=end)

                runner_app = app(context_router, dispatch_router)
                runner_app.state.option_context = context
                orders_app = app(orders_router)
                env.app.include_router(risk_router)
                env.app.state.options_service_auth = orders_app.state.options_service_auth
                runner_http = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"))
                orders_http = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=orders_app), base_url="http://orders"))
                resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://runner")))
                runner = BrokerRunnerClient(resolver, options_service_token=TOKENS["orders"])
                runner._client, runner._base_url = runner_http, "http://runner"
                guard = RunnerOptionContextGuard(runner)
                orders_app.state.exposure_dispatch_repository = env.dispatch_repo
                orders_app.state.exposure_dispatch_guard = guard
                env.admission.guard = guard
                runner_app.state.stock_dispatch_service = GuardedStockDispatch(StockDispatchRepository(env.sessions), context,
                    orders=OrdersDispatchClient("http://orders", service_token="b" * 32, client=orders_http),
                    risk=RiskDispatchClient("http://risk", service_token="b" * 32, client=env.client._client))
                service = OrderExecutionService(SimpleNamespace(), OrdersServiceSettings(), exposure_admission=env.admission,
                                                guarded_runner_client=runner)
                async def send(intent):
                    return await service._submit_to_ib(submission=env.submission, sec_type="STK", exchange="SMART",
                        currency="USD", tif="DAY", admission_intent=intent)
                result = await env.admission.dispatch(env.order, env.submission, send)
                assert result.adapter_order_id == "synthetic-native-order"
                retained = await env.dispatch_repo.get(env.target, env.order.id)
                assert retained["phase"] == "ACKNOWLEDGED" and retained["native_dispatch"].stock.quantity == "1"
                assert (await env.client.get(retained["reservation_id"], env.target)).status == "COMMITTED"
                # Recover the same HTTP command after a process-level service
                # replacement; the original acknowledgement needs no new send.
                runner_app.state.stock_dispatch_service = GuardedStockDispatch(StockDispatchRepository(env.sessions), context, orders=None, risk=None)
                repeated = await runner.place_guarded_stock_order(retained["native_dispatch"])
                assert repeated == result
                adapter.place_stock_order_guarded.assert_awaited_once()
            finally:
                async with env.sessions() as session:
                    await session.execute("DELETE FROM broker_stock_dispatch WHERE account_key=:key", {"key": env.scope.key})
                    await session.execute("DELETE FROM option_broker_connection WHERE account_id=:id", {"id": env.target.account_id})
                    await session.execute("DELETE FROM option_broker_account_identity WHERE account_id=:id", {"id": env.target.account_id})
    asyncio.run(scenario())
