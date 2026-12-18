"""Transactional contract tests using real SQLite rollback and serialized sessions.

The adapter removes MariaDB's row-lock syntax while holding a transaction mutex;
production queries keep FOR UPDATE. No network or trading service is involved.
"""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re
import sqlite3
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError

from src.strategy_spec_service.combination_jobs import (
    CombinationJobRepository, LostReportLease, ReportDayResult,
)


class Rows:
    def __init__(self, cursor):
        self.rowcount = cursor.rowcount
        self._rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
    def mappings(self):
        return self
    def first(self):
        return self._rows[0] if self._rows else None
    def all(self):
        return self._rows


class Session:
    def __init__(self, db):
        self.db = db
        self.finished = False
    async def __aenter__(self):
        await self.db.lock.acquire()
        self.db.conn.execute("BEGIN")
        return self
    async def __aexit__(self, kind, exc, tb):
        if not self.finished:
            self.db.conn.execute("ROLLBACK" if kind else "COMMIT")
        self.db.lock.release()
    async def commit(self):
        self.db.conn.execute("COMMIT")
        self.finished = True
    async def execute(self, sql, params=()):
        self.db.queries.append(sql)
        if self.db.deadlock_at and self.db.deadlock_at in sql:
            self.db.deadlock_at = None
            raise OperationalError(sql, (), RuntimeError(1213, 'Deadlock found'))
        if self.db.fail_result_insert and "INSERT INTO report_combination_day_results" in sql:
            raise RuntimeError("simulated storage failure")
        sql = sql.replace(" FOR UPDATE", "").replace("UTC_TIMESTAMP(6)", "utc_now()")
        sql = sql.replace("TIMESTAMPADD(SECOND,?,utc_now())", "timestampadd(?,utc_now())")
        sql = sql.replace("ON DUPLICATE KEY UPDATE combo_id=combo_id",
                          "ON CONFLICT(combo_id,session_date) DO NOTHING")
        return Rows(self.db.conn.execute(sql, tuple(str(p) if isinstance(p, date) else p for p in params)))


