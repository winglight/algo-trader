"""Primary candidate commits wake report consumers independently of scan archives."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ati_shared_sdk.database.engine import AsyncSession
from src.screeners.repository import ScreenersRepository


class Driver:
    """Fake SQL transport under the real SDK transaction/callback wrapper."""

    def __init__(self, *, fail_statement=None, fail_commit=False, hold_commit=False):
        self.fail_statement = fail_statement
        self.fail_commit = fail_commit
        self.statements = []
        self.committed = False
        self.rolled_back = False
        self.closed = False
        self.commit_entered = asyncio.Event()
        self.release_commit = asyncio.Event()
        if not hold_commit:
            self.release_commit.set()

    async def execute(self, statement, parameters):
        self.statements.append((str(statement), parameters))
        if len(self.statements) == self.fail_statement:
            raise RuntimeError("SQL write failed")
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {"id": 7}))

    async def commit(self):
        self.commit_entered.set()
        await self.release_commit.wait()
        if self.fail_commit:
            raise RuntimeError("SQL commit failed")
        self.committed = True

    async def rollback(self):
        self.rolled_back = True

    async def close(self):
        self.closed = True


def repository(driver, *, signals=True):
    session = AsyncSession(driver)
    repo = ScreenersRepository(lambda: session)
    if signals:
        repo.report_signals = SimpleNamespace(notify=Mock())
    return repo, session


async def append(repo, *, stage_key="RESULTS"):
    await repo.append_runtime_trace(
        "session-run",
        stage_key=stage_key,
        logical_order=3,
        symbol_key="conid:1",
        status="WATCHING",
        input_payload={"cycleId": "cycle-1", "cycleAt": "2026-10-16T20:06:00Z", "rank": 1},
        output_payload={"symbol": "TEST", "fields": {}},
        occurred_at=datetime(2026, 10, 16, 20, 6, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_results_notify_once_only_after_primary_candidate_commit():
    driver = Driver(hold_commit=True)
    repo, session = repository(driver)
    observed = []
    repo.report_signals.notify.side_effect = lambda *args: observed.append((driver.committed, args))
    task = asyncio.create_task(append(repo))
    try:
        await asyncio.wait_for(driver.commit_entered.wait(), 1)
        assert len(driver.statements) == 4
        assert any("INSERT INTO screeners_stage_symbol_results" in sql for sql, _ in driver.statements)
        assert not driver.committed
        repo.report_signals.notify.assert_not_called()
        driver.release_commit.set()
        await asyncio.wait_for(task, 1)
    finally:
        driver.release_commit.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert observed == [(True, ("screeners.report.archive", "*"))]
    assert driver.committed and not driver.rolled_back and driver.closed
    assert not session._commit_callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [1, 2, 3, 4])
async def test_results_sql_failure_rolls_back_without_notification(statement):
    driver = Driver(fail_statement=statement)
    repo, session = repository(driver)
    with pytest.raises(RuntimeError, match="SQL write failed"):
        await append(repo)
    assert driver.rolled_back and not driver.committed and driver.closed
    repo.report_signals.notify.assert_not_called()
    assert not session._commit_callbacks


@pytest.mark.asyncio
async def test_results_commit_failure_discards_registered_notification():
    driver = Driver(fail_commit=True)
    repo, session = repository(driver)
    with pytest.raises(RuntimeError, match="SQL commit failed"):
        await append(repo)
    assert len(driver.statements) == 4
    assert driver.rolled_back and not driver.committed and driver.closed
    repo.report_signals.notify.assert_not_called()
    assert not session._commit_callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize("stage_key", ["DISCOVERY", "FIELDS", "FILTERS", "DETECT"])
async def test_non_results_trace_does_not_wake_reports(stage_key):
    driver = Driver()
    repo, _ = repository(driver)
    await append(repo, stage_key=stage_key)
    assert driver.committed and len(driver.statements) == 4
    repo.report_signals.notify.assert_not_called()


@pytest.mark.asyncio
async def test_notification_failure_does_not_fail_or_repeat_committed_trace(caplog):
    driver = Driver()
    repo, session = repository(driver)
    repo.report_signals.notify.side_effect = RuntimeError("change publisher unavailable")
    await append(repo)
    assert driver.committed and not driver.rolled_back and driver.closed
    assert len(driver.statements) == 4
    repo.report_signals.notify.assert_called_once_with("screeners.report.archive", "*")
    assert not session._commit_callbacks
    assert "Committed transaction notification failed" in caplog.text


@pytest.mark.asyncio
async def test_trace_without_report_publisher_keeps_existing_write_behavior():
    driver = Driver()
    repo, _ = repository(driver, signals=False)
    await append(repo)
    assert driver.committed and not driver.rolled_back and len(driver.statements) == 4
