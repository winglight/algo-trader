"""Owned ASGI endpoint and serialized receipt tests with SQLite/fake sources."""
from contextlib import asynccontextmanager
from datetime import timedelta
import json
import sqlite3
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException

from src.strategy_spec_service import copilot_conditional as api
from src.strategy_spec_service import copilot_plans as legacy

NOW = api.datetime(2026, 11, 23, 14, 31, tzinfo=api.UTC)
PATH = "/spec/copilot/plans/" + "1" * 32 + "/long/conditional"
OWNER = {"owner": "owner"}


class Repository:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("JSON_UNQUOTE", 1, lambda value: value)
        self.db.execute("""CREATE TABLE strategy_copilot_plan_executions (
            operation_id TEXT PRIMARY KEY, owner TEXT, turn_id TEXT, plan_id TEXT,
            request_hash TEXT, request_json TEXT, armed_at REAL, expires_at REAL,
            deployment_id INT, state TEXT, receipt_json TEXT, created_at REAL)""")
        self.locks = set()

    @asynccontextmanager
    async def session_factory(self):
        yield self

    async def _consume(self, value, *, many):
        return value

    async def execute(self, sql, args=()):
        if sql == api.SCHEMA:
            return
        if sql.startswith("SELECT GET_LOCK"):
            free = args[0] not in self.locks
            if free:
                self.locks.add(args[0])
            return [{"acquired": int(free)}]
        if sql.startswith("SELECT RELEASE_LOCK"):
            self.locks.remove(args[0])
            return
        return self.db.execute(sql, args)

    async def fetch_one(self, sql, args=()):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row is not None else None

    async def fetch_all(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args).fetchall()]


def confirmed(minutes, low=25885, high=25900, close=25893, **changes):
    end = NOW.replace(minute=minutes)
    return {
        "schemaVersion": "market.confirmed-close.v1", "isClosed": True, "timeframe": "5m",
        "symbol": "MNQ", "contractId": 42, "localSymbol": "MNQZ6", "subscriptionId": "MNQ|bar_5m",
        "start": (end - timedelta(minutes=5)).isoformat(), "end": end.isoformat(),
        "low": low, "high": high, "close": close, **changes,
    }


class ConditionalApiTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.repo = Repository()
        self.addCleanup(self.repo.db.close)
        self.now = NOW
        self.owner = OWNER
        self.user = SimpleNamespace(username="owner_user", roles=("admin",))
        self.market = SimpleNamespace(list_subscriptions=AsyncMock(return_value=[
            {"symbol": "MNQ", "subscription_id": "MNQ|bar_5m", "sec_type": "FUT",
             "timeframe": "bar_5m", "enable_bars": True,
             "symbol_metadata": {"contractId": 42, "localSymbol": "MNQZ6"},
             "confirmed_conditional_close": {
                 "schemaVersion": "market.confirmed-close-source.v1", "contractId": 42,
                 "subscriptionId": "MNQ|bar_5m", "localSymbol": "MNQZ6", "timeframe": "5m",
                 "whatToShow": "TRADES",
             }}
        ]))
        self.orders = AsyncMock()
        self.risk = AsyncMock()
        self.publish = AsyncMock()
        self.service = SimpleNamespace(
            repository=self.repo, _ensure_market_data_client=AsyncMock(return_value=self.market),
            _orders_client=self.orders, _risk_client=self.risk,
            _event_publisher=SimpleNamespace(publish=self.publish),
        )
        self.app = FastAPI()
        self.app.include_router(api.router)
        self.app.state.strategy_spec_service = self.service
        self.app.state.copilot_conditional_listener_ready = SimpleNamespace(is_set=lambda: True)
        self.app.state.copilot_plan_authority = SimpleNamespace(authorize=AsyncMock(side_effect=lambda *a, **k: self.owner))
        self.app.dependency_overrides[api.get_current_user] = lambda: self.user
        self.body = {"quantity": 1, "targetIndex": 0, "expiresAt": (NOW + timedelta(minutes=40)).timestamp()}

        self.evidence = {"trigger": "close_break_retest", "timeframe": "5m", "symbol": "MNQ",
                         "side": "buy", "entryPrice": "25886.75", "stopLossPrice": "25859.75",
                         "takeProfitPrices": ["25953.25"]}
        self.provenance = {"contextHash": "original-context"}

        async def owned(repository, owner, turn_id, plan_id):
            if owner != OWNER["owner"]:
                raise HTTPException(404)
            return self.evidence, self.provenance

        for target, name, value in [(api, "owned_plan", owned), (legacy, "owned_plan", owned),
                                    (api, "_now", lambda: self.now)]:
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        preview = (await self.client.get(PATH)).json()
        self.body["previewBinding"] = preview["previewBinding"]

    def direct(self, *, turn="1"):
        return {"turnId": turn * 32, "planId": "long", "executionMode": "direct",
                **{key: value for key, value in self.body.items() if key != "previewBinding"}}

    async def test_post_only_arms_and_direct_endpoint_never_sends_conditioned_trade(self):
        preview = (await self.client.get(PATH)).json()
        self.assertEqual(preview["status"], "not_started")
        self.assertIs(preview["canArm"], True)
        self.assertEqual(preview["conditionalPlan"]["illustrativeGrossBoundary"], "25890.75")
        self.assertIsNone(preview["conditionalPlan"]["entryPriceBoundary"])
        arm = await self.client.post(PATH, json=self.body)
        self.assertEqual(arm.status_code, 200)
        receipt = arm.json()
        self.assertEqual((receipt["status"], receipt["revision"]), ("waiting_breakout", 1))
        self.assertFalse(receipt["brokerSubmitted"])
        self.assertNotIn("_username", receipt)
        self.assertEqual((await self.client.post(PATH, json=self.body)).json(), receipt)
        self.assertEqual((await self.client.post(PATH, json={**self.body, "quantity": 2})).status_code, 409)
        self.publish.assert_awaited_once()
        self.assertEqual(self.publish.await_args.args[1]["username"], "owner_user")

        direct = self.direct(turn="2")
        response = await self.client.post("/spec/copilot/plans/execute", json=direct)
        self.assertEqual(response.json()["detail"]["code"], "COPILOT_CONDITIONAL_ARM_REQUIRED")
        self.assertEqual(self.orders.mock_calls, [])
        self.assertEqual(self.risk.mock_calls, [])

    async def test_legacy_submitted_receipt_keeps_original_order_owner_and_no_new_submit(self):
        direct = self.direct()
        payload = legacy.ExecutePlan.model_validate(direct)
        operation = legacy.operation_id(OWNER["owner"], payload.turn_id, payload.plan_id)
        request = payload.model_dump()
        for key in ("entry_price", "stop_loss_price", "take_profit_prices", "first_take_profit_quantity", "ee_mode"):
            request.pop(key)
        import hashlib
        digest = hashlib.sha256(legacy.canonical(request).encode()).hexdigest()
        receipt = {"operationId": operation, "executionMode": "direct", "status": "submitted",
                   "order": {"id": 101}, "confirmedStopLossPrice": "25859.75"}
        self.repo.db.execute(
            "INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (operation, OWNER["owner"], payload.turn_id, payload.plan_id, digest, "{}",
             NOW.timestamp(), self.body["expiresAt"], None, "started", json.dumps(receipt), NOW.timestamp()),
        )
        self.orders.list_orders = AsyncMock(return_value=SimpleNamespace(items=[]))
        self.assertEqual((await self.client.post("/spec/copilot/plans/execute", json=direct)).json(), receipt)
        self.assertEqual((await self.client.get(PATH.removesuffix("/conditional"))).json()["order"]["id"], 101)
        self.assertEqual((await self.client.post(PATH, json=self.body)).json()["detail"]["code"],
                         "COPILOT_CONDITIONAL_HISTORICAL_ORDER")
        self.orders.submit_order_intent.assert_not_called()

    async def test_owner_and_native_input_required_then_distinct_bars_and_restart_watermark(self):
        self.owner = {"owner": "foreign"}
        self.assertEqual((await self.client.post(PATH, json=self.body)).status_code, 404)
        self.owner = OWNER
        receipt = (await self.client.post(PATH, json=self.body)).json()
        self.now = NOW.replace(minute=40, second=2)
        for event in (confirmed(40, isClosed=False), confirmed(40, contractId=123),
                      confirmed(40, subscriptionId="other|bar_5m")):
            await api.consume_confirmed_bar(self.service, event)
        await api.consume_confirmed_bar(self.service, confirmed(40), listener_since=self.now - timedelta(seconds=1))
        self.assertEqual((await self.client.get(PATH)).json(), receipt)
        await api.consume_confirmed_bar(self.service, confirmed(40), listener_since=NOW)
        first = (await self.client.get(PATH)).json()
        self.assertEqual(first["status"], "waiting_retest")
        await api.consume_confirmed_bar(self.service, confirmed(40))
        self.assertEqual((await self.client.get(PATH)).json(), first)
        self.now = NOW.replace(minute=45, second=2)
        await api.consume_confirmed_bar(self.service, confirmed(45))
        result = (await self.client.get(PATH)).json()
        self.assertEqual((result["status"], result["setupConfirmed"]), ("invalidated", True))
        self.assertFalse(result["brokerSubmitted"])
        self.assertEqual(self.orders.mock_calls, [])
        self.assertEqual(self.risk.mock_calls, [])

    async def test_reconnected_receiver_does_not_backfill_unseen_first_slot(self):
        arm = (await self.client.post(PATH, json=self.body)).json()
        self.assertEqual(arm["firstEligibleBarStart"], NOW.replace(minute=35).isoformat())
        self.now = NOW.replace(minute=40, second=3)
        listener = self.now
        await api.consume_confirmed_bar(self.service, confirmed(40), listener_since=listener)
        self.assertEqual((await self.client.get(PATH)).json()["status"], "waiting_breakout")
        self.now = NOW.replace(minute=45, second=3)
        await api.consume_confirmed_bar(self.service, confirmed(45), listener_since=listener)
        invalid = (await self.client.get(PATH)).json()
        self.assertEqual(invalid["reason"], "COPILOT_CONDITIONAL_BAR_GAP")
        self.assertFalse(invalid["brokerSubmitted"])
        self.assertEqual(self.orders.mock_calls, [])

    async def test_cancel_is_serialized_with_bar_and_cannot_rearm(self):
        receipt = (await self.client.post(PATH, json=self.body)).json()
        operation = receipt["operationId"]
        self.now = NOW.replace(minute=40, second=2)
        async with api.locked(self.repo, operation):
            await api.consume_confirmed_bar(self.service, confirmed(40))
            self.assertEqual((await self.client.delete(PATH)).status_code, 409)
        cancelled = (await self.client.delete(PATH)).json()
        self.assertEqual(cancelled["status"], "cancelled")
        await api.consume_confirmed_bar(self.service, confirmed(40))
        self.assertEqual((await self.client.post(PATH, json=self.body)).json(), cancelled)
        self.assertEqual(self.orders.mock_calls, [])

    async def test_status_requires_producer_capability_and_known_listener_unavailable_is_not_armable(self):
        original = self.market.list_subscriptions.return_value[0]
        proof = original["confirmed_conditional_close"]
        for data in (None, {**proof, "whatToShow": "MIDPOINT"}, {**proof, "subscriptionId": "mismatch"}):
            self.market.list_subscriptions.return_value = [{
                **original, "confirmed_conditional_close": data,
                "metadata": {"whatToShow": "TRADES"},
            }]
            response = await self.client.get(PATH)
            self.assertEqual(response.json()["detail"]["code"], "COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE")
            self.assertEqual((await self.client.post(PATH, json=self.body)).status_code, 409)
        self.market.list_subscriptions.return_value = [original]
        self.app.state.copilot_conditional_listener_ready = SimpleNamespace(is_set=lambda: False)
        blocked = (await self.client.get(PATH)).json()
        self.assertIs(blocked["canArm"], False)
        self.assertEqual(blocked["reason"], "COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE")
        self.assertEqual((await self.client.post(PATH, json=self.body)).status_code, 503)
        self.assertIsNone(await self.repo.fetch_one("SELECT operation_id FROM strategy_copilot_plan_executions"))

    async def test_stale_preview_refuses_source_rollover_and_changed_original_plan(self):
        original = dict(self.body)
        self.now = NOW + timedelta(minutes=1)
        refreshed = (await self.client.get(PATH)).json()
        self.assertEqual(refreshed["previewBinding"], original["previewBinding"])
        old_source = self.market.list_subscriptions.return_value[0]
        rolled = {**old_source, "subscription_id": "MNQH7|bar_5m", "confirmed_conditional_close": {
            **old_source["confirmed_conditional_close"], "subscriptionId": "MNQH7|bar_5m",
            "contractId": 77, "localSymbol": "MNQH7",
        }}
        self.market.list_subscriptions.return_value = [rolled]
        for changed in ("source", "target", "context"):
            if changed == "target":
                self.evidence["takeProfitPrices"] = ["25955.25"]
            if changed == "context":
                self.provenance["contextHash"] = "updated"
            response = await self.client.post(PATH, json=original)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"]["code"], "COPILOT_CONDITIONAL_PREVIEW_CHANGED")
            self.assertIsNone(await self.repo.fetch_one("SELECT operation_id FROM strategy_copilot_plan_executions"))
            self.publish.assert_not_awaited()
            fresh = (await self.client.get(PATH)).json()
            self.assertNotEqual(fresh["previewBinding"], original["previewBinding"])
            original = {**original, "previewBinding": fresh["previewBinding"]}
        response = await self.client.post(PATH, json=original)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["conditionalPlan"]["contract"]["id"], 77)
        self.assertEqual(response.json()["conditionalPlan"]["takeProfitPrice"], "25955.25")
        self.assertEqual(response.json()["previewBinding"], original["previewBinding"])
        self.assertEqual(self.orders.mock_calls, [])

    async def test_take_profit_selection_validates_separately_with_same_preview(self):
        self.evidence["takeProfitPrices"] = ["25953.25", "25990.75"]
        ready = (await self.client.get(PATH)).json()
        body = {**self.body, "previewBinding": ready["previewBinding"]}
        rejected = await self.client.post(PATH, json={**body, "targetIndex": 2})
        self.assertEqual(rejected.json()["detail"]["code"], "COPILOT_PLAN_TARGET_INVALID")
        approved = await self.client.post(PATH, json={**body, "targetIndex": 1})
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["conditionalPlan"]["takeProfitPrice"], "25990.75")
        self.assertFalse(approved.json()["brokerSubmitted"])

    async def test_source_receivers_are_keyset_paged_without_starving_later_plans(self):
        receipt = (await self.client.post(PATH, json=self.body)).json()
        row = await api.read_row(self.repo, receipt["operationId"])
        # More than two production page lengths. Synthetic DB entries only.
        for sequence in range(2 * api.SCAN_PAGE_SIZE + 1):
            key = f"{sequence:064x}"
            new = {**json.loads(row["receipt_json"]), "operationId": key}
            self.repo.db.execute(
                "INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, *[row[column] for column in (
                    "owner", "turn_id", "plan_id", "request_hash", "request_json", "armed_at",
                    "expires_at", "deployment_id", "state")], json.dumps(new), row["created_at"]),
            )
        self.now = NOW.replace(minute=40, second=2)
        await api.consume_confirmed_bar(self.service, confirmed(40))
        counts = await self.repo.fetch_one("""SELECT count(*) AS amount
            FROM strategy_copilot_plan_executions
            WHERE JSON_EXTRACT(receipt_json,'$.status')='waiting_retest'""")
        self.assertEqual(counts["amount"], 2 * api.SCAN_PAGE_SIZE + 2)
        self.assertEqual(self.orders.mock_calls, [])

    async def test_preview_fails_on_multiple_native_contracts_and_expiry_is_server_owned(self):
        rows = self.market.list_subscriptions.return_value
        self.market.list_subscriptions.return_value = [*rows, {
            **rows[0], "subscription_id": "SECOND|bar_5m",
            "confirmed_conditional_close": {
                **rows[0]["confirmed_conditional_close"], "subscriptionId": "SECOND|bar_5m",
                "contractId": 43, "localSymbol": "MNQH7",
            },
        }]
        self.assertEqual((await self.client.get(PATH)).status_code, 409)
        self.market.list_subscriptions.return_value = rows
        wrong = {**self.body, "account": "ibkr_live"}
        self.assertEqual((await self.client.post(PATH, json=wrong)).status_code, 422)
        too_soon = {**self.body, "expiresAt": (NOW + timedelta(minutes=3)).timestamp()}
        self.assertEqual((await self.client.post(PATH, json=too_soon)).json()["detail"]["code"],
                         "COPILOT_CONDITIONAL_EXPIRY_TOO_SOON")
        submitted = (await self.client.post(PATH, json=self.body)).json()
        self.now = api.datetime.fromtimestamp(submitted["expiresAt"] + 1, api.UTC)
        self.assertEqual((await self.client.get(PATH)).json()["status"], "expired")
        self.assertEqual(self.orders.mock_calls, [])
