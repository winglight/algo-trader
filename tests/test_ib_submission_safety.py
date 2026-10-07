import asyncio
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from algo_trader_broker_sdk import SubmissionGate


@pytest.mark.parametrize("module", ["src.ib", "algo_trader_broker_adapter_ibkr_paper"])
@pytest.mark.parametrize("failure", [ConnectionError, TimeoutError, ValueError])
@pytest.mark.parametrize("native_async", [False, True])
def test_native_send_is_never_retried_after_connection_timeout_or_result_failure(module, failure, native_async):
    async def scenario():
        client_type = import_module(module + ".client").IBAsyncClient
        if module == "src.ib":
            from ati_shared_sdk.common.ib_gateway import IBGatewaySettings
        else:
            from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings
        client = client_type(IBGatewaySettings())
        native = AsyncMock(side_effect=failure("response lost")) if native_async else Mock(side_effect=failure("response lost"))
        ib = SimpleNamespace(**{"placeOrderAsync" if native_async else "placeOrder": native})
        client.ensure_connected = AsyncMock(return_value=ib)
        client._schedule_reconnect = AsyncMock()
        with pytest.raises(import_module(module + ".exceptions").IBOrderError) as error:
            await client._submit_order(object(), object())
        assert error.value.code == "broker_order_outcome_unknown"
        assert native.call_count == 1
        client.ensure_connected.assert_awaited_once()
        client._schedule_reconnect.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize("module", ["src.ib", "algo_trader_broker_adapter_ibkr_paper"])
@pytest.mark.parametrize("case", ["success", "denied", "disconnected"])
def test_guard_runs_after_connection_and_before_native_send(module, case):
    async def scenario():
        client_type = import_module(module + ".client").IBAsyncClient
        if module == "src.ib":
            from ati_shared_sdk.common.ib_gateway import IBGatewaySettings
        else:
            from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings
        client = client_type(IBGatewaySettings())
        sequence = []
        connected = [True]
        order = SimpleNamespace(orderId=7, permId=8)
        status = SimpleNamespace(status="Submitted", filled=0, remaining=1, avgFillPrice=0)
        def place(contract, native_order):
            sequence.append("send")
            assert gate.consumed
            return SimpleNamespace(order=order, orderStatus=status, contract={"symbol": "SPY"})
        ib = SimpleNamespace(placeOrder=Mock(side_effect=place), isConnected=lambda: connected[0])
        async def connect(): sequence.append("connect"); return ib
        async def authorize():
            sequence.append("authorize")
            if case == "denied": raise ValueError("authority denied")
            if case == "disconnected": connected[0] = False
        gate = SubmissionGate(authorize, lambda: sequence.append("final-check"))
        client.ensure_connected = connect
        if case == "success":
            assert (await client._submit_order(object(), order, submission_gate=gate)).order_id == 7
            assert sequence == ["connect", "authorize", "final-check", "send"]
        else:
            with pytest.raises(Exception): await client._submit_order(object(), order, submission_gate=gate)
            ib.placeOrder.assert_not_called()
            assert not gate.consumed
    asyncio.run(scenario())
