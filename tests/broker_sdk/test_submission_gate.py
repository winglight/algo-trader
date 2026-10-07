import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from algo_trader_broker_sdk import BrokerOrderError, SubmissionGate


def test_native_worker_can_consume_once_after_async_authority_check():
    async def scenario():
        validate, check = AsyncMock(), Mock()
        gate = SubmissionGate(validate, check)
        with pytest.raises(BrokerOrderError): gate.consume()
        await gate.prepare()
        await asyncio.to_thread(gate.consume)
        assert gate.consumed
        validate.assert_awaited_once()
        check.assert_called_once()
        with pytest.raises(BrokerOrderError): await gate.prepare()
        with pytest.raises(BrokerOrderError): gate.consume()
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before-prepare", "during-check", "worker-queued"])
def test_cancelled_or_expired_attempt_cannot_later_enter_native_send(phase):
    async def scenario():
        check = Mock()
        entered, resume = asyncio.Event(), asyncio.Event()
        async def validate():
            entered.set()
            if phase == "during-check": await resume.wait()
        gate = SubmissionGate(validate, check)
        if phase == "before-prepare":
            gate.cancel()
            with pytest.raises(BrokerOrderError): await gate.prepare()
        elif phase == "during-check":
            task = asyncio.create_task(gate.prepare())
            await entered.wait()
            gate.cancel()
            resume.set()
            with pytest.raises(BrokerOrderError): await task
        else:
            await gate.prepare()
            gate.cancel()
        with pytest.raises(BrokerOrderError): await asyncio.to_thread(gate.consume)
        assert not gate.consumed
        check.assert_not_called()
    asyncio.run(scenario())


def test_failed_final_check_cannot_be_reused_after_connection_recovers():
    async def scenario():
        gate = SubmissionGate(AsyncMock(), Mock(side_effect=ValueError("changed connection")))
        await gate.prepare()
        with pytest.raises(ValueError): gate.consume()
        assert not gate.consumed
        gate.check_current = Mock()
        with pytest.raises(BrokerOrderError): gate.consume()
    asyncio.run(scenario())
