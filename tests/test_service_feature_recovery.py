"""Real service method + real SDK, synthetic DB/input boundaries only. No orders."""

import ast
import asyncio
import copy
import importlib.util
import logging
import sys
import types
import unittest
import uuid
import time
from pathlib import Path
from datetime import datetime, timezone
from collections.abc import Mapping
from unittest.mock import AsyncMock, patch
from test_live_registered_checkpoint import workflow, rows, variables
from test_feature_state_commit import Repo as StorageRepo
from ati_shared_sdk.common.workflow_runtime import StrategyStudioWorkflowEngine

ROOT = Path(__file__).parents[1] / "src/strategy_spec_service"
pkg = types.ModuleType("servicefixture")
pkg.__path__ = [str(ROOT)]
sys.modules["servicefixture"] = pkg
for name in ("feature_checkpoint_state", "runtime_compute", "signal_recovery"):
    spec = importlib.util.spec_from_file_location(
        "servicefixture." + name, ROOT / (name + ".py")
    )
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
volume = types.ModuleType("servicefixture.volume_profile_inputs")
volume.inspect_inputs = lambda *a: None
volume.inspect_failed_inputs = lambda *a: None
sys.modules[volume.__name__] = volume
tree = ast.parse((ROOT / "service.py").read_text())
cls = next(
    n
    for n in tree.body
    if isinstance(n, ast.ClassDef) and n.name == "StrategySpecService"
)
method = next(
    n
    for n in cls.body
    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_emit_runtime_signal_flow"
)
mod = ast.fix_missing_locations(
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
    "__name__": "servicefixture.service",
    "__package__": "servicefixture",
    "StrategyStudioWorkflowEngine": StrategyStudioWorkflowEngine,
    "Mapping": Mapping,
    "asyncio": asyncio,
    "uuid": uuid,
    "datetime": datetime,
    "timezone": timezone,
    "time_module": time,
    "LOGGER": logging.getLogger("fixture"),
}
exec(compile(mod, str(ROOT / "service.py"), "exec"), ns)


class Repo(StorageRepo):
    def __init__(self):
        super().__init__()
        self.record_event = AsyncMock()
        self.runtime_event_exists = AsyncMock(return_value=False)

    async def get_deployment(self, *a):
        return {
            "deployment_id": 1,
            "package_id": 1,
            "version_id": self.data["version_id"],
            "run_id": self.data["run_id"],
            "status": self.data["status"],
            "runtime_state": copy.deepcopy(self.data["runtime_state_json"]),
        }


class Service(ns["Base"]):
    def __init__(self, repo, data):
        self.repository = repo
        self.data = data
        self._market_data_client = None
        self._orders_client = types.SimpleNamespace(submit_order_intent=AsyncMock())

    def _has_strategy_spec_document(self, b):
        return False

    def _build_workflow_definition(self, *a):
        return workflow()

    def _string_or_none(self, x):
        return x or None

    async def _build_runtime_signal_state(self, d):
        return {"signals": []}

    async def _resolve_strategy_runtime_contract_identity(self, **k):
        return {}

    def _contract_identity_token(self, x):
        return None

    def _is_index_future_symbol(self, s):
        return False

    def _parse_utc_datetime(self, x):
        return datetime.fromisoformat(x)

    async def _build_workflow_runtime_inputs(self, **k):
        return {"source": self.data}

    def _workflow_market_input_issues(self, **k):
        return []

    async def _record_workflow_runtime_events(self, **k):
        pass

    def _runtime_trigger_payload(self, t):
        return t

    def _extract_runtime_signal_list(self, x):
        return []

    async def _clear_runtime_blocking_error(self, d):
        return d

    async def _clear_volume_profile_input_wait(self, d):
        return d

    async def _record_processed_workflow_bars(self, d, **k):
        return d

    async def _record_paper_runtime_parity_cycle(self, **k):
        pass


async def execute(service):
    trigger = {
        "subscriptionId": "TEST|bar_5m",
        "timestamp": variables(service.data)["eventTimestamp"],
    }
    return await service._emit_runtime_signal_flow(
        deployment=await service.repository.get_deployment(1),
        bundle=types.SimpleNamespace(manifest=None),
        trigger=trigger,
    )


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_service_commits_pending_then_done_without_order(self):
        r = Repo()
        s = Service(r, rows()[:500])
        await execute(s)
        saved = (await r.get_deployment(1))["runtime_state"]
        self.assertEqual(saved["featureCheckpointState"]["phase"], "done")
        self.assertEqual(saved["featureCheckpointState"]["revision"], 2)
        self.assertIn("TEST|bar_5m", saved["lastSucceededBarTimestamps"])
        s._orders_client.submit_order_intent.assert_not_awaited()

    async def test_crash_after_pending_restores_exact_result_not_kernel(self):
        r = Repo()
        s = Service(r, rows()[:500])
        r.record_event.side_effect = RuntimeError("crash after computed snapshot")
        with self.assertRaisesRegex(RuntimeError, "crash after"):
            await execute(s)
        saved = (await r.get_deployment(1))["runtime_state"]
        self.assertEqual(saved["featureCheckpointState"]["phase"], "pending")
        self.assertNotIn("lastSucceededBarTimestamps", saved)
        r.record_event.side_effect = None
        s._build_workflow_runtime_inputs = AsyncMock(
            side_effect=AssertionError("old cache unavailable")
        )
        with patch.object(
            sys.modules["servicefixture.runtime_compute"],
            "run_prepared_workflow",
            side_effect=AssertionError("must not recompute"),
        ):
            await execute(s)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "done",
        )

    async def test_lost_commit_response_is_read_back_without_recompute(self):
        r = Repo()
        r.fail_after_commit = True
        s = Service(r, rows()[:500])
        await execute(s)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "done",
        )


if __name__ == "__main__":
    unittest.main()
