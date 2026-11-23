"""Authenticated Orders HTTP to existing Runner writer, with a fake native adapter."""
import ast
import time
from asyncio import Lock
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from algo_trader_broker_sdk import FutureOrderRequest, OrderResult
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.copilot_conditional_dispatch import ConditionalDispatch
from src.broker_runner.dispatch_routes import router
from src.orders import copilot_conditional_dispatch as orders

from test_copilot_conditional_entry import Authority

COMMAND = "copilot-plan:" + "1" * 64
ORDERS = "fixture-orders-role---" * 2
OTHER = "fixture-risk-role----" * 2


class Control:
    def __init__(self):
        self._writes = Lock()
        self.ordinary_context = Authority()
        self.checks = []

    @asynccontextmanager
    async def ordinary(self, active, request):
        async with self._writes:
            target = await self.verify_ordinary(active, request)
            yield target

    async def verify_ordinary(self, active, request):
        assert self._writes.locked()
        assert active is self.ordinary_context.adapter
        self.checks.append(request.client_order_id)
        return self.ordinary_context.scope


def actual_orders_method():
    path = Path(__file__).resolve().parents[2] / "src" / "orders" / "service.py"
    tree = ast.parse(path.read_text())
    fn = next(method for cls in tree.body if isinstance(cls, ast.ClassDef) for method in cls.body
              if isinstance(method, ast.AsyncFunctionDef) and method.name == "_submit_to_ib")
    tree.body = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), fn]
    scope = {"__name__":"src.orders.service", "__package__":"src.orders",
             "FutureOrderRequest":FutureOrderRequest, "require":require, "time":time}
    exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), scope)
    return scope[fn.name]


class FakeRunnerHttp:
    def __init__(self, client):
        self.client = client
        self._options_service_token = ORDERS
        self.calls = []

    async def _post(self, path, payload, *, headers):
        response = await self.client.post(path, headers=headers, json=payload)
        self.calls.append((path, response.status_code))
        response.raise_for_status()
        return response.json()

    async def _post_order(self, path, payload, *, headers):
        return await self._post(path, payload, headers=headers)


class ConditionalOrdersRunnerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = datetime(2026, 11, 23, 14, 40, tzinfo=timezone.utc)
        self.app = FastAPI()
        self.app.add_exception_handler(OptionDomainError, option_error_response)
        self.app.include_router(router)
        self.app.state.options_service_auth = OptionServiceAuth({"orders":ORDERS, "risk":OTHER})
        self.control = self.app.state.admission_control = Control()
        self.app.state.copilot_conditional_dispatch = ConditionalDispatch(clock=lambda:self.now)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://unit.test")
        self.addAsyncCleanup(self.client.aclose)
        self.runner = FakeRunnerHttp(self.client)
        self.authority = self.control.ordinary_context
        self.original_submit = self.authority.submit

        async def actual_submit(future, gate):
            assert self.control._writes.locked()
            await self.original_submit(future, gate)
            return OrderResult("ibkr_paper", "123", "Submitted", 0, 1, None, {"conId":42})

        self.authority.adapter.place_conditional_future_order_guarded = actual_submit
        self.submission = SimpleNamespace(
            raw_payload={"metadata":{"runtime_source":"copilot", "executionPurpose":"VALIDATION",
                                     "entrySignal":{"referenceLevels":{"copilotStop":25859.75,"copilotTarget":25953.25}}}},
            symbol="MNQ", side=SimpleNamespace(value="BUY"), quantity=1,
            order_type=SimpleNamespace(value="LMT"), limit_price=25889.0,
            last_trade_date="", local_symbol="MNQZ6", account="fake-paper",
            reduce_only=False, command_id=COMMAND, client_order_id="fixture-stable",
        )
        self.standard = SimpleNamespace(place_future_order=AsyncMock(return_value="ordinary"))
        self.owner = SimpleNamespace(
            _native_position_effect=lambda s:"OPEN",
            _guarded_runner_client=self.runner, _ensure_ib_client=AsyncMock(return_value=self.standard),
            _contract_id_from_submission=lambda s:42,
        )
        self.output = actual_orders_method()

    def proof(self, token):
        return {"token":token, "riskCheckedAt":self.now.timestamp(), "quoteCheckedAt":self.now.timestamp()}

    async def bind(self, *, command=COMMAND):
        return await orders.bind(self.runner, command_id=command, contract_id=42, local_symbol="MNQZ6",
                                 expires_at=(self.now+timedelta(minutes=15)).timestamp())

    async def execute(self, token, *, tif="IOC"):
        self.submission.copilot_conditional_release = self.proof(token)
        return await self.output(self.owner, submission=self.submission, sec_type="FUT", exchange="CME",
                                 currency="USD", tif=tif)

    async def test_exact_orders_future_has_one_authenticated_native_writer(self):
        arm = await self.bind()
        self.assertNotIn("nativeAccount", self.submission.raw_payload["metadata"])
        order = await self.execute(arm["token"])
        self.assertEqual(order.adapter_order_id, "123")
        self.owner._ensure_ib_client.assert_not_awaited()
        self.assertEqual(self.control.checks, ["fixture-stable", "fixture-stable"])
        written, = self.authority.native_sends
        self.assertEqual((written.tif, written.account, written.contract_id, written.limit_price),
                         ("IOC", arm["nativeAccount"], 42, 25889.0))
        with self.assertRaises(httpx.HTTPStatusError):
            await self.execute(arm["token"])
        self.assertEqual(len(self.authority.native_sends), 1)

    async def test_untrusted_caller_cannot_bind(self):
        self.runner._options_service_token = OTHER
        with self.assertRaises(httpx.HTTPStatusError) as exc:
            await self.bind()
        self.assertEqual(exc.exception.response.status_code, 403)

    async def test_disabled_adapter_cannot_bind(self):
        self.authority.adapter.conditional_future_ioc_version = 0
        with self.assertRaises(httpx.HTTPStatusError) as exc:
            await self.bind()
        self.assertEqual(exc.exception.response.status_code, 503)
        self.assertEqual(self.authority.native_sends, [])

    async def test_switch_since_explicit_arm_never_hits_new_connection(self):
        arm = await self.bind()
        self.authority.scope = SimpleNamespace(environment="PAPER", native_account="other-paper", epoch=2)
        with self.assertRaises(httpx.HTTPStatusError):
            await self.execute(arm["token"])
        self.assertEqual(self.authority.native_sends, [])

    async def test_after_runner_restart_no_retained_bind_and_no_fallback(self):
        arm = await self.bind()
        self.app.state.copilot_conditional_dispatch = ConditionalDispatch(clock=lambda:self.now)
        with self.assertRaises(httpx.HTTPStatusError):
            await self.execute(arm["token"])
        self.owner._ensure_ib_client.assert_not_awaited()
        self.assertEqual(self.authority.native_sends, [])

    async def test_day_cannot_bypass_or_fall_back_to_ordinary(self):
        arm = await self.bind()
        with self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_ENTRY_INVALID"):
            await self.execute(arm["token"], tif="DAY")
        self.owner._ensure_ib_client.assert_not_awaited()
        self.assertEqual(self.authority.native_sends, [])

    async def test_ordinary_futures_keep_standard_client_and_day_without_conditional_metadata(self):
        self.submission.copilot_conditional_release = None
        self.submission.raw_payload = {}
        self.submission.multiplier = self.submission.trading_class = self.submission.stop_price = None
        receipt = await self.output(self.owner, submission=self.submission, sec_type="FUT", exchange="CME",
                                    currency="USD", tif="DAY")
        self.assertEqual(receipt, "ordinary")
        written = self.standard.place_future_order.await_args.args[0]
        self.assertEqual(written.tif, "DAY")
        self.assertIsNone(written.account)
        self.assertEqual(self.runner.calls, [])

    async def test_no_ordinary_scope_is_a_hard_fence_even_without_quantity_policy(self):
        arm = await self.bind()

        @asynccontextmanager
        async def no_quantities(_active, _request):
            async with self.control._writes:
                yield None

        self.control.ordinary = no_quantities
        with self.assertRaises(httpx.HTTPStatusError) as exc:
            await self.execute(arm["token"])
        self.assertEqual(exc.exception.response.json()["error"]["code"], "COPILOT_CONDITIONAL_BINDING_CHANGED")
        self.assertEqual(self.authority.native_sends, [])
        self.owner._ensure_ib_client.assert_not_awaited()
