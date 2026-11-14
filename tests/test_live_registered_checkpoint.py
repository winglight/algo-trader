import asyncio
import copy
import importlib.util
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from ati_shared_sdk.common.workflow_runtime import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEngine,
)

ROOT = Path(__file__).parents[1] / "src/strategy_spec_service"


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


owner = module("feature_checkpoint_state")
live = module("runtime_compute")


def rows():
    return [
        dict(
            symbol="TEST",
            timeframe="5m",
            timestamp=(
                datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=5 * i)
            ).isoformat(),
            open=100.0,
            high=102.0 if i == 500 else 100.0,
            low=100.0,
            close=100.0,
            volume=1.0,
            atr=1.0,
            is_closed=True,
            levelEvents=[
                dict(level=101.0, side=1, sourceClass=3, originBarIndex=0, kind="prior")
            ]
            if i == 0
            else [],
        )
        for i in range(501)
    ]


def workflow():
    raw = {
        "workflowId": "surface-parity",
        "name": "pool parity",
        "entryWorkflow": False,
        "executionProfile": {"symbol": "TEST", "timeframe": "5m", "mode": "live"},
        "runtimeSpecs": {"riskSpec": {"enabled": True}, "eeSpec": {"enabled": True}},
        "nodes": [
            {
                "nodeId": "source",
                "title": "bars",
                "type": "source.market_bars",
                "config": {"symbol": "TEST", "timeframe": "5m", "lookbackBars": 500},
            },
            {
                "nodeId": "frame",
                "title": "frame",
                "type": "feature.indicator_pack",
                "config": {"version": "indicator_pack.v3", "computations": []},
            },
            {
                "nodeId": "pool",
                "title": "pool",
                "type": "feature.state_machine",
                "config": {
                    "version": "feature_state_machine.registered.v1",
                    "programRef": {
                        "name": "liquidity_level_lifecycle",
                        "version": "1.0.0",
                    },
                    "parameters": {},
                },
            },
        ],
        "edges": [
            {
                "fromNodeId": "source",
                "toNodeId": "frame",
                "fromPath": "$.data.bars",
                "toInputKey": "bars",
            },
            {
                "fromNodeId": "frame",
                "toNodeId": "pool",
                "fromPath": "$",
                "toInputKey": "features",
            },
        ],
        "outputNodeId": "pool",
        "outputContract": {"type": "feature_set", "publishable": False},
        "runtimeSemanticsSpec": {"statefulFeatureRuntime": {}},
    }
    fixture = {
        "nodeId": "fixture",
        "title": "synthetic event producer only",
        "type": "feature.state_machine",
        "config": {
            "version": "feature_state_machine.v1",
            "partitionBy": ["symbol", "timeframe"],
            "orderBy": "timestamp",
            "evaluation": {
                "trigger": "bar_close",
                "transitionPolicy": "first_match",
                "assignments": "simultaneous",
                "nullConditionPolicy": "false",
            },
            "parameters": {},
            "windows": {},
            "machines": [
                {
                    "id": "fixture",
                    "initialState": "FLAT",
                    "variables": {},
                    "transitions": [],
                }
            ],
            "exports": {
                "atr": "1.0",
                "levelEvents": "[{'level':101.0,'side':1,'sourceClass':3,'originBarIndex':0,'kind':'prior'}] if barIndex == 0 and timestamp == '2020-01-01T00:00:00Z' else []",
            },
        },
    }
    raw["nodes"].insert(2, fixture)
    raw["edges"][1]["toNodeId"] = "fixture"
    raw["edges"].append(
        {
            "fromNodeId": "fixture",
            "toNodeId": "pool",
            "fromPath": "$",
            "toInputKey": "features",
        }
    )
    return StrategyStudioWorkflowDefinition.model_validate(raw)


def variables(data):
    return {
        "runtimeMode": "realtime",
        "symbol": "TEST",
        "timeframe": "5m",
        "eventTimestamp": (
            datetime.fromisoformat(data[-1]["timestamp"]) + timedelta(minutes=5)
        ).isoformat(),
    }


def deployment():
    return {
        "deployment_id": 1,
        "version_id": 7,
        "run_id": "r",
        "status": "running",
        "runtime_state": {},
    }


async def evaluate(w, d, data):
    v = variables(data)
    trigger = {"subscriptionId": "TEST|bar_5m", "timestamp": v["eventTimestamp"]}
    e = owner.FeatureEvaluation(w, d, {"source": data}, v, trigger)
    result = e.restored_result()
    if result is None:
        result = await live.run_prepared_workflow(
            StrategyStudioWorkflowEngine(),
            w,
            inputs={"source": data},
            variables=e.variables(v),
            lock=asyncio.Lock(),
            computation_replay_states=e.states["computations"],
            trusted_internal_replay=True,
        )
    return e, result


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_real_wrapper_rolling_checkpoint_matches_full_history(self):
        w = workflow()
        data = rows()
        d = deployment()
        full = await StrategyStudioWorkflowEngine().run(
            w, inputs={"source": data}, variables={"runtimeMode": "backtest"}
        )
        e, a = await evaluate(w, d, data[:500])
        self.assertEqual(a.status, "completed", a.error)
        cp = e.proposal(a)
        cp["phase"] = "done"
        cp.pop("result")
        d["runtime_state"]["featureCheckpointState"] = cp
        restarted = copy.deepcopy(d)
        e, b = await evaluate(w, restarted, data[1:])
        self.assertEqual(b.status, "completed", b.error)
        self.assertEqual(b.output["data"]["latest"], full.output["data"]["latest"])
        self.assertEqual(
            b.output["artifacts"]["stateMachineCheckpoints"],
            full.output["artifacts"]["stateMachineCheckpoints"],
        )
        self.assertTrue(b.output["data"]["latest"]["liquidityRawBuySideSweep"])

    async def test_pending_restart_returns_original_result_without_advancing_kernel(
        self,
    ):
        w = workflow()
        data = rows()[:500]
        d = deployment()
        e, a = await evaluate(w, d, data)
        self.assertEqual(a.status, "completed", a.error)
        cp = e.proposal(a)
        d["runtime_state"]["featureCheckpointState"] = cp
        restarted = owner.FeatureEvaluation(
            w, copy.deepcopy(d), {"source": data}, variables(data), cp["trigger"]
        )
        b = restarted.restored_result()
        self.assertEqual(a.model_dump(mode="json"), b.model_dump(mode="json"))

    async def test_revised_overlap_rejected_without_changing_durable_state(self):
        w = workflow()
        data = rows()
        d = deployment()
        e, a = await evaluate(w, d, data[:500])
        cp = e.proposal(a)
        cp["phase"] = "done"
        cp.pop("result")
        d["runtime_state"]["featureCheckpointState"] = cp
        before = copy.deepcopy(d)
        revised = copy.deepcopy(data[1:])
        revised[0]["close"] = 123.0
        with self.assertRaisesRegex(ValueError, "revision_requires_replay"):
            await evaluate(w, d, revised)
        self.assertEqual(d, before)


if __name__ == "__main__":
    unittest.main()
