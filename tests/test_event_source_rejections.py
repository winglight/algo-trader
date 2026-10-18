import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.orders.options_collector import OptionJournalCollector
from src.risk_service.exposure_account_collector import ExposureAccountCollector
from src.risk_service.options_runtime import GuardianRuntime


@pytest.mark.asyncio
@pytest.mark.parametrize('owner,method,projection', [
    (RunnerOptionActivityWorker, 'changes', 'notified'),
    (OptionJournalCollector, 'run', '_notified'),
    (ExposureAccountCollector, 'run', '_project_notified'),
    (GuardianRuntime, 'changes', 'sync_notified'),
])
@pytest.mark.parametrize('fail_at', ['open', 'wait'])
async def test_rejected_subscription_never_reopens_or_replays(owner, method, projection, fail_at):
    signals = SimpleNamespace(open=AsyncMock(), wait=AsyncMock())
    signals.open.return_value = signals
    getattr(signals, fail_at).side_effect = ValueError('invalid source configuration')
    process = AsyncMock()
    instance = SimpleNamespace(signals=signals, ready=asyncio.Event(), transport_ready=False,
                               **{projection:process})
    await asyncio.wait_for(getattr(owner, method)(instance), 1)
    signals.open.assert_awaited_once()
    assert process.await_count == (1 if fail_at == 'wait' else 0)
