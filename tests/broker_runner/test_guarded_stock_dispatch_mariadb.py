import asyncio
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk import StockOrderRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.account_security import account_ref_hash
from tests.broker_runner.test_options_context_mariadb import database, runtime, proof

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", [None, "reconnect-before-check", "new-durable-generation", "reconnect-before-native", "payload", "authority-denied", "missing-extension"])
def test_actual_context_is_checked_after_adapter_preparation_and_again_at_native_send(change):
    async def scenario():
        async with database() as (repo, identity, sessions):
            context, selection, adapter, profile, account, selected = runtime(repo, identity)
            bound = await context.establish(selection)
            native_calls = []
            authorize = AsyncMock(return_value=None)
            if change == "authority-denied": authorize.side_effect = OptionDomainError("ACCOUNT_HALTED", "Halted")
            adapter.submission_gate_version = 0 if change == "missing-extension" else 1
            async def send(request, gate):
                assert request.account == adapter.native
                if change == "reconnect-before-check": context.connection_changed()
                if change == "new-durable-generation":
                    native_hash = account_ref_hash("options:ALPACA:PAPER", adapter.native)
                    replacement = await repo.activate(proof(native_hash, runner_instance_id="replacement"))
                    assert replacement.account_id == bound.scope.account
                    assert replacement.expected_generation > bound.scope.expected_generation
                await gate.prepare()
                if change == "reconnect-before-native": context.connection_changed()
                if change == "payload": request.quantity = 20
                gate.consume()
                native_calls.append(request)
                return "accepted"
            adapter.place_stock_order_guarded = send
            order = StockOrderRequest(symbol="SPY", side="BUY", quantity=1, order_type="LMT", limit_price=20, account=bound.scope.account)
            if change is None:
                assert await context.guarded_stock_order(bound.scope, order, authorize=authorize) == "accepted"
                assert len(native_calls) == 1
                authorize.assert_awaited_once()
            else:
                with pytest.raises(OptionDomainError):
                    await context.guarded_stock_order(bound.scope, order, authorize=authorize)
                assert not native_calls
            assert order.account == bound.scope.account and order.quantity == 1
    asyncio.run(scenario())


def test_no_account_override_missing_authority_or_silent_ordinary_fallback():
    async def scenario():
        async with database() as (repo, identity, sessions):
            context, selection, adapter, *_ = runtime(repo, identity)
            bound = await context.establish(selection)
            adapter.submission_gate_version = 1
            adapter.place_stock_order_guarded = AsyncMock()
            order = StockOrderRequest(symbol="SPY", side="BUY", quantity=1, order_type="LMT", limit_price=20, account="caller-native")
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await context.guarded_stock_order(bound.scope, order, authorize=AsyncMock())
            order.account = None
            with pytest.raises(OptionDomainError, match="EXPOSURE_ADMISSION_UNAVAILABLE"):
                await context.guarded_stock_order(bound.scope, order, authorize=None)
            adapter.place_stock_order_guarded.assert_not_awaited()
            with pytest.raises(OptionDomainError, match="BROKER_SUBMISSION_GUARD_UNAVAILABLE"):
                await context.guarded_stock_order(bound.scope, order, authorize=AsyncMock())
    asyncio.run(scenario())
