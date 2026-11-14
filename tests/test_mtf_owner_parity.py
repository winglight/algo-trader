"""Actual live wrapper and registered multi-timeframe graph; synthetic calendar IDs."""

import asyncio
import copy
import json
import sys
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from mtf_graph_fixture import executable_source_graph
from mtf_rows_fixture import raw_inputs
from test_live_registered_checkpoint import owner, live, deployment, variables
from ati_shared_sdk.common.workflow_runtime import StrategyStudioWorkflowEngine


def fixture():
    rows = raw_inputs(600)
    for row in rows:
        for key in ("higherTimeframeDirection", "atr", "volumeAverage", "ema200"):
            row.pop(key)
    daily = []
    start = datetime(2019, 10, 20, tzinfo=timezone.utc)
    for i in range(77):
        t = start + timedelta(days=i)
        c = 100 + i * 0.5
        daily.append(
            dict(
                symbol="TEST",
                timeframe="1d",
                start=t.isoformat(),
                end=(t + timedelta(days=1)).isoformat(),
                timestamp=(t + timedelta(days=1)).isoformat(),
                open=c - 0.2,
                high=c + 1,
                low=c - 1,
                close=c,
                volume=1000.0,
                is_closed=True,
            )
        )
    w = executable_source_graph()
    for n in w.nodes:
        if n.node_id == "bars":
            n.config["lookbackBars"] = 300
        if n.node_id == "daily_bars":
            n.config["lookbackBars"] = 74
    return w, rows, daily


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_real_mtf_wrapper_incremental_restart_matches_history(self):
        w, rows, daily = fixture()
        d = deployment()
        observed = []
        expected = await StrategyStudioWorkflowEngine().run(
            w,
            inputs={"bars": {"bars": rows}, "daily_bars": {"bars": daily}},
            variables={"runtimeMode": "backtest"},
        )
        self.assertEqual(expected.status, "completed", expected.error)
        for end in [300, 373, 446, 519, 592, 600]:
            window = rows[max(0, end - 300) : end]
            v = variables(window)
            closed_daily = [
                r
                for r in daily
                if datetime.fromisoformat(r["end"])
                <= datetime.fromisoformat(v["eventTimestamp"])
            ]
            data = {"bars": {"bars": window}, "daily_bars": {"bars": closed_daily}}
            e = owner.FeatureEvaluation(
                w, d, data, v, {"timestamp": v["eventTimestamp"]}
            )
            result = await live.run_prepared_workflow(
                StrategyStudioWorkflowEngine(),
                w,
                inputs=data,
                variables=e.variables(v),
                lock=asyncio.Lock(),
                computation_replay_states=e.states["computations"],
                trusted_internal_replay=True,
            )
            self.assertEqual(
                result.status,
                "completed",
                (
                    end,
                    result.error,
                    [(n.node_id, n.error) for n in result.node_runs if n.error],
                ),
            )
            self.assertEqual(e.states["computations"]["boundary"]["owner"][1], "5m")
            self.assertEqual(e.states["computations"]["daily_ema"]["owner"][1], "1d")
            observed.extend(
                r
                for r in result.output["data"]["featureRows"]
                if not observed or r["timestamp"] > observed[-1]["timestamp"]
            )
            cp = e.proposal(result)
            cp["phase"] = "done"
            cp.pop("result")
            cp.pop("inputs")
            d["runtime_state"]["featureCheckpointState"] = json.loads(json.dumps(cp))
            if end == 300:
                before = copy.deepcopy(d)
                repeated = owner.FeatureEvaluation(
                    w, d, data, v, {"timestamp": v["eventTimestamp"]}
                )
                prior_repeat = copy.deepcopy(repeated.states)
                duplicate = await live.run_prepared_workflow(
                    StrategyStudioWorkflowEngine(),
                    w,
                    inputs=data,
                    variables=repeated.variables(v),
                    lock=asyncio.Lock(),
                    computation_replay_states=repeated.states["computations"],
                    trusted_internal_replay=True,
                )
                self.assertEqual(duplicate.status, "completed", duplicate.error)
                self.assertEqual(
                    duplicate.output["data"]["latest"], result.output["data"]["latest"]
                )
                self.assertEqual(repeated.states, prior_repeat)
                revised = copy.deepcopy(data)
                revised["bars"]["bars"][-1]["close"] += 1
                with self.assertRaisesRegex(ValueError, "revision_requires_replay"):
                    owner.FeatureEvaluation(
                        w, d, revised, v, {"timestamp": v["eventTimestamp"]}
                    )
                self.assertEqual(d, before)
                invalid_rows = copy.deepcopy(rows[1:301])
                invalid_rows[-1].pop("syntheticWeekIdentity")
                invalid_data = {
                    "bars": {"bars": invalid_rows},
                    "daily_bars": {"bars": closed_daily},
                }
                bad_v = variables(invalid_rows)
                bad = owner.FeatureEvaluation(
                    w, d, invalid_data, bad_v, {"timestamp": bad_v["eventTimestamp"]}
                )
                prior_states = copy.deepcopy(bad.states)
                failed = await live.run_prepared_workflow(
                    StrategyStudioWorkflowEngine(),
                    w,
                    inputs=invalid_data,
                    variables=bad.variables(bad_v),
                    lock=asyncio.Lock(),
                    computation_replay_states=bad.states["computations"],
                    trusted_internal_replay=True,
                )
                self.assertEqual(failed.status, "failed")
                self.assertEqual(d, before)
                self.assertEqual(bad.states, prior_states)
        self.assertEqual(len(observed), len(rows))
        self.assertEqual(observed, expected.output["data"]["featureRows"])


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_service_mtf_computation_and_restart(self):
        from test_service_feature_recovery import Service, Repo, execute

        class MtfService(Service):
            def _build_workflow_definition(self, *a):
                return w

            async def _build_workflow_runtime_inputs(self, **k):
                return self.bound_inputs

            async def _record_workflow_runtime_events(self, **k):
                self.runs = k["workflow_node_runs"]

        w, rows, daily = fixture()
        repo = Repo()
        all_actual = []
        expected = await StrategyStudioWorkflowEngine().run(
            w,
            inputs={"bars": {"bars": rows}, "daily_bars": {"bars": daily}},
            variables={"runtimeMode": "backtest"},
        )
        self.assertEqual(expected.status, "completed", expected.error)
        for end in [300, 373, 446, 519, 592, 600]:
            window = rows[max(0, end - 300) : end]
            s = MtfService(repo, window)
            s.bound_inputs = {
                "bars": {"bars": window},
                "daily_bars": {
                    "bars": [
                        r
                        for r in daily
                        if r["end"] <= variables(window)["eventTimestamp"]
                    ]
                },
            }
            await execute(s)
            cp = (await repo.get_deployment(1))["runtime_state"].get(
                "featureCheckpointState"
            )
            self.assertIsNotNone(cp, [(n.node_id, n.error) for n in s.runs if n.error])
            self.assertEqual(cp["phase"], "done")
            self.assertTrue(
                all(n.status == "completed" for n in s.runs),
                [(n.node_id, n.error) for n in s.runs if n.error],
            )
            target = next(n for n in s.runs if n.node_id == "targets")
            all_actual.extend(
                r
                for r in target.output["data"]["featureRows"]
                if not all_actual or r["timestamp"] > all_actual[-1]["timestamp"]
            )
            # Simulate process state loss, retain only durable JSON state.
            repo.data["runtime_state_json"] = json.loads(
                json.dumps(repo.data["runtime_state_json"])
            )
            s._orders_client.submit_order_intent.assert_not_awaited()
        self.assertEqual(all_actual, expected.output["data"]["featureRows"])
