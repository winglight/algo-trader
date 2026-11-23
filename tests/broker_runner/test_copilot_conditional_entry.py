"""No broker: real futures DTO + native submission gate with deterministic fake adapter."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from algo_trader_broker_sdk import FutureOrderRequest
from algo_trader_broker_sdk.submission_gate import SubmissionGate
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.copilot_conditional_entry import bind_on_arm, bind_release, send_guarded


class Authority:
    def __init__(self):
        self.scope = SimpleNamespace(environment="PAPER", native_account="fake-paper", epoch=1)
        self.environment = "PAPER"
        self.native_sends = []
        self.before_final = lambda: None
        self.adapter = SimpleNamespace(
            submission_gate_version=1, conditional_future_ioc_version=1,
            manifest=lambda: SimpleNamespace(environment=self.environment),
            place_conditional_future_order_guarded=self.submit,
        )

    async def current_target(self):
        return self.scope

    def current(self, scope):
        if scope is not self.scope or self.environment != scope.environment:
            raise OptionDomainError("CONNECTION_CHANGED", "Changed connection or environment.")

    async def guard(self, scope):
        self.current(scope)
        return self.adapter, scope.native_account

    async def submit(self, request, gate):
        await gate.prepare()
        self.before_final()
        gate.consume()
        self.native_sends.append(request)
        return "fixture-accepted"

    async def guarded_future_order(self, scope, request, *, authorize, before_native_send, conditional_ioc):
        self.current(scope)
        assert conditional_ioc is True
        return await self.adapter.place_conditional_future_order_guarded(request, SubmissionGate(authorize, before_native_send))


class ConditionalNativeEntryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.authority = Authority()
        self.now = datetime(2026, 11, 23, 14, 40, tzinfo=timezone.utc)
        self.expires = self.now + timedelta(seconds=15)
        self.request = FutureOrderRequest(
            symbol="MNQ", side="BUY", quantity=1, order_type="LMT", limit_price=25889.0,
            account="fake-paper", contract_id=42, local_symbol="MNQZ6", tif="IOC",
            client_order_id="fixture-command", position_effect="OPEN",
        )
        self.authorize = AsyncMock(return_value=None)

    def clock(self):
        return self.now

    async def bind(self):
        account = await bind_on_arm(self.authority, self.expires, clock=self.clock)
        return bind_release(account, self.request, risk_checked_at=self.now,
                            quote_checked_at=self.now, clock=self.clock)

    async def dispatch(self, binding, request=None):
        return await send_guarded(self.authority, binding, self.request if request is None else request,
                                  authorize=self.authorize, clock=self.clock)

    async def test_accepts_only_bound_native_paper_and_single_use(self):
        binding = await self.bind()
        self.assertEqual(await self.dispatch(binding), "fixture-accepted")
        self.authorize.assert_awaited_once()
        self.assertEqual(self.authority.native_sends, [self.request])
        with self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_ALREADY_ATTEMPTED"):
            await self.dispatch(binding)

    async def test_existing_adapter_without_dedicated_ioc_capability_cannot_arm(self):
        del self.authority.adapter.conditional_future_ioc_version
        with self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE"):
            await self.bind()
        self.assertEqual(self.authority.native_sends, [])

    async def test_scope_switch_after_arm_is_not_rebound_by_release(self):
        binding = await self.bind()
        self.authority.scope = SimpleNamespace(environment="PAPER", native_account="different-paper", epoch=2)
        with self.assertRaisesRegex(OptionDomainError, "CONNECTION_CHANGED"):
            await self.dispatch(binding)
        self.assertEqual(self.authority.native_sends, [])

    async def test_connected_live_even_under_paper_adapter_name_rejected(self):
        self.authority.adapter.adapter_id = "ibkr_paper"
        self.authority.scope.environment = self.authority.environment = "LIVE"
        with self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE"):
            await self.bind()
        self.assertEqual(self.authority.native_sends, [])

    async def test_expiration_during_native_preparation_stops_final_consumption(self):
        binding = await self.bind()
        self.authority.before_final = lambda: setattr(self, "now", self.now + timedelta(seconds=5))
        with self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_EXPIRED"):
            await self.dispatch(binding)
        self.assertEqual(self.authority.native_sends, [])

    async def test_native_session_switch_during_final_preparation_stops(self):
        binding = await self.bind()
        original = self.authority.scope
        self.authority.before_final = lambda: setattr(
            self.authority, "scope", SimpleNamespace(**{**vars(original), "epoch":2}))
        with self.assertRaisesRegex(OptionDomainError, "CONNECTION_CHANGED"):
            await self.dispatch(binding)
        self.assertEqual(self.authority.native_sends, [])

    async def test_day_gtc_market_and_amendment_do_not_satisfy_binding(self):
        account = await bind_on_arm(self.authority, self.expires, clock=self.clock)
        for changes in ({"tif":"DAY"}, {"tif":"GTC"}, {"order_type":"MKT"},
                        {"adapter_order_id":"another"}, {"account":"different"},
                        {"quantity":1.5}, {"contract_id":None}, {"client_order_id":None}):
            with self.subTest(changes=changes), self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_ENTRY_INVALID"):
                bind_release(account, replace(self.request, **changes), risk_checked_at=self.now,
                             quote_checked_at=self.now, clock=self.clock)
        self.assertEqual(self.authority.native_sends, [])

    async def test_later_price_or_order_id_mutation_stops_release(self):
        binding = await self.bind()
        mutated = replace(self.request, limit_price=25889.5)
        with self.assertRaisesRegex(OptionDomainError, "COPILOT_CONDITIONAL_ENTRY_CHANGED"):
            await self.dispatch(binding, mutated)
        self.assertEqual(self.authority.native_sends, [])
