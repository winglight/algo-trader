"""Strategy ASGI → original Risk → private Orders → authenticated Runner → fake native."""
import ast
import httpx
from fastapi import FastAPI
from contextlib import asynccontextmanager
import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.http_errors import option_error_response
from src.copilot_conditional_service_auth import PREFIX, token_or_none
from src.orders import copilot_conditional_dispatch as transport
from src.strategy_spec_service.copilot_conditional_paper import ConditionalOrdersServiceClient, ConditionalPaperAuthority
from src.strategy_spec_service.copilot_conditional_state import QuoteEvidence
from src.strategy_spec_service.copilot_order_protection import active_records

import test_copilot_conditional_dispatch as lane_fixture


def _spec_fixture_module():
    path = Path(__file__).resolve().parents[1] / "strategy_spec_service" / "test_copilot_conditional_api.py"
    spec = importlib.util.spec_from_file_location("conditional_spec_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


spec_fixture = _spec_fixture_module()


def ordinary_intent_guard():
    path = Path(__file__).resolve().parents[2] / "src" / "orders" / "service.py"
    tree = ast.parse(path.read_text())
    fn = next(method for cls in tree.body if isinstance(cls, ast.ClassDef) for method in cls.body
              if isinstance(method, ast.AsyncFunctionDef) and method.name == "_submit_order_intent")
    tree.body = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), fn]
    scope = {"require":require}
    exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), scope)
    return scope[fn.name]


