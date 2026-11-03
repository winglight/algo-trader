"""Offline acquisition gate contract; no providers or production database."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.combination_input_queue import CombinationInputQueue


class InputQueueDatabase:
    """Model the exclusive row lock shared by distinct repository instances."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.present = True
        self.commits = self.rollbacks = 0
        self.queries = []

    def session(self):
        db = self

        class Session:
            locked = False

            async def __aenter__(self):
                return self

            async def execute(self, sql):
                assert sql == "SELECT queue_id FROM report_combination_input_queue WHERE queue_id=1 FOR UPDATE"
                db.queries.append(sql)
                await db.lock.acquire()
                self.locked = True
                return SimpleNamespace(mappings=lambda: SimpleNamespace(
                    first=lambda: {"queue_id": 1} if db.present else None))

            async def __aexit__(self, kind, exc, tb):
                if self.locked:
                    if kind:
                        db.rollbacks += 1
                    else:
                        db.commits += 1
                    db.lock.release()

        return Session()

    def queue(self):
        return CombinationInputQueue(self.session)


@pytest.mark.asyncio
@pytest.mark.parametrize("replicas", [1, 2, 4])
async def test_acquisition_serializes_across_workers_and_replicas(replicas):
    db = InputQueueDatabase()
    queues = [db.queue() for _ in range(replicas)]
    active = maximum = 0
    entered = []

    async def read(index):
        nonlocal active, maximum
        active += 1
        maximum = max(active, maximum)
        entered.append(index)
        await asyncio.sleep(0)
        active -= 1
        return index

    assert await asyncio.gather(*(queues[i % replicas].run(read, i) for i in range(30))) == list(range(30))
    assert maximum == 1 and db.commits == 30
    if replicas == 1:
        assert entered == list(range(30))


@pytest.mark.asyncio
async def test_failure_is_not_retried_and_next_queued_read_can_run():
    db = InputQueueDatabase()
    queue = db.queue()
    failing = AsyncMock(side_effect=ValueError("synthetic read failure"))
    success = AsyncMock(return_value="ready")
    results = await asyncio.gather(queue.run(failing), queue.run(success), return_exceptions=True)
    assert isinstance(results[0], ValueError) and results[1] == "ready"
    failing.assert_awaited_once()
    assert db.rollbacks == db.commits == 1


@pytest.mark.asyncio
async def test_cancelled_waiter_never_starts_read_and_cancelled_owner_releases_lane():
    db = InputQueueDatabase()
    a, b = db.queue(), db.queue()
    entered = asyncio.Event()

    async def held():
        entered.set()
        await asyncio.Event().wait()

    owner = asyncio.create_task(a.run(held))
    await entered.wait()
    unused = AsyncMock()
    waiter = asyncio.create_task(b.run(unused))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    unused.assert_not_called()
    owner.cancel()
    await asyncio.gather(owner, return_exceptions=True)
    assert await b.run(AsyncMock(return_value="recovered")) == "recovered"
    assert db.rollbacks == db.commits == 1


@pytest.mark.asyncio
async def test_missing_queue_row_fails_closed_without_fetching():
    db = InputQueueDatabase()
    db.present = False
    read = AsyncMock()
    with pytest.raises(RuntimeError, match="REPORT_INPUT_QUEUE_UNAVAILABLE"):
        await db.queue().run(read)
    read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('present', [True, False])
async def test_schema_startup_does_not_reinsert_and_lock_existing_lane(present):
    from src.strategy_spec_service.combination_jobs import CombinationJobRepository
    jobs = CombinationJobRepository(lambda: None)
    jobs.execute = AsyncMock()
    jobs.fetch_one = AsyncMock(return_value={'queue_id': 1} if present else None)
    await jobs.ensure_schema()
    jobs.fetch_one.assert_awaited_once_with(
        'SELECT queue_id FROM report_combination_input_queue WHERE queue_id=1')
    inserts = [call for call in jobs.execute.await_args_list if 'INSERT IGNORE' in call.args[0]]
    assert len(inserts) == (0 if present else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['acquire', 'commit'])
async def test_database_connection_failure_is_not_reported_as_success(stage):
    class FailedSession:
        async def __aenter__(self):
            return self

        async def execute(self, sql):
            if stage == 'acquire':
                raise RuntimeError('connection lost while acquiring gate')
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {'queue_id': 1}))

        async def __aexit__(self, kind, error, trace):
            if stage == 'commit':
                raise RuntimeError('connection lost during input transaction')

    read = AsyncMock(return_value='must not publish')
    with pytest.raises(RuntimeError, match='connection lost'):
        await CombinationInputQueue(FailedSession).run(read)
    assert read.await_count == (0 if stage == 'acquire' else 1)
