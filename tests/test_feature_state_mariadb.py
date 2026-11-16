"""Opt-in real MariaDB row-lock/CAS tests; no strategy, broker or order is run."""

import asyncio
import copy
import json

import pytest

from src.strategy_spec_service.repository import StrategySpecRepository
from tests.mariadb_fixture import isolated_database


class CheckpointRepository(StrategySpecRepository):
    """Only the unrelated deployment joins are excluded from this DB fixture."""

    def __init__(self, sessions):
        super().__init__(sessions)
        self.notifications = 0

    def _deployment_changed(self, deployment_id):
        self.notifications += 1

    async def get_deployment(self, deployment_id):
        row = await self.fetch_one(
            "SELECT * FROM strategy_deployments WHERE id = ?", (deployment_id,)
        )
        return {**row, "runtime_state_json": json.loads(row["runtime_state_json"])}


async def seed(db, runtime=None, *, status="running", run="run", version=7):
    async with db.session_factory()() as session:
        await session.execute("""CREATE TABLE IF NOT EXISTS strategy_deployments (
            id BIGINT PRIMARY KEY, run_id VARCHAR(100), version_id BIGINT,
            status VARCHAR(32), runtime_state_json LONGTEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB""")
        await session.execute("DELETE FROM strategy_deployments")
        await session.execute(
            "INSERT INTO strategy_deployments (id, run_id, version_id, status, runtime_state_json) VALUES (?, ?, ?, ?, ?)",
            (1, run, version, status, json.dumps(runtime or {})),
        )
        await session.commit()


def pending(revision=1):
    return {
        "featureCheckpointState": {
            "revision": revision,
            "phase": "pending",
            "trigger": {"subscriptionId": "TEST|bar_5m", "timestamp": "2026-11-14T10:00:00Z"},
            "inputs": {"bars": [{"timestamp": "2026-11-14T10:00:00Z", "close": 100}]},
            "result": {"synthetic": "accepted computation retained before dispatch"},
        },
        "lastProcessedBarTimestamps": {"TEST|bar_5m": "2026-11-14T10:00:00Z"},
        "lastSucceededBarTimestamps": {"TEST|bar_5m": "2026-11-14T09:55:00Z"},
    }


async def commit(repo, proposal=None, *, revision=0):
    return await repo.commit_feature_runtime(
        1, run_id="run", version_id=7,
        expected_revision=revision, runtime_state=proposal or pending(),
    )


class FaultSession:
    """Keep the real SDK session, transaction and driver; inject a single fault."""

    def __init__(self, session, mode):
        self.session, self.mode = session, mode

    async def __aenter__(self):
        await self.session.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.session.__aexit__(*args)

    def after_commit(self, callback):
        self.session.after_commit(callback)

    async def execute(self, sql, parameters=None):
        result = await self.session.execute(sql, parameters)
        if self.mode == "rollback" and sql.startswith("UPDATE strategy_deployments"):
            # A server-side SQL error after the real UPDATE must roll it all back.
            await self.session.execute("INSERT INTO deliberately_missing_checkpoint_table VALUES (1)")
        return result

    async def commit(self):
        await self.session.commit()
        if self.mode == "lost_response":
            raise ConnectionError("synthetic response lost after real commit")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_mariadb_pending_completion_and_competing_writers():
    async with isolated_database() as db:
        await seed(db, {"risk": "current"})
        first = CheckpointRepository(db.session_factory())
        second = CheckpointRepository(db.session_factory())
        proposal = {**pending(), "risk": "stale proposal"}
        results = await asyncio.gather(
            commit(first, copy.deepcopy(proposal)),
            commit(second, copy.deepcopy(proposal)), return_exceptions=True,
        )
        assert sum(isinstance(x, dict) for x in results) == 1
        failures = [x for x in results if isinstance(x, Exception)]
        assert len(failures) == 1 and str(failures[0]) == "feature_checkpoint_write_conflict"
        assert first.notifications + second.notifications == 1

        # A new repository/session reads the exact durable pending inputs/result.
        restarted = CheckpointRepository(db.session_factory())
        state = (await restarted.get_deployment(1))["runtime_state_json"]
        assert state == {**pending(), "risk": "current"}
        done = pending(2)
        done["featureCheckpointState"]["phase"] = "done"
        done["lastSucceededBarTimestamps"] = dict(done["lastProcessedBarTimestamps"])
        await commit(restarted, done, revision=1)
        stored = (await second.get_deployment(1))["runtime_state_json"]
        assert stored == {**done, "risk": "current"}
        assert restarted.notifications == 1


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rollback", "lost_response"])
async def test_real_mariadb_failure_atomicity_and_uncertain_commit(mode):
    async with isolated_database() as db:
        await seed(db)
        sessions = db.session_factory()
        failing = CheckpointRepository(lambda: FaultSession(sessions(), mode))
        with pytest.raises(Exception) as raised:
            await commit(failing)
        if mode == "lost_response":
            assert isinstance(raised.value, ConnectionError)
        else:
            assert "deliberately_missing_checkpoint_table" in str(raised.value)
        fresh = CheckpointRepository(sessions)
        stored = (await fresh.get_deployment(1))["runtime_state_json"]
        if mode == "rollback":
            assert stored == {} and failing.notifications == 0
            await commit(fresh)
            assert (await fresh.get_deployment(1))["runtime_state_json"] == pending()
        else:
            assert stored == pending() and failing.notifications == 1
            with pytest.raises(RuntimeError, match="feature_checkpoint_write_conflict"):
                await commit(fresh)
            assert fresh.notifications == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_mariadb_changed_deployment_and_completion_clock_are_fenced():
    async with isolated_database() as db:
        repo = CheckpointRepository(db.session_factory())
        for change in ({"run": "replacement"}, {"version": 8}, {"status": "stopped"}):
            await seed(db, **change)
            with pytest.raises(RuntimeError, match="feature_checkpoint_deployment_changed"):
                await commit(repo)
            assert (await repo.get_deployment(1))["runtime_state_json"] == {}
        advanced = {"lastSucceededBarTimestamps": {"TEST|bar_5m": "2026-11-14T10:05:00Z"}}
        await seed(db, advanced)
        with pytest.raises(RuntimeError, match="feature_checkpoint_completion_cursor_changed"):
            await commit(repo)
        assert (await repo.get_deployment(1))["runtime_state_json"] == advanced
        assert repo.notifications == 0
