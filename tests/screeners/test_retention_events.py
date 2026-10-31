import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.screeners.repository import ScreenersRepository, retention_source
from src.screeners.service import ScreenersService


def runtime(deadlines=(None,)):
    repository = object.__new__(ScreenersRepository)
    repository.next_retention_deadline = AsyncMock(side_effect=deadlines)
    service = SimpleNamespace(repository=repository, retention=AsyncMock(), _retention_stop=asyncio.Event(),
        settings=SimpleNamespace(retention_days=1, retention_cleanup_interval_seconds=.001))
    return service, repository


@pytest.mark.asyncio
async def test_empty_retention_blocks_until_actual_source_write():
    service, repository = runtime([None, None])
    task = asyncio.create_task(ScreenersService._retention_loop(service))
    try:
        await asyncio.sleep(.025)
        service.retention.assert_awaited_once()
        repository.next_retention_deadline.assert_awaited_once_with(1)
        previous = repository.retention_changes
        repository._retention_changes = asyncio.Event()
        previous.set()
        await asyncio.sleep(.025)
        service.retention.assert_awaited_once()
        assert repository.next_retention_deadline.await_count == 2
    finally:
        service._retention_stop.set()
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_retention_runs_at_record_expiry_once_then_blocks():
    service, _ = runtime([datetime.now(timezone.utc)+timedelta(seconds=.04), None])
    task = asyncio.create_task(ScreenersService._retention_loop(service))
    try:
        await asyncio.sleep(.01)
        service.retention.assert_awaited_once()
        async with asyncio.timeout(1):
            while service.retention.await_count < 2:
                await asyncio.sleep(0)
        await asyncio.sleep(.025)
        assert service.retention.await_count == 2
    finally:
        service._retention_stop.set()
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_failed_cleanup_does_not_schedule_repeated_business_reads():
    service, repository = runtime()
    service.retention.side_effect = ValueError('cleanup rejected')
    task = asyncio.create_task(ScreenersService._retention_loop(service))
    await asyncio.sleep(.025)
    service.retention.assert_awaited_once()
    repository.next_retention_deadline.assert_not_awaited()
    service._retention_stop.set()
    await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_retention_source_notification_follows_completed_domain_write():
    repository = object.__new__(ScreenersRepository)
    completed = asyncio.Event()
    @retention_source
    async def write(self):
        await completed.wait()
    changed = repository.retention_changes
    task = asyncio.create_task(write(repository))
    await asyncio.sleep(0)
    assert not changed.is_set()
    completed.set()
    await task
    assert changed.is_set() and not repository.retention_changes.is_set()
    @retention_source
    async def rejected(self):
        raise ValueError('rollback')
    with pytest.raises(ValueError):
        await rejected(repository)
    assert not repository.retention_changes.is_set()


@pytest.mark.asyncio
async def test_next_retention_deadline_uses_original_source_time_and_strict_cutoff():
    repository = object.__new__(ScreenersRepository)
    repository.fetch_one = AsyncMock(return_value={'earliest':datetime(2026,10,1)})
    assert await repository.next_retention_deadline(1) == datetime(2026,10,2,tzinfo=timezone.utc)+timedelta(microseconds=1)
    repository.fetch_one.return_value = {'earliest':None}
    assert await repository.next_retention_deadline(1) is None


@pytest.mark.asyncio
async def test_deadline_query_excludes_preserved_run_headers_without_retained_details():
    import sqlite3
    database = sqlite3.connect(':memory:')
    database.row_factory = sqlite3.Row
    database.executescript('''
        CREATE TABLE screeners_runs(run_id TEXT, finished_at TEXT, started_at TEXT, created_at TEXT);
        CREATE TABLE screeners_run_stages(run_id TEXT, stage_key TEXT);
        CREATE TABLE screeners_candidates(last_seen_at TEXT);
        CREATE TABLE screeners_symbol_display_cache(fetched_at TEXT);
        INSERT INTO screeners_runs VALUES ('header-only',NULL,NULL,'2020-01-01');
        INSERT INTO screeners_runs VALUES ('with-detail','2026-10-12','2026-10-10','2026-10-09');
        INSERT INTO screeners_run_stages VALUES ('with-detail','DISCOVERY');
        INSERT INTO screeners_candidates VALUES ('2026-10-11');
        INSERT INTO screeners_symbol_display_cache VALUES ('2026-10-13');
    ''')
    repository = object.__new__(ScreenersRepository)
    async def fetch_one(statement):
        return dict(database.execute(statement).fetchone())
    repository.fetch_one = fetch_one
    try:
        for expected_day, removed in [(12,'screeners_candidates'), (13,'screeners_run_stages'),
                                      (14,'screeners_symbol_display_cache')]:
            assert await repository.next_retention_deadline(1) == datetime(2026,10,expected_day,tzinfo=timezone.utc)+timedelta(microseconds=1)
            database.execute('DELETE FROM '+removed)
        assert await repository.next_retention_deadline(1) is None
    finally:
        database.close()