class Database:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = asyncio.Lock()
        self.queries = []
        self.fail_result_insert = False
        self.deadlock_at = None
        self.now = datetime(2026, 10, 16, 21, tzinfo=timezone.utc)
        self.conn.create_function("JSON_UNQUOTE", 1, lambda value:
                                  json.loads(value) if isinstance(value, str) and value.startswith('"') else value)
        self.conn.create_function("JSON_LENGTH", 1, lambda value:
                                  len(json.loads(value)) if value is not None else None)
        self.conn.create_function("utc_now", 0, lambda: self.clock())
        self.conn.create_function("timestampadd", 2, lambda seconds, stamp:
                                  (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat(sep=" "))
        self.conn.executescript("""
            CREATE TABLE report_combinations(combo_id TEXT PRIMARY KEY,local_scope TEXT,
                snapshot_hash TEXT,auto_update INTEGER DEFAULT 1,revision INTEGER DEFAULT 1,updated_at TEXT);
            INSERT INTO report_combinations(combo_id,local_scope,snapshot_hash) VALUES('c','local','frozen');
            CREATE TABLE report_combination_days(combo_id TEXT,session_date TEXT,state TEXT,
                reason TEXT,net_pnl TEXT,trade_count INTEGER,active_revision INTEGER DEFAULT 0,
                PRIMARY KEY(combo_id,session_date));
            CREATE TABLE report_combination_jobs(job_id TEXT PRIMARY KEY,combo_id TEXT,
                session_date TEXT,snapshot_hash TEXT,input_hash TEXT,input_json TEXT,generation INTEGER,request_id TEXT,state TEXT,
                attempt INTEGER DEFAULT 0,lease_token TEXT,lease_until TEXT,next_retry_at TEXT,
                reason TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT,
                UNIQUE(combo_id,session_date,generation),UNIQUE(combo_id,request_id));
            CREATE TABLE report_combination_job_heads(combo_id TEXT,session_date TEXT,desired_job_id TEXT,
                generation INTEGER,PRIMARY KEY(combo_id,session_date));
            CREATE TABLE report_combination_day_results(job_id TEXT PRIMARY KEY,combo_id TEXT,
                session_date TEXT,revision INTEGER,input_hash TEXT,state TEXT,net_pnl TEXT,
                trade_count INTEGER,evidence_json TEXT,gross_pnl TEXT,fees TEXT,price_view TEXT,UNIQUE(combo_id,session_date,revision));
        """)
        self.repo = CombinationJobRepository(lambda: Session(self))
    def clock(self):
        return self.now.replace(tzinfo=None).isoformat(sep=" ")
    def one(self, table):
        return dict(self.conn.execute(f"SELECT * FROM {table}").fetchone())


async def enqueue(db, manifest=None):
    return await db.repo.enqueue(combo_id="c", session_date=date(2026, 10, 16),
                                 snapshot_hash="frozen", manifest=manifest or {"scanHash": "1"})


def result(job, net="12.50", state="COMPLETE", trades=1):
    return ReportDayResult(state, Decimal(net), trades,
                           {"inputHash": job["input_hash"], "engineDigest": "verified-engine"}, Decimal(net), Decimal(0))


@pytest.mark.asyncio
async def test_duplicate_enqueue_and_concurrent_claim_are_idempotent():
    db = Database()
    first, duplicate = await asyncio.gather(enqueue(db), enqueue(db))
    assert first["job_id"] == duplicate["job_id"]
    assert sorted([first["reused"], duplicate["reused"]]) == [False, True]
    a, b = await asyncio.gather(db.repo.claim(), db.repo.claim())
    assert (a is None) != (b is None)
    assert db.one("report_combination_jobs")["attempt"] == 1
    assert any("report_combination_days" in sql and "FOR UPDATE" in sql for sql in db.queries)


@pytest.mark.asyncio
async def test_commit_publishes_all_facts_and_one_active_revision_atomically():
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    await db.repo.complete(job, result(job))
    day = db.one("report_combination_days")
    assert (day["state"], day["net_pnl"], day["active_revision"]) == ("COMPLETE", "12.50", 1)
    assert db.one("report_combination_jobs")["state"] == "COMPLETE"
    assert db.one("report_combination_day_results")["revision"] == 1
    assert (await enqueue(db))["reused"] is True
    assert await db.repo.claim() is None


@pytest.mark.asyncio
async def test_report_deadlocks_retry_the_transaction_without_replaying_results():
    db = Database()
    notify = AsyncMock()
    db.repo.on_updated = notify
    await enqueue(db)
    notify.reset_mock()

    db.deadlock_at = "UPDATE report_combination_jobs SET state='RUNNING'"
    job = await db.repo.claim()
    assert job['attempt'] == 1
    notify.assert_awaited_once_with('c', 'combination')

    notify.reset_mock()
    db.deadlock_at = 'INSERT INTO report_combination_day_results'
    await db.repo.complete(job, result(job))
    assert db.one('report_combination_day_results')['revision'] == 1
    assert db.one('report_combination_jobs')['state'] == 'COMPLETE'
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_day_results').fetchone()[0] == 1
    notify.assert_awaited_once_with('c', 'combination')


@pytest.mark.asyncio
async def test_feature_checkpoint_only_comes_from_published_local_prior_snapshot():
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    checkpoint = {"derived": "checksummed-by-SDK"}
    evidence = {"inputHash": job['input_hash'], "engineDigest": "engine", "instances": [{
        "featureCheckpoint": checkpoint, "inputManifest": {"instrument": {"instrumentId": "conid:1"}},
    }]}
    assert await db.repo.latest_feature_checkpoints('c', date(2026,10,17), 'frozen', 'engine') == {}
    await db.repo.complete(job, ReportDayResult('COMPLETE', Decimal(1), 1, evidence, Decimal(1), Decimal(0)))
    expected = {'conid:1': checkpoint}
    assert await db.repo.latest_feature_checkpoints('c', date(2026,10,17), 'frozen', 'engine') == expected
    for combo, before, snapshot, engine in [
        ('other', date(2026,10,17), 'frozen', 'engine'),
        ('c', date(2026,10,16), 'frozen', 'engine'),
        ('c', date(2026,10,17), 'changed', 'engine'),
        ('c', date(2026,10,17), 'frozen', 'new-runtime'),
    ]:
        assert await db.repo.latest_feature_checkpoints(combo, before, snapshot, engine) == {}
    db.conn.execute("UPDATE report_combination_days SET active_revision=0")
    assert await db.repo.latest_feature_checkpoints('c', date(2026,10,17), 'frozen', 'engine') == {}
    db.conn.execute("UPDATE report_combination_days SET active_revision=1")
    db.conn.execute("UPDATE report_combinations SET local_scope='other'")
    assert await db.repo.latest_feature_checkpoints('c', date(2026,10,17), 'frozen', 'engine') == {}


@pytest.mark.asyncio
async def test_result_insert_failure_rolls_back_job_and_day_publication():
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    db.fail_result_insert = True
    with pytest.raises(RuntimeError, match="storage failure"):
        await db.repo.complete(job, result(job))
    assert db.one("report_combination_jobs")["state"] == "RUNNING"
    assert db.one("report_combination_days")["active_revision"] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_day_results").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_expired_lease_cannot_heartbeat_or_publish_after_reclaim():
    db = Database()
    await enqueue(db)
    old = await db.repo.claim(lease_seconds=10)
    db.now += timedelta(seconds=11)
    with pytest.raises(LostReportLease):
        await db.repo.heartbeat(old["job_id"], old["lease_token"])
    new = await db.repo.claim()
    assert old["lease_token"] != new["lease_token"]
    with pytest.raises(LostReportLease):
        await db.repo.complete(old, result(old))
    await db.repo.complete(new, result(new))
    assert db.one("report_combination_days")["active_revision"] == 1


@pytest.mark.asyncio
async def test_new_input_fences_old_worker_and_preserves_previous_immutable_result():
    db = Database()
    await enqueue(db)
    first = await db.repo.claim()
    await db.repo.complete(first, result(first))
    await enqueue(db, {"scanHash": "2"})
    second = await db.repo.claim()
    await enqueue(db, {"scanHash": "3"})
    third = await db.repo.claim()
    with pytest.raises(LostReportLease):
        await db.repo.complete(second, result(second, "999"))
    assert db.one("report_combination_days")["net_pnl"] == "12.50"
    assert db.one("report_combination_days")["state"] == "RUNNING"
    await db.repo.complete(third, result(third, "3.00"))
    assert db.one("report_combination_days")["active_revision"] == 2
    assert db.one("report_combination_days")["net_pnl"] == "3.00"
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_day_results").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_waiting_data_never_retries_without_actual_input_change():
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    await db.repo.fail(job, reason="HISTORY_NOT_READY")
    day = db.one("report_combination_days")
    assert (day["state"], day["net_pnl"], day["active_revision"]) == ("WAITING_DATA", None, 0)
    assert await db.repo.claim() is None
    db.now += timedelta(seconds=301)
    assert await db.repo.claim() is None
    await db.repo.resume_waiting_inputs()
    retry = await db.repo.claim()
    assert retry["attempt"] == 2
    assert retry["job_id"] == job["job_id"]


@pytest.mark.asyncio
async def test_cancel_fences_running_work_and_updates_day_under_same_lock():
    db = Database()
    created = await enqueue(db)
    job = await db.repo.claim()
    assert await db.repo.cancel(created["job_id"])
    assert db.one("report_combination_days")["state"] == "CANCELLED"
    with pytest.raises(LostReportLease):
        await db.repo.complete(job, result(job))
    assert await db.repo.claim() is None
    assert not await db.repo.cancel(created["job_id"])


@pytest.mark.asyncio
async def test_complete_wins_cancel_race_without_canceling_published_result():
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    completed, cancelled = await asyncio.gather(db.repo.complete(job, result(job)),
                                               db.repo.cancel(job["job_id"]))
    assert cancelled is False
    assert db.one("report_combination_days")["state"] == "COMPLETE"


@pytest.mark.asyncio
async def test_changed_snapshot_is_rejected_before_mutation():
    db = Database()
    with pytest.raises(ValueError, match="SNAPSHOT_CHANGED"):
        await db.repo.enqueue(combo_id="c", session_date=date(2026, 10, 16),
                              snapshot_hash="changed", manifest={})
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_jobs").fetchone()[0] == 0


def test_invalid_results_cannot_be_marked_complete():
    for state, pnl, count in [("WAITING_DATA", "0", 0), ("COMPLETE", "NaN", 0),
                              ("COMPLETE_NO_SELECTION", "1", 0), ("COMPLETE", "1", -1)]:
        with pytest.raises(ValueError):
            ReportDayResult(state, Decimal(pnl), count, {"inputHash": "x", "engineDigest": "e"})


@pytest.mark.asyncio
async def test_returning_to_old_input_creates_new_generation_and_fences_intermediate_work():
    db = Database()
    first = await enqueue(db, {"scanHash": "A"})
    job_a = await db.repo.claim()
    await db.repo.complete(job_a, result(job_a))
    await enqueue(db, {"scanHash": "B"})
    job_b = await db.repo.claim()
    again = await enqueue(db, {"scanHash": "A"})
    assert not again["reused"] and again["job_id"] != first["job_id"] and again["generation"] == 3
    with pytest.raises(LostReportLease):
        await db.repo.complete(job_b, result(job_b))
    job_a2 = await db.repo.claim()
    await db.repo.complete(job_a2, result(job_a2))
    assert db.one("report_combination_days")["active_revision"] == 2
    assert db.conn.execute("SELECT count(*) FROM report_combination_day_results").fetchone()[0] == 2
    assert (await enqueue(db, {"scanHash": "A"}))["reused"]


@pytest.mark.asyncio
async def test_returning_to_superseded_input_does_not_leave_stale_running_lease():
    db = Database()
    await enqueue(db, {"scanHash": "A"})
    await enqueue(db, {"scanHash": "B"})
    job_b = await db.repo.claim()
    await enqueue(db, {"scanHash": "A"})
    assert db.conn.execute("SELECT state FROM report_combination_jobs WHERE job_id=?",
                           (job_b["job_id"],)).fetchone()[0] == "SUPERSEDED"
    assert db.one("report_combination_days")["state"] == "QUEUED"


@pytest.mark.asyncio
async def test_pause_blocks_new_schedule_but_running_job_can_complete():
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    await db.repo.set_auto_update('c', False, db.one('report_combinations')['revision'])
    with pytest.raises(ValueError, match='DISABLED'):
        await enqueue(db, {'scanHash': 'new'})
    await db.repo.complete(job, result(job))
    assert db.one('report_combination_days')['state'] == 'COMPLETE'
    assert not db.one('report_combinations')['auto_update']


@pytest.mark.asyncio
async def test_paused_continuation_requires_exact_live_lease_and_fences_old_generation():
    db = Database()
    await enqueue(db)
    old = await db.repo.claim()
    await db.repo.set_auto_update('c', False, db.one('report_combinations')['revision'])
    kwargs = dict(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen', manifest={'scanHash': 'new'})
    with pytest.raises(LostReportLease):
        await db.repo.enqueue(**kwargs, continuation_job={**old, 'lease_token': 'wrong'})
    with pytest.raises(LostReportLease):
        await db.repo.enqueue(**{**kwargs, 'session_date': date(2026, 10, 15)}, continuation_job=old)
    new = await db.repo.enqueue(**kwargs, continuation_job=old)
    assert new['generation'] == 2
    with pytest.raises(LostReportLease):
        await db.repo.complete(old, result(old))
    current = await db.repo.claim()
    await db.repo.complete(current, result(current))
    assert db.one('report_combination_days')['active_revision'] == 1


@pytest.mark.asyncio
async def test_pause_reenable_and_new_input_do_not_restore_old_lease():
    db = Database()
    await enqueue(db)
    old = await db.repo.claim()
    await db.repo.set_auto_update('c', False, db.one('report_combinations')['revision'])
    await db.repo.set_auto_update('c', True, db.one('report_combinations')['revision'])
    await enqueue(db, {'scanHash': 'new'})
    with pytest.raises(LostReportLease):
        await db.repo.complete(old, result(old))
    current = await db.repo.claim()
    await db.repo.complete(current, result(current))
    assert db.one('report_combination_days')['active_revision'] == 1


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_stale_continuation_cannot_supersede_current_head_while_auto_enabled_or_paused(enabled):
    db = Database()
    await enqueue(db, {'scanHash': 'A'})
    stale = await db.repo.claim()
    current = await enqueue(db, {'scanHash': 'Z'})
    db.conn.execute('UPDATE report_combinations SET auto_update=?', (enabled,))
    with pytest.raises(LostReportLease):
        await db.repo.enqueue(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen',
                              manifest={'scanHash': 'Y'}, continuation_job=stale)
    assert db.one('report_combination_job_heads')['desired_job_id'] == current['job_id']


@pytest.mark.asyncio
async def test_concurrent_planner_must_match_expected_head_or_identical_input():
    db = Database()
    first = await enqueue(db, {'scanHash': 'newer'})
    with pytest.raises(LostReportLease, match='PLAN_CHANGED'):
        await db.repo.enqueue(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen',
                              manifest={'scanHash': 'older'}, expected_head_job_id=None)
    same = await db.repo.enqueue(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen',
                                 manifest={'scanHash': 'newer'}, expected_head_job_id=None)
    assert same['job_id'] == first['job_id']


@pytest.mark.asyncio
async def test_manual_replan_is_idempotent_while_paused_and_rechecks_input():
    db = Database()
    await enqueue(db)
    first = await db.repo.claim()
    await db.repo.complete(first, result(first))
    await db.repo.set_auto_update('c', False, db.one('report_combinations')['revision'])
    revision = db.one('report_combinations')['revision']
    kwargs = dict(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen',
                  manifest={'phase': 'REPLAN_REQUEST', 'requestId': '11111111-1111-1111'},
                  manual_request_id='11111111-1111-1111', expected_revision=revision)
    requested = await db.repo.enqueue(**kwargs)
    duplicate = await db.repo.enqueue(**kwargs)
    assert requested['job_id'] == duplicate['job_id'] and duplicate['reused']
    request = await db.repo.claim()
    ready = await db.repo.enqueue(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen',
                                  manifest={'scanHash': 'corrected'}, continuation_job=request)
    assert ready['generation'] == 3
    current = await db.repo.claim()
    await db.repo.complete(current, result(current, net='14.50'))
    assert db.one('report_combination_days')['active_revision'] == 2
    assert db.one('report_combination_days')['net_pnl'] == '14.50'
    assert (await db.repo.enqueue(**kwargs))['reused']


@pytest.mark.asyncio
async def test_manual_replan_conflict_or_wrong_target_has_no_queue_side_effect():
    db = Database()
    await enqueue(db)
    count = db.conn.execute('SELECT count(*) FROM report_combination_jobs').fetchone()[0]
    kwargs = dict(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen',
                  manifest={'phase': 'REPLAN_REQUEST'}, manual_request_id='11111111-1111-1111', expected_revision=1)
    with pytest.raises(ValueError, match='CONFLICT'):
        await db.repo.enqueue(**kwargs)
    kwargs['expected_revision'] = db.one('report_combinations')['revision']
    with pytest.raises(KeyError):
        await db.repo.enqueue(**{**kwargs, 'session_date': date(2026, 10, 15)})
    assert db.conn.execute('SELECT count(*) FROM report_combination_jobs').fetchone()[0] == count
    await db.repo.enqueue(**kwargs)
    with pytest.raises(ValueError, match='REQUEST_CONFLICT'):
        await db.repo.enqueue(**{**kwargs, 'session_date': date(2026, 10, 15)})
    assert db.conn.execute('SELECT count(*) FROM report_combination_jobs').fetchone()[0] == count + 1


@pytest.mark.asyncio
async def test_manual_request_retry_is_same_intent_after_engine_or_data_change():
    db = Database()
    await enqueue(db)
    kwargs = dict(combo_id='c', session_date=date(2026, 10, 16), snapshot_hash='frozen',
                  manifest={'phase': 'REPLAN_REQUEST', 'engineDigest': 'old'}, manual_request_id='11111111-1111-1111',
                  expected_revision=db.one('report_combinations')['revision'])
    first = await db.repo.enqueue(**kwargs)
    retry = await db.repo.enqueue(**{**kwargs, 'manifest': {'phase': 'REPLAN_REQUEST', 'engineDigest': 'new'}})
    assert retry['reused'] and retry['job_id'] == first['job_id'] and retry['input_hash'] == first['input_hash']


@pytest.mark.asyncio
async def test_notifications_observe_committed_state_and_monotone_revision():
    db = Database()
    observed = []
    async def observe(combo_id, kind):
        assert combo_id == 'c' and kind == 'combination'
        assert not db.lock.locked(), 'notification must run after transaction release'
        row = await db.repo.fetch_one('SELECT * FROM report_combinations WHERE combo_id=?', ('c',))
        observed.append((row['revision'], db.one('report_combination_days')['state']))
    db.repo.on_updated = observe
    await asyncio.wait_for(enqueue(db), 1)
    first = await asyncio.wait_for(db.repo.claim(), 1)
    await asyncio.wait_for(db.repo.fail(first, reason='HISTORY_NOT_READY'), 1)
    db.now += timedelta(seconds=301)
    await db.repo.resume_waiting_inputs()
    retry = await asyncio.wait_for(db.repo.claim(), 1)
    await asyncio.wait_for(db.repo.complete(retry, result(retry)), 1)
    assert observed == [(2,'QUEUED'), (3,'RUNNING'), (4,'WAITING_DATA'),
                        (5,'RUNNING'), (6,'COMPLETE')]


@pytest.mark.asyncio
async def test_notification_failure_does_not_rollback_successful_publication():
    db = Database()
    db.repo.on_updated = AsyncMock(side_effect=RuntimeError('notification unavailable'))
    await enqueue(db)
    job = await db.repo.claim()
    await db.repo.complete(job, result(job))
    assert db.one('report_combination_jobs')['state'] == 'COMPLETE'
    assert db.one('report_combination_days')['active_revision'] == 1
    assert db.repo.on_updated.await_count == 3


@pytest.mark.asyncio
async def test_transaction_rollback_emits_no_completion_notification():
    db = Database()
    db.repo.on_updated = AsyncMock()
    await enqueue(db)
    job = await db.repo.claim()
    prior = db.repo.on_updated.await_count
    db.fail_result_insert = True
    with pytest.raises(RuntimeError, match='storage failure'):
        await db.repo.complete(job, result(job))
    assert db.repo.on_updated.await_count == prior
    assert db.one('report_combination_jobs')['state'] == 'RUNNING'
    assert db.one('report_combination_days')['active_revision'] == 0




@pytest.mark.asyncio
async def test_transient_input_failure_retries_durable_job_at_backoff_without_source_event():
    db = Database()
    await enqueue(db)
    first = await db.repo.claim()
    await db.repo.fail(first, reason='REPORT_HISTORY_UNAVAILABLE', retry_on_timer=True)
    assert db.one('report_combination_jobs')['state'] == 'QUEUED'
    assert await db.repo.claim() is None
    assert await db.repo.next_lease_deadline() == db.now + timedelta(seconds=300)
    db.now += timedelta(seconds=301)
    a, b = await asyncio.gather(db.repo.claim(), db.repo.claim())
    second = a or b
    assert (a is None) != (b is None)
    assert second['job_id'] == first['job_id'] and second['attempt'] == 2
    await db.repo.fail(second, reason='REPORT_HISTORY_UNAVAILABLE', retry_on_timer=True)
    assert await db.repo.next_lease_deadline() == db.now + timedelta(seconds=600)
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 1


@pytest.mark.asyncio
async def test_source_recovery_releases_long_outage_backoff_without_new_generation():
    db = Database()
    await enqueue(db)
    db.conn.execute("UPDATE report_combination_jobs SET attempt=178")
    job = await db.repo.claim()
    await db.repo.fail(job, reason='REPORT_SCREENERS_UNAVAILABLE', retry_on_timer=True)
    assert await db.repo.next_lease_deadline() == db.now + timedelta(hours=1)
    assert await db.repo.claim() is None
    await db.repo.resume_waiting_inputs()
    resumed = await db.repo.claim()
    assert resumed['job_id'] == job['job_id'] and resumed['attempt'] == 180
    assert resumed['reason'] is None
    assert db.one('report_combination_days')['reason'] is None
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["REPORT_EXECUTION_FAILED", "REPORT_HISTORY_UNAVAILABLE"])
async def test_source_recovery_preserves_unrelated_backoff(reason):
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    await db.repo.fail(job, reason=reason, retry_on_timer=True)
    for _ in range(3):
        await db.repo.resume_waiting_inputs()
        assert await db.repo.claim() is None
    assert await db.repo.next_lease_deadline() == db.now + timedelta(seconds=300)
    db.now += timedelta(seconds=301)
    assert (await db.repo.claim())["job_id"] == job["job_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize('engine,state,expected', [
    ('verified-engine', 'COMPLETE_NO_TRADES', 'QUEUED'),
    ('older-engine', 'COMPLETE_NO_TRADES', 'WAITING_DATA'),
    ('verified-engine', 'WAITING_DATA', 'WAITING_DATA'),
])
async def test_portfolio_dependency_resumes_only_after_matching_published_predecessor(engine,state,expected):
    db = Database()
    await enqueue(db)
    first = await db.repo.claim()
    await db.repo.complete(first, result(first, net='0', state='COMPLETE_NO_TRADES', trades=0))
    db.conn.execute("UPDATE report_combination_days SET state=? WHERE session_date='2026-10-16'", (state,))
    db.conn.execute("UPDATE report_combination_day_results SET evidence_json=?", (json.dumps({'engineDigest':engine}),))
    next_job = await db.repo.enqueue(combo_id='c',session_date=date(2026,10,19),snapshot_hash='frozen',
        manifest={'engineDigest':'verified-engine'})
    db.conn.execute("UPDATE report_combination_jobs SET state='WAITING_DATA',reason='REPORT_PORTFOLIO_CAPITAL_CHANGED' WHERE job_id=?", (next_job['job_id'],))
    db.conn.execute("UPDATE report_combinations SET auto_update=0")
    db.queries.clear()
    await db.repo.resume_portfolio_dependencies()
    row = db.conn.execute("SELECT state FROM report_combination_jobs WHERE job_id=?",(next_job['job_id'],)).fetchone()
    assert row['state'] == expected
    if expected == 'QUEUED':
        lock = next(i for i, sql in enumerate(db.queries) if 'report_combinations' in sql and 'FOR UPDATE' in sql)
        update = next(i for i, sql in enumerate(db.queries) if 'UPDATE report_combination_jobs' in sql)
        assert lock < update
        assert 'WHERE j.combo_id=?' in db.queries[update]
    assert db.one('report_combinations')['auto_update'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["REPORT_SCAN_REQUEST_INVALID", "REPORT_SCREENERS_ACCESS_DENIED"])
async def test_source_event_does_not_reopen_invalid_or_denied_archive_request(reason):
    db = Database()
    await enqueue(db)
    first = await db.repo.claim()
    await db.repo.fail(first, reason=reason)
    await db.repo.resume_waiting_inputs()

    job = db.one("report_combination_jobs")
    assert job["state"] == "WAITING_DATA"
    assert job["next_retry_at"] is None
    assert await db.repo.claim() is None


@pytest.mark.asyncio
async def test_failure_write_retries_a_rolled_back_deadlock_on_the_same_lease():
    db = Database()
    await enqueue(db)
    job = await db.repo.claim()
    db.deadlock_at = "UPDATE report_combination_days SET state=?,reason=?"
    await db.repo.fail(job, reason="REPORT_HISTORY_PROVIDER_UNAVAILABLE", retry_on_timer=True)
    recovered = db.one("report_combination_jobs")
    assert recovered["job_id"] == job["job_id"]
    assert recovered["state"] == "QUEUED"
    assert await db.repo.next_lease_deadline() == db.now + timedelta(seconds=300)
    assert db.one("report_combination_days")["reason"] == "REPORT_HISTORY_PROVIDER_UNAVAILABLE"
