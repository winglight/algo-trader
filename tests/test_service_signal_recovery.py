"""Service control-flow recovery tests. Every external trading dependency is a fake."""

import ast
import copy
import hashlib
import json
import types
import unittest
from unittest.mock import AsyncMock

from ati_shared_sdk.common.orders_api import OrderServiceResponseError
from test_service_feature_recovery import Repo, Service, execute, ns, rows, cls


class Model:
    def __init__(self, **kw):
        self.kw = kw

    def model_dump(self, **kw):
        return dict(self.kw)


ns.update(
    hashlib=hashlib,
    json=json,
    TradeSignal=Model,
    OrderIntent=Model,
    OrderEvaluationRequest=Model,
    OrderServiceError=RuntimeError,
    OrderServiceResponseError=OrderServiceResponseError,
)


class EventRepo(Repo):
    def __init__(self):
        super().__init__()
        self.events = []
        self.crash_generated = False
        self.record_event = self.record
        self.runtime_event_exists = self.exists
        self.group = {
            "position_group_id": 1,
            "deployment_id": 1,
            "status": "pending",
            "net_quantity": 0,
            "metadata": {},
        }
        self.update_position_group_snapshot = AsyncMock(side_effect=self.update_group)
        self.list_position_groups = AsyncMock(
            side_effect=lambda **k: [copy.deepcopy(self.group)]
        )

    async def update_group(self, group_id, **kw):
        for key in ("entry_order_id", "exit_order_id"):
            if kw.get(key) is None:
                kw.pop(key, None)  # repository SQL COALESCE semantics
        self.group.update(copy.deepcopy(kw))
        return copy.deepcopy(self.group)

    async def record(self, **kw):
        self.events.append(copy.deepcopy(kw))
        if self.crash_generated and kw["event_name"] == "signal.generated":
            self.crash_generated = False
            raise RuntimeError("crash after generated")

    async def exists(self, **kw):
        return any(all(e.get(k) == v for k, v in kw.items()) for e in self.events)

    async def get_deployment(self, *a):
        d = await super().get_deployment(*a)
        d["package_key"] = "fixture"
        return d


m = next(
    n
    for n in cls.body
    if isinstance(n, ast.AsyncFunctionDef)
    and n.name == "_reconcile_position_group_order_fill"
)
mod = ast.fix_missing_locations(
    ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations")], level=0
            ),
            m,
        ],
        type_ignores=[],
    )
)
exec(compile(mod, "real_reconcile", "exec"), ns)


