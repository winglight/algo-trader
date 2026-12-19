import asyncio
import pytest
from src.strategy_spec_service.history_events import history_checks, history_subject


class Signals:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.opened = False
    async def open(self):
        self.opened = True
        return self
    async def wait(self):
        return await self.queue.get()


@pytest.mark.asyncio
async def test_history_wait_opens_before_read_and_never_reads_on_unrelated_event():
    signals = Signals()
    checks = history_checks(None, {'MNQ:bar_5m'}, 1, signals=signals)
    await anext(checks)
    assert signals.opened
    waiting = asyncio.create_task(anext(checks))
    signals.queue.put_nowait([('market.history', 'AAPL:bar_5m')])
    for _ in range(10):
        await asyncio.sleep(0)
    assert not waiting.done()
    signals.queue.put_nowait([('market.history', 'MNQ:bar_5m')])
    await waiting
    await checks.aclose()
    assert history_subject('mnq', '5m') == 'MNQ:bar_5m'


@pytest.mark.asyncio
async def test_missing_transport_performs_only_initial_observation():
    checks = history_checks(None, set(), 1)
    await anext(checks)
    with pytest.raises(StopAsyncIteration):
        await anext(checks)


@pytest.mark.asyncio
async def test_deadline_ends_wait_without_additional_observation():
    checks = history_checks(None, set(), 0.01, signals=Signals())
    await anext(checks)
    with pytest.raises(TimeoutError):
        await anext(checks)


@pytest.mark.asyncio
async def test_startup_history_status_is_read_only_after_actual_cache_completion():
    from types import SimpleNamespace
    from src.strategy_spec_service.service import StrategySpecService
    signals, reads = Signals(), []
    ready = False
    class Market:
        async def list_history_cache_status(self):
            reads.append(1)
            return [{'symbol': 'MNQ', 'timeframe': 'bar_5m', 'status': 'ready' if ready else 'warming'}]
    service = StrategySpecService(repository=object(), market_data_client=Market())
    service._history_change_signals = signals
    service._build_history_cache_targets = lambda *a: [SimpleNamespace(symbol='MNQ', timeframe='bar_5m')]
    service._build_workflow_definition = lambda *a: object()
    async def inputs(**kwargs):
        return {}
    service._build_workflow_runtime_inputs = inputs
    # A complete native cache bypasses status reads. Model incomplete input
    # until the warmer has actually returned the second status response.
    service._workflow_market_input_issues = lambda **kwargs: [] if len(reads) == 2 else [{"reason":"missing_required_market_bars"}]
    task = asyncio.create_task(service._wait_for_startup_history_ready({}, object()))
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(reads) == 1
    signals.queue.put_nowait([('market.history', 'AAPL:bar_5m')])
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(reads) == 1
    ready = True
    signals.queue.put_nowait([('market.history', 'MNQ:bar_5m')])
    await asyncio.wait_for(task, 1)
    assert len(reads) == 2