def private_orders_router():
    path = Path(__file__).resolve().parents[2] / "src" / "orders" / "routes" / "copilot_conditional.py"
    spec = importlib.util.spec_from_file_location("fixture_private_orders_router", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.router


CREDENTIAL = "fixture_strategy_orders_scoped_auth_token"


class ScopedOrdersHttp:
    def __init__(self, http):
        self.http = http
        self.requests = []

    async def _request(self, method, path, *, json, headers, ensure_ready, retry_attempts):
        assert method == "POST" and ensure_ready is False and retry_attempts == 0
        self.requests.append(path)
        response = await self.http.post(path,json=json,headers=headers)
        response.raise_for_status()
        return response.json()


class StrategyToPrivateRunnerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.spec = spec_fixture.ConditionalApiTests()
        self.lane = lane_fixture.ConditionalOrdersRunnerTests()
        await self.spec.asyncSetUp()
        await self.lane.asyncSetUp()
        self.addAsyncCleanup(self.lane.client.aclose)
        self.addAsyncCleanup(self.spec.client.aclose)
        self.addCleanup(self.spec.doCleanups)
        self.spec.evidence["trigger"] = "close_break"
        self.path = spec_fixture.PATH
        self.before_native = []
        self.risk = self.spec.risk.evaluate_order = AsyncMock(return_value=SimpleNamespace(permitted=True))
        self.spec.orders.list_orders = AsyncMock(return_value=SimpleNamespace(items=[]))

        async def bind(**kwargs):
            return await transport.bind(self.lane.runner, **kwargs)

        async def submit(intent, *, proof):
            intent = intent.model_dump(by_alias=True)
            self.spec.orders.get_current_strategy_positions.return_value = {
                "schemaVersion":"strategy-positions.v1", "positions":[{"ownerId":intent["intentId"]}],
            }
            self.before_native.extend(await active_records(self.spec.service, "MNQ"))
            command = self.lane.submission
            command.raw_payload = {"metadata":{**intent["metadata"], "runtime_source":"copilot"}}
            command.account = intent["metadata"]["account"]
            command.copilot_conditional_release = proof
            command.command_id = intent["intentId"]
            command.limit_price = intent["limitPrice"]
            command.quantity = intent["quantity"]
            reply = await self.lane.output(self.lane.owner, submission=command, sec_type="FUT", exchange="CME",
                                           currency="USD", tif="IOC")
            return {"id":"fixture-ledger-row", "adapter_id":reply.adapter_id, "adapter_order_id":reply.adapter_order_id,
                    "account":command.account, "command_id":intent["intentId"], "status":reply.status,
                    "contract_fingerprint":"conid:" + str(reply.contract["conId"]),
                    "metrics_owner_id":intent["metadata"]["metricsOwnerId"]}

        async def quote(contract_id):
            return QuoteEvidence(contract_id, self.spec.now, Decimal("25888.75"), Decimal("25889"), Decimal("1"))

        async def probe(_contract):
            return self.lane.authority.adapter.conditional_future_ioc_version == 1

        self.orders = SimpleNamespace(_bind_copilot_conditional_future=AsyncMock(side_effect=bind),
                                      _submit_copilot_conditional_intent=AsyncMock(side_effect=submit))
        @asynccontextmanager
        async def risk_scope(binding, _operation):
            # Real account Risk scoping is not presumed. This fake checks
            # an independently supplied account/generation for the test only.
            before = self.lane.authority.scope
            if binding["nativeAccount"] != before.native_account:
                raise ValueError("Test account Risk scope unavailable")
            yield
            if self.lane.authority.scope is not before:
                raise ValueError("Test account Risk generation changed")

        async def route_release(*args, **kwargs):
            raw = await self.orders._submit_copilot_conditional_intent(*args, **kwargs)
            return SimpleNamespace(as_dict=lambda: {**raw, "raw_payload":{"secretFixture":"never surface"}})

        private = self.private_orders_app = FastAPI()
        private.add_exception_handler(OptionDomainError, option_error_response)
        private.include_router(private_orders_router())
        private.state.order_service = SimpleNamespace(
            _bind_copilot_conditional_future=self.orders._bind_copilot_conditional_future,
            _submit_copilot_conditional_intent=route_release,
        )
        private.state.copilot_conditional_service_token = CREDENTIAL
        client = self.private_orders_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=private),
                                                            base_url="http://orders.test")
        self.addAsyncCleanup(client.aclose)
        self.scoped_http = ScopedOrdersHttp(client)
        trusted_client = ConditionalOrdersServiceClient(self.scoped_http, CREDENTIAL)
        self.port = ConditionalPaperAuthority(ordered_service=trusted_client, capability_probe=probe, quote_provider=quote,
                                              risk_scope_guard=risk_scope)

    async def arm_with_native_provider(self):
        self.spec.service._conditional_paper_authority = self.port
        self.lane.now = self.spec.now
        preview = (await self.spec.client.get(self.path, params={"dispatchMode":"paper"})).json()
        self.assertTrue(preview["canArm"])
        self.assertTrue(preview["paperAvailable"])
        self.orders._bind_copilot_conditional_future.assert_not_awaited()
        arm = await self.spec.client.post(self.path, json={**self.spec.body, "dispatchMode":"paper",
                                                          "previewBinding":preview["previewBinding"]})
        self.assertEqual(arm.status_code, 200, arm.text)
        self.assertEqual(arm.json()["dispatchMode"], "paper")
        self.assertNotIn("_paperBinding", arm.json())
        self.risk.assert_not_awaited()
        self.orders._submit_copilot_conditional_intent.assert_not_awaited()
        return arm.json()

    async def final_bar(self):
        self.lane.now = self.spec.now = spec_fixture.NOW.replace(minute=40, second=2)
        await spec_fixture.api.consume_confirmed_bar(self.spec.service, spec_fixture.confirmed(40),
                                                     listener_since=spec_fixture.NOW)
        return (await self.spec.client.get(self.path)).json()

    async def test_explicit_paper_composition_releases_existing_risk_protection_and_exact_ioc_once(self):
        arm = await self.arm_with_native_provider()
        result = await self.final_bar()
        self.assertEqual(result["status"], "submitted", result)
        self.assertTrue(result["brokerSubmitted"])
        self.assertNotIn("_paperBinding", result)
        self.assertNotIn("_preparedNative", result)
        self.assertNotIn("orderProtection", result)
        self.assertEqual(self.scoped_http.requests, [PREFIX+"/bind",PREFIX+"/release"])
        self.assertNotIn("raw_payload", result["order"])
        self.assertEqual(result["confirmedTakeProfitPrices"], ["25953.25"])
        self.assertEqual(result["confirmedStopLossPrice"], "25859.75")
        self.assertEqual(self.before_native[0]["metadata"]["metricsOwnerId"], "copilot-plan:"+arm["operationId"])
        native, = self.lane.authority.native_sends
        self.assertEqual((native.tif,native.contract_id,native.account,native.limit_price),
                         ("IOC",42,"fake-paper",25889.0))
        self.risk.assert_awaited_once()
        self.assertEqual(self.risk.await_args.args[0].model_dump(by_alias=True)["referenceLevels"],
                         {"copilotStop":25859.75,"copilotTarget":25953.25})
        await self.final_bar()
        self.assertEqual(len(self.lane.authority.native_sends), 1)
        self.spec.orders.submit_order_intent.assert_not_awaited()

    async def test_runner_scope_changes_since_arm_never_fall_back_or_retry(self):
        await self.arm_with_native_provider()
        original = self.orders._submit_copilot_conditional_intent.side_effect
        async def switch_after_risk(*args, **kwargs):
            self.lane.authority.scope = SimpleNamespace(environment="PAPER",native_account="wrong",epoch=2)
            return await original(*args, **kwargs)
        self.orders._submit_copilot_conditional_intent.side_effect = switch_after_risk
        result = await self.final_bar()
        self.assertEqual(result["status"], "outcome_unknown", result)
        self.assertFalse(result["brokerSubmitted"])
        await self.final_bar()
        self.assertEqual(self.lane.authority.native_sends, [])
        self.orders._submit_copilot_conditional_intent.assert_awaited_once()

    async def test_default_no_half_enabled_paper_then_normal_shadow(self):
        preview = (await self.spec.client.get(self.path, params={"dispatchMode":"paper"})).json()
        self.assertFalse(preview["canArm"])
        self.assertFalse(preview["paperAvailable"])
        arm = await self.spec.client.post(self.path, json={**self.spec.body, "dispatchMode":"paper",
                                                          "previewBinding":preview["previewBinding"]})
        self.assertEqual(arm.status_code, 503)
        self.assertEqual(arm.json()["detail"]["code"], "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE")
        normal = (await self.spec.client.get(self.path)).json()
        self.assertTrue(normal["canArm"])
        self.assertEqual(normal["dispatchMode"], "shadow")
        self.orders._bind_copilot_conditional_future.assert_not_awaited()
        self.assertEqual(self.lane.authority.native_sends, [])

    async def test_general_orders_intent_cannot_smuggle_private_release_proof(self):
        guarded = ordinary_intent_guard()
        with self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_ENTRY_INVALID"):
            await guarded(None, SimpleNamespace(metadata={"copilotConditionalRelease":{"token":"fake"}}))

    async def test_switching_rollout_off_while_armed_stops_pending_paper_release(self):
        await self.arm_with_native_provider()
        self.spec.service._copilot_conditional_rollout = False
        receipt = await self.final_bar()
        self.assertEqual(receipt["status"], "invalidated")
        self.assertEqual(receipt["reason"], "COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
        self.risk.assert_not_awaited()
        self.orders._submit_copilot_conditional_intent.assert_not_awaited()
        self.assertEqual(self.lane.authority.native_sends, [])

    async def test_private_orders_bind_denies_absent_invalid_or_unrelated_identity(self):
        body = {"commandId":"copilot-plan:"+"1"*64, "contractId":42, "localSymbol":"MNQZ6",
                "expiresAt":self.spec.body["expiresAt"]}
        for secret,header,wanted in (
            (None,"Bearer "+CREDENTIAL,503),
            ("invalid config","Bearer "+CREDENTIAL,503),
            (CREDENTIAL,None,401),
            (CREDENTIAL,"Bearer "+"x"*37,401),
        ):
            with self.subTest(status=wanted, header_present=header is not None):
                self.private_orders_app.state.copilot_conditional_service_token = secret
                result = await self.private_orders_http.post(
                    PREFIX+"/bind",json=body,headers={"Authorization":header} if header else {},
                )
                self.assertEqual(result.status_code,wanted,result.text)
        self.orders._bind_copilot_conditional_future.assert_not_awaited()
        self.orders._submit_copilot_conditional_intent.assert_not_awaited()
        with self.assertRaises(ValueError):
            ConditionalOrdersServiceClient(self.scoped_http,"")
        self.assertIsNone(token_or_none(CREDENTIAL, disallowed=(CREDENTIAL,)))

    async def test_account_generation_changes_during_risk_cannot_release(self):
        await self.arm_with_native_provider()
        original = self.lane.authority.scope

        async def selected_away_and_back(_request):
            self.lane.authority.scope = SimpleNamespace(environment="PAPER",native_account=original.native_account,
                                                       epoch=original.epoch+2)
            return SimpleNamespace(permitted=True)

        self.risk.side_effect = selected_away_and_back
        receipt = await self.final_bar()
        self.assertEqual(receipt["status"],"invalidated",receipt)
        self.risk.assert_awaited_once()
        self.assertEqual(self.scoped_http.requests,[PREFIX+"/bind"])
        self.orders._submit_copilot_conditional_intent.assert_not_awaited()
        self.assertEqual(self.lane.authority.native_sends, [])
