"""Production reconciler and durable worker; synthetic dependencies, no broker IO."""
import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.cash_callback_settlement import CashCallbackSettlement


class Signals:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.opened = 0

    async def open(self):
        self.opened += 1
        return self

    async def wait(self):
        return await self.queue.get()


class Database:
    """Execute the unchanged production read SQL against an empty local ledger."""
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.queries = []
        for ddl in (
            'CREATE TABLE order_exposure_dispatch (account_key TEXT, order_id INT, phase TEXT, native_dispatch_hash TEXT, settlement_receipt TEXT)',
            'CREATE TABLE order_cash_reflection (account_key TEXT, order_id INT, receipt TEXT)',
            'CREATE TABLE order_cash_close_lot (account_key TEXT, order_id INT, entry_order_id INT, consumed_quantity INT)',
            'CREATE TABLE order_cash_reduction (account_key TEXT, order_id INT, phase TEXT)',
            'CREATE TABLE order_cash_risk_release (account_key TEXT, order_id INT)',
        ):
            self.connection.execute(ddl)

    @asynccontextmanager
    async def sessions(self):
        yield self

    async def execute(self, sql, params):
        self.queries.append(sql)
        values = self.connection.execute(sql, params).fetchall()
        return N(mappings=lambda: N(first=lambda: values[0] if values else None, all=lambda: values))


@pytest.fixture
def actor():
    db, signals = Database(), Signals()
    runner = N(current_option_context=AsyncMock(side_effect=unavailable()))
    guard = N(guard=AsyncMock())
    service = N(_exposure_admission=N(repository=db, guard=guard),
                _guarded_runner_client=runner, _change_signals=signals)
    worker = CashCallbackSettlement(service)
    yield worker, runner, guard, db, signals
    db.connection.close()


def unavailable(status=422):
    return OptionDomainError('BROKER_CONNECTION_UNAVAILABLE', 'synthetic private upstream detail', status=status)


def target():
    return N(broker='IBKR', environment='PAPER', account_id='SYNTHETIC')


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_wait_is_visible_deduplicated_and_does_not_touch_ledger_or_guards(actor, caplog):
    worker, runner, guard, db, _ = actor
    worker.last_errors = {123: 'RETAINED_FAILURE'}
    with caplog.at_level(logging.INFO):
        assert await worker.tick() == []
        since = worker.context_wait['since']
        assert await worker.tick() == []
    assert worker.context_wait == {'state': 'WAITING_CONTEXT', 'reason': 'BROKER_CONNECTION_UNAVAILABLE', 'since': since}
    assert worker.last_errors == {123: 'RETAINED_FAILURE'}
    assert db.queries == []
    guard.guard.assert_not_awaited()
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert record.reconciliation_state == 'WAITING_CONTEXT'
    assert record.reason_code == 'BROKER_CONNECTION_UNAVAILABLE'
    assert 'private upstream' not in caplog.text


@pytest.mark.asyncio
async def test_long_wait_reemits_warning_only_when_a_notification_calls_tick(actor, caplog, monkeypatch):
    worker, runner, _, _, _ = actor
    clock = [100.0]
    monkeypatch.setattr('src.orders.cash_callback_settlement.time.monotonic', lambda: clock[0])
    with caplog.at_level(logging.WARNING):
        await worker.tick()
        clock[0] = 159
        await worker.tick()
        clock[0] = 160
        await worker.tick()
    assert len(caplog.records) == 2
    assert caplog.records[0].waiting_since == caplog.records[1].waiting_since


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [
    OptionDomainError('FORBIDDEN', 'denied', status=403),
    unavailable(401), unavailable(403), unavailable(500), unavailable(502),
    OptionDomainError('BROKER_OPTIONS_RESPONSE_INVALID', 'invalid', status=502),
    OptionDomainError('EXECUTION_TARGET_CHANGED', 'different', status=409),
    RuntimeError('unknown'),
])
async def test_unknown_auth_and_contract_errors_are_not_downgraded(actor, error):
    worker, runner, _, db, _ = actor
    runner.current_option_context.side_effect = error
    with pytest.raises(type(error)) as caught:
        await worker.tick()
    assert caught.value is error
    assert worker.context_wait is None and db.queries == []


@pytest.mark.asyncio
async def test_cancelled_context_read_propagates(actor):
    worker, runner, _, _, _ = actor
    runner.current_option_context.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await worker.tick()
    assert worker.context_wait is None


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [422, 503])
async def test_real_worker_recovers_same_instance_on_committed_context_and_stops_cleanly(actor, caplog, status):
    worker, runner, guard, db, signals = actor
    runner.current_option_context.side_effect = unavailable(status)
    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(worker.run())
        try:
            await until(lambda: worker.context_wait is not None)
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done() and runner.current_option_context.await_count == 1
            assert not db.queries
            runner.current_option_context.side_effect = None
            runner.current_option_context.return_value = target()
            signals.queue.put_nowait([('runner.options.context', '*')])
            await until(lambda: len(db.queries) == 3)
            assert worker.context_wait is None
            assert guard.guard.await_count == 1
            assert all(query.lstrip().upper().startswith('SELECT') for query in db.queries)
            signals.queue.put_nowait([('runner.options.context', '*')])
            await until(lambda: len(db.queries) == 6)
            assert guard.guard.await_count == 2
            assert signals.opened == 1
            assert not task.done()
            assert sum(r.reconciliation_state == 'CONTEXT_RESTORED' for r in caplog.records if hasattr(r, 'reconciliation_state')) == 1
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_recovery_does_not_bypass_existing_account_filter_or_guard(actor):
    worker, runner, guard, db, _ = actor
    await worker.tick()
    runner.current_option_context.side_effect = None
    runner.current_option_context.return_value = target()
    assert await worker.tick({'unrelated-account'}) == []
    guard.guard.assert_not_awaited()
    assert db.queries == []
    guard.guard.side_effect = OptionDomainError('EXECUTION_TARGET_CHANGED', 'guard rejected')
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await worker.tick({account_key(target())})
    assert db.queries == []


@pytest.mark.asyncio
async def test_unknown_error_stays_error_in_real_worker_and_worker_can_shutdown(actor, caplog):
    worker, runner, _, _, _ = actor
    runner.current_option_context.side_effect = OptionDomainError('BROKER_OPTIONS_RESPONSE_INVALID', 'malformed')
    with caplog.at_level(logging.ERROR):
        task = asyncio.create_task(worker.run())
        try:
            await until(lambda: bool(caplog.records))
            assert caplog.records[0].levelno == logging.ERROR
            assert caplog.records[0].exc_info
            assert not task.done()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_pending_order_is_retained_and_same_id_revisited_after_recovery(actor):
    worker, runner, guard, db, _ = actor
    key = account_key(target())
    db.connection.execute('INSERT INTO order_exposure_dispatch VALUES (?, 91, ?, ?, NULL)',
                          (key, 'UNKNOWN', 'synthetic-native-hash'))
    assert await worker.tick() == []
    stored = tuple(db.connection.execute('SELECT * FROM order_exposure_dispatch').fetchone())
    runner.current_option_context.side_effect = None
    runner.current_option_context.return_value = target()
    seen = []
    async def settle(target_value, orders, failures):
        seen.extend(orders)
        return []  # Boundary remains unresolved; never assert settlement from a wake-up.
    worker.settle_orders = settle
    assert await worker.tick() == []
    assert await worker.tick() == []
    assert seen == [91, 91]
    assert tuple(db.connection.execute('SELECT * FROM order_exposure_dispatch').fetchone()) == stored
    assert guard.guard.await_count == 2
