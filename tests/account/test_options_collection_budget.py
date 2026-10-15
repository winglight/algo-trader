"""Complete broker reads must not expire local ownership before collection ends."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.models import ExecutionTarget
from src.account.options_service import OptionAccountEvidenceService


@pytest.mark.asyncio
async def test_orders_ownership_is_collected_after_slow_native_history():
    target = ExecutionTarget(broker="ALPACA", environment="PAPER", account_id="account",
        profile_id="profile", expected_generation=1)
    clock = [datetime.now(timezone.utc)]
    steps = []
    async def observation(value):
        steps.append("native")
        clock[0] += timedelta(seconds=21)
        return N(execution_target=value, as_of=clock[0])
    async def ownership(value):
        steps.append("ownership")
        return N(execution_target=value, as_of=clock[0])
    async def record(observed, owned, capabilities):
        assert observed.as_of == owned.as_of == clock[0]
    repo = N(record=AsyncMock(side_effect=record), latest=AsyncMock(return_value={"complete": True}))
    broker = N(guard_target=AsyncMock(), option_account_capabilities=AsyncMock(return_value=N(execution_target=target)),
        option_account_observation=observation)
    service = OptionAccountEvidenceService(repo, broker=broker, orders=N(option_ownership=ownership))
    assert await service.snapshot(target, refresh=True) == {"complete": True}
    assert steps == ["native", "ownership"]


def test_account_runner_budget_covers_the_complete_native_read():
    from src.account.application import _build_broker_runner_client_factory
    client = _build_broker_runner_client_factory({}, None, options_service_token="a" * 32)()
    assert client._timeout == 60
