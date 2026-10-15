"""Account budgets consume push hints; idle time never starts remote reads."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.exposure_account_collector import ExposureAccountCollector


class Signals:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.opened = 0

    async def open(self):
        self.opened += 1
        return self

    async def wait(self):
        return await self.queue.get()


def fixture(count=2):
    rows = [dict(account_key=f'{i:04}', broker='provider_current', environment='LIVE',
        account_id=f'account-{i}', profile_id='profile', generation=2) for i in range(count)]
    reads, calls = [], []
    class Session:
        async def execute(self, sql, params):
            reads.append(dict(params))
            keys = {value for key,value in params.items() if key.startswith('key_')}
            found = [r for r in rows if r['account_key'] > params['after'] and (not keys or r['account_key'] in keys)][:100]
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: found))
    @asynccontextmanager
    async def sessions():
        yield Session()
    service = SimpleNamespace(account=object(), repository=SimpleNamespace(sessions=sessions))
    signals = Signals()
    collector = ExposureAccountCollector(service, signals=signals)
    async def collect(target, *, refresh):
        calls.append((target, refresh))
    collector.collect = AsyncMock(side_effect=collect)
    return rows, service, collector, signals, reads, calls


async def settle_until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_idle_time_never_refreshes_accounts_and_only_changed_account_is_projected():
    rows,service,collector,signals,reads,calls = fixture()
    original = deepcopy(rows)
    worker = asyncio.create_task(collector.run())
    try:
        await settle_until(lambda: len(calls) == 2)
        assert signals.opened == 1 and all(not refresh for _,refresh in calls)
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(reads) == 1 and len(calls) == 2
        signals.queue.put_nowait([('options.local','*')])
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(calls) == 2
        signals.queue.put_nowait([('options.account',rows[1]['account_key'])])
        await settle_until(lambda: len(calls) == 3)
        assert calls[-1][0].account_id == rows[1]['account_id']
        assert len(reads) == 2 and rows == original
        signals.queue.put_nowait([('runtime.resync', '*')])
        await settle_until(lambda: len(calls) == 5)
        assert all(not refresh for _, refresh in calls)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_or_retired_scope_waits_for_new_evidence_instead_of_retrying_on_a_timer():
    rows,service,collector,signals,reads,calls = fixture()
    async def unavailable(target, *, refresh):
        calls.append((target, refresh))
        raise OptionDomainError('EXECUTION_TARGET_CHANGED', 'retired account')
    collector.collect = AsyncMock(side_effect=unavailable)
    worker = asyncio.create_task(collector.run())
    try:
        await settle_until(lambda: len(calls) == 2)
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(calls) == 2
        rows[0]['generation'] = 3
        signals.queue.put_nowait([('options.account', rows[0]['account_key'])])
        await settle_until(lambda: len(calls) == 3)
        assert calls[-1][0].expected_generation == 3
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_startup_catches_up_all_pages_once_and_preserves_explicit_collection_api():
    rows,service,collector,signals,reads,calls = fixture(count=205)
    await collector._project()
    assert len(reads) == 3 and len(calls) == 205
    assert not collector._after and all(not refresh for _,refresh in calls)
    await collector.run_once(account_keys={'0000'}, refresh=True)
    assert calls[-1][1] is True
    assert len(calls) == 206


@pytest.mark.asyncio
async def test_projection_error_does_not_restart_database_scans_on_a_timer():
    rows,service,collector,signals,reads,calls = fixture()
    collector._project = AsyncMock(side_effect=ConnectionError('projection DB offline'))
    worker = asyncio.create_task(collector.run())
    try:
        await settle_until(lambda: collector._project.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert collector._project.await_count == 1 and signals.opened == 1
        signals.queue.put_nowait([('options.account', '0000')])
        await settle_until(lambda: collector._project.await_count == 2)
        assert signals.opened == 1
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