class DispatchService(Service):
    _reconcile_position_group_order_fill = ns["_reconcile_position_group_order_fill"]

    def _coerce_float(self, x):
        return float(x) if x is not None else None

    async def _record_entry_cooldown_state(self, d, **kw):
        self.cooldowns.append(kw)
        self.repository.data["runtime_state_json"].setdefault("entryCooldowns", {})[
            kw["symbol"]
        ] = {"startedAt": kw["started_at"].isoformat()}
        return await self.repository.get_deployment(1)

    def __init__(self, r, data):
        super().__init__(r, data)
        self.cooldowns = []
        self._risk_client = types.SimpleNamespace(
            evaluate_order=AsyncMock(
                return_value=types.SimpleNamespace(
                    permitted=False, reason="current risk refusal", events=[]
                )
            )
        )
        self._orders_client = types.SimpleNamespace(
            submit_order_intent=AsyncMock(side_effect=RuntimeError("unknown send")),
            list_orders=AsyncMock(return_value={"items": []}),
        )

    def _extract_runtime_signal_list(self, x):
        return [
            {
                "symbol": "TEST",
                "action": "BUY",
                "timestamp": self.data[-1]["timestamp"],
                "reason": "fixture",
                "entryPrice": 100.0,
            }
        ]

    def _resolve_workflow_risk_atr(self, *a):
        return 1.0

    def _resolve_signal_node_id(self, *a):
        return "signal"

    async def _route_runtime_signals_to_risk(self, **k):
        return k["signals"]

    def _normalize_signal_action(self, x):
        return x

    def _resolve_runtime_contract_identity(self, **k):
        return {}

    def _resolve_runtime_quantity(self, *a):
        return 1.0

    def _normalize_order_type(self, *a):
        return "market"

    def _resolve_entry_cooldown_seconds(self, *a):
        return 0

    def _resolve_signal_price(self, s, *keys):
        return next((s[k] for k in keys if k in s), None)

    async def _ensure_position_group(self, *a, **k):
        return {"position_group_id": 1, "metadata": {}}

    def _resolve_runtime_v2_order_identity(self, *a, **k):
        return None

    def _coerce_positive_float(self, x, default):
        return x or default

    def _resolve_pretrade_risk_distance(self, *a):
        return 1.0

    def _resolve_daily_trade_limit_rule(self, *a):
        return None

    async def _evaluate_daily_trade_limit(self, **k):
        return None

    async def _evaluate_max_completed_trades(self, **k):
        return None

    def _coerce_int(self, x):
        return int(x) if x is not None else None

    async def _publish_order_submission_alert(self, **k):
        pass


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_generated_crash_reenters_current_risk_not_order(self):
        r = EventRepo()
        r.crash_generated = True
        s = DispatchService(r, rows()[:500])
        with self.assertRaisesRegex(RuntimeError, "crash after generated"):
            await execute(s)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "pending",
        )
        await execute(s)
        s._risk_client.evaluate_order.assert_awaited_once()
        s._orders_client.submit_order_intent.assert_not_awaited()
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "done",
        )

    async def test_unknown_send_queries_and_never_blindly_reposts(self):
        r = EventRepo()
        s = DispatchService(r, rows()[:500])
        s._risk_client.evaluate_order.return_value = types.SimpleNamespace(
            permitted=True, reason="synthetic", events=[]
        )
        with self.assertRaisesRegex(RuntimeError, "submission_unknown"):
            await execute(s)
        self.assertEqual(s._orders_client.submit_order_intent.await_count, 1)
        with self.assertRaisesRegex(RuntimeError, "submission_unknown"):
            await execute(s)
        self.assertEqual(s._orders_client.submit_order_intent.await_count, 1)
        params = s._orders_client.list_orders.await_args.args[0]
        intent = params["command_id"]
        s._orders_client.list_orders.return_value = {"items": [{"command_id": intent}]}
        with self.assertRaisesRegex(RuntimeError, "local effects receipt incomplete"):
            await execute(s)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "pending",
        )
        receipt = {
            "command_id": intent,
            "id": 12,
            "symbol": "TEST",
            "status": "filled",
            "filled_quantity": 1,
            "created_at": "2020-01-01T00:00:00Z",
        }
        s._orders_client.list_orders.return_value = {"items": [receipt]}
        await execute(s)
        self.assertEqual(s._orders_client.submit_order_intent.await_count, 1)
        self.assertEqual(r.group["net_quantity"], 1)
        self.assertEqual(r.group["entry_order_id"], 12)
        self.assertEqual(r.group["metadata"]["entrySide"], "long")
        self.assertEqual(r.group["metadata"]["reconciledOrderFills"], {"12": 1.0})
        self.assertEqual(len(s.cooldowns), 1)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "done",
        )

    async def test_recovery_crash_after_projection_does_not_double_quantity(self):
        r = EventRepo()
        s = DispatchService(r, rows()[:500])
        s._risk_client.evaluate_order.return_value = types.SimpleNamespace(
            permitted=True, reason="fixture", events=[]
        )
        with self.assertRaisesRegex(RuntimeError, "submission_unknown"):
            await execute(s)
        with self.assertRaisesRegex(RuntimeError, "submission_unknown"):
            await execute(s)
        intent = s._orders_client.list_orders.await_args.args[0]["command_id"]
        s._orders_client.list_orders.return_value = {
            "items": [
                {
                    "command_id": intent,
                    "id": 12,
                    "symbol": "TEST",
                    "status": "filled",
                    "filled_quantity": 1,
                    "created_at": "2020-01-01T00:00:00Z",
                }
            ]
        }

        async def fail_before_receipt(**kw):
            if kw["event_name"] == "signal.effects_applied":
                raise RuntimeError("crash after local projection")
            await r.record(**kw)

        r.record_event = fail_before_receipt
        with self.assertRaisesRegex(RuntimeError, "crash after local projection"):
            await execute(s)
        self.assertEqual(r.group["net_quantity"], 1)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "pending",
        )
        r.record_event = r.record
        await execute(s)
        self.assertEqual(r.group["net_quantity"], 1)
        self.assertEqual(s._orders_client.submit_order_intent.await_count, 1)
        self.assertEqual(len(s.cooldowns), 1)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "done",
        )

    async def test_normal_submit_crash_after_group_before_receipt_recovers_without_double_fill(
        self,
    ):
        r = EventRepo()
        s = DispatchService(r, rows()[:500])
        s._risk_client.evaluate_order.return_value = types.SimpleNamespace(
            permitted=True, reason="fixture", events=[]
        )
        order = types.SimpleNamespace(
            id=12,
            status="filled",
            filled_quantity=1.0,
            realized_pnl=0.0,
            unrealized_pnl=0.0,
        )
        s._orders_client.submit_order_intent.side_effect = None
        s._orders_client.submit_order_intent.return_value = types.SimpleNamespace(
            order=order
        )

        async def fail_before_receipt(**kw):
            if kw["event_name"] == "signal.effects_applied":
                raise RuntimeError("normal crash after group")
            await r.record(**kw)

        r.record_event = fail_before_receipt
        with self.assertRaisesRegex(RuntimeError, "normal crash after group"):
            await execute(s)
        self.assertEqual(r.group["net_quantity"], 1.0)
        self.assertEqual(r.group["metadata"]["reconciledOrderFills"], {"12": 1.0})
        intent = next(
            e["trace_id"]
            for e in r.events
            if e["event_name"] == "order.intent.submitted"
        )
        s._orders_client.list_orders.return_value = {
            "items": [
                {
                    "command_id": intent,
                    "id": 12,
                    "symbol": "TEST",
                    "status": "filled",
                    "filled_quantity": 1,
                    "created_at": "2020-01-01T00:00:00Z",
                }
            ]
        }
        r.record_event = r.record
        await execute(s)
        self.assertEqual(r.group["net_quantity"], 1.0)
        self.assertEqual(r.group["entry_order_id"], 12)
        self.assertEqual(len(s.cooldowns), 1)
        self.assertEqual(s._orders_client.submit_order_intent.await_count, 1)
        self.assertEqual(
            (await r.get_deployment(1))["runtime_state"]["featureCheckpointState"][
                "phase"
            ],
            "done",
        )

    async def test_exit_recovery_normalizes_kind_without_entry_effects(self):
        from servicefixture.signal_recovery import reconcile_recorded_signal

        r = EventRepo()
        s = DispatchService(r, rows()[:500])
        r.group.update(status="open", net_quantity=2.0, entry_order_id=5)
        receipt = {
            "command_id": "exit-intent",
            "id": 12,
            "symbol": "TEST",
            "status": "filled",
            "filled_quantity": 1,
            "created_at": "2020-01-01T00:00:00Z",
        }
        result = await reconcile_recorded_signal(
            s,
            receipt,
            deployment=await r.get_deployment(1),
            group=r.group,
            signal={
                "symbol": "TEST",
                "intentType": " EXIT ",
                "positionEffect": " CLOSE ",
            },
            intent_id="exit-intent",
            signal_id="exit-signal",
            signal_node_id="signal",
            side="SELL",
            cooldown_seconds=60,
        )
        self.assertIsNotNone(result)
        self.assertEqual(r.group["net_quantity"], 1.0)
        self.assertEqual(r.group["entry_order_id"], 5)
        self.assertEqual(r.group["exit_order_id"], 12)
        self.assertEqual(s.cooldowns, [])
        s._orders_client.submit_order_intent.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
