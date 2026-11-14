import ast
import asyncio
import copy
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1] / "src/strategy_spec_service"
spec = importlib.util.spec_from_file_location(
    "checkpoint_test.runtime_state", ROOT / "runtime_state.py"
)
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)
sys.modules["checkpoint_test"] = types.ModuleType("checkpoint_test")
sys.modules["checkpoint_test.runtime_state"] = state
tree = ast.parse((ROOT / "repository.py").read_text())
cls = next(
    n
    for n in tree.body
    if isinstance(n, ast.ClassDef) and n.name == "StrategySpecRepository"
)
method = next(
    n
    for n in cls.body
    if isinstance(n, ast.AsyncFunctionDef) and n.name == "commit_feature_runtime"
)
module = ast.fix_missing_locations(
    ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations")], level=0
            ),
            ast.ClassDef(
                name="Base", bases=[], keywords=[], body=[method], decorator_list=[]
            ),
        ],
        type_ignores=[],
    )
)
ns = {
    "__name__": "checkpoint_test.repository",
    "__package__": "checkpoint_test",
    "json": json,
}
exec(compile(module, str(ROOT / "repository.py"), "exec"), ns)


class Repo(ns["Base"]):
    def __init__(self):
        self.data = {
            "run_id": "run",
            "version_id": 7,
            "status": "running",
            "runtime_state_json": {},
        }
        self.lock = asyncio.Lock()
        self.fail = False
        self.fail_after_commit = False
        self.notifications = 0

    def session_factory(self):
        return Session(self)

    def _dump_json(self, x):
        return json.dumps(x)

    def _deployment_changed(self, *a):
        self.notifications += 1

    async def get_deployment(self, *a):
        return copy.deepcopy(self.data)


class Session:
    def __init__(self, r):
        self.r = r
        self.callbacks = []

    async def __aenter__(self):
        await self.r.lock.acquire()
        self.staged = copy.deepcopy(self.r.data)
        return self

    async def __aexit__(self, *a):
        self.r.lock.release()

    async def execute(self, sql, params):
        if sql.startswith("SELECT"):
            assert sql.endswith("FOR UPDATE")
            return types.SimpleNamespace(
                mappings=lambda: types.SimpleNamespace(
                    first=lambda: copy.deepcopy(self.staged)
                )
            )
        assert sql.startswith("UPDATE strategy_deployments SET runtime_state_json")
        self.staged["runtime_state_json"] = json.loads(params[0])

    def after_commit(self, cb):
        self.callbacks.append(cb)

    async def commit(self):
        if self.r.fail:
            raise RuntimeError("commit failed")
        self.r.data = copy.deepcopy(self.staged)
        for cb in self.callbacks:
            cb()
        if self.r.fail_after_commit:
            raise RuntimeError("response lost")


def snapshot(revision=1):
    return {
        "featureCheckpointState": {
            "revision": revision,
            "nodes": {"pool": {"state": "opaque"}},
        },
        "lastProcessedBarTimestamps": {"MNQ|bar_5m": "2026-11-14T10:00:00Z"},
        "lastSucceededBarTimestamps": {"MNQ|bar_5m": "2026-11-14T10:00:00Z"},
    }


async def commit(r, run="run", version=7, proposal=None):
    return await r.commit_feature_runtime(
        1,
        run_id=run,
        version_id=version,
        expected_revision=0,
        runtime_state=proposal or snapshot(),
    )


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_commit_restart(self):
        r = Repo()
        await commit(r)
        restart = Repo()
        restart.data = copy.deepcopy(r.data)
        self.assertEqual(
            (await restart.get_deployment(1))["runtime_state_json"], snapshot()
        )

    async def test_failed_commit_retry(self):
        r = Repo()
        r.fail = True
        with self.assertRaisesRegex(RuntimeError, "commit failed"):
            await commit(r)
        self.assertEqual(r.data["runtime_state_json"], {})
        r.fail = False
        await commit(r)
        self.assertEqual(r.data["runtime_state_json"], snapshot())

    async def test_duplicate(self):
        r = Repo()
        out = await asyncio.gather(commit(r), commit(r), return_exceptions=True)
        self.assertEqual(sum(isinstance(x, RuntimeError) for x in out), 1)
        self.assertEqual(r.notifications, 1)

    async def test_run_changed(self):
        with self.assertRaisesRegex(RuntimeError, "deployment_changed"):
            await commit(Repo(), run="old")

    async def test_version_changed(self):
        with self.assertRaisesRegex(RuntimeError, "deployment_changed"):
            await commit(Repo(), version=6)

    async def test_pause(self):
        r = Repo()
        r.data["status"] = "stopped"
        with self.assertRaisesRegex(RuntimeError, "deployment_changed"):
            await commit(r)

    async def test_cursor_ahead(self):
        r = Repo()
        r.data["runtime_state_json"] = {
            "lastSucceededBarTimestamps": {"MNQ|bar_5m": "2026-11-14T10:05:00Z"}
        }
        before = copy.deepcopy(r.data)
        with self.assertRaisesRegex(RuntimeError, "completion_cursor_changed"):
            await commit(r)
        self.assertEqual(r.data, before)

    async def test_preserve_other_projection(self):
        r = Repo()
        r.data["runtime_state_json"] = {"risk": "current"}
        await commit(r, proposal={**snapshot(), "risk": "stale"})
        self.assertEqual(r.data["runtime_state_json"]["risk"], "current")

    async def test_unknown_commit(self):
        r = Repo()
        r.fail_after_commit = True
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            await commit(r)
        self.assertEqual((await r.get_deployment(1))["runtime_state_json"], snapshot())
        r.fail_after_commit = False
        with self.assertRaisesRegex(RuntimeError, "write_conflict"):
            await commit(r)
        self.assertEqual(r.notifications, 1)

    async def test_recovery_cannot_overwrite(self):
        for incoming in ({}, snapshot(1), snapshot(99)):
            self.assertEqual(
                state.retain_runtime_cursors(snapshot(3), incoming)[
                    "featureCheckpointState"
                ],
                snapshot(3)["featureCheckpointState"],
            )
        self.assertNotIn(
            "featureCheckpointState", state.retain_runtime_cursors({}, snapshot())
        )


if __name__ == "__main__":
    unittest.main()
