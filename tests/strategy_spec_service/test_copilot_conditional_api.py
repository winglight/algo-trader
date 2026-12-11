"""Owned ASGI endpoint and serialized receipt tests with SQLite/fake sources."""
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException

from src.strategy_spec_service import copilot_conditional as api
from src.strategy_spec_service import copilot_plans as legacy
from src.strategy_spec_service.copilot_conditional_state import LiveTrade

NOW = api.datetime(2026, 11, 23, 14, 31, tzinfo=api.UTC)
PATH = "/spec/copilot/plans/" + "1" * 32 + "/long/conditional"
OWNER = {"owner": "owner"}
verify_arming_price = api.verify_arming_price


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


def confirmed(minutes, low=25885, high=25900, close=25893, *, clock=NOW, **changes):
    end = clock.replace(minute=minutes)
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
        self.no_account = AsyncMock(side_effect=AssertionError("Conditional planning cannot query accounts"))
        self.service = SimpleNamespace(
            _ensure_account_client=self.no_account, _ensure_broker_client=self.no_account,
            repository=self.repo, _ensure_market_data_client=AsyncMock(return_value=self.market),
            _orders_client=self.orders, _risk_client=self.risk, _copilot_conditional_rollout=True,
            _event_publisher=SimpleNamespace(publish=self.publish),
        )
        self.app = FastAPI()
        self.app.include_router(api.router)
        self.app.state.strategy_spec_service = self.service
        self.app.state.copilot_conditional_listener_ready = SimpleNamespace(is_set=lambda: True)
        self.app.state.copilot_plan_authority = SimpleNamespace(authorize=AsyncMock(side_effect=lambda *a, **k: self.owner))
        self.app.dependency_overrides[api.get_current_user] = lambda: self.user
        self.body = {"quantity": 1, "targetIndex": 0, "entryPrice":25895.0, "expiresAt": (NOW + timedelta(minutes=40)).timestamp()}

        self.evidence = {"adviceValidUntil": (NOW + timedelta(minutes=80)).timestamp(), "trigger": "close_break_retest", "timeframe": "5m", "symbol": "MNQ",
                         "side": "buy", "entryPrice": "25886.75", "stopLossPrice": "25859.75",
                         "takeProfitPrices": ["25953.25"]}
        self.provenance = {"contextHash": "original-context"}

        async def owned(repository, owner, turn_id, plan_id, **_options):
            if owner != OWNER["owner"]:
                raise HTTPException(404)
            return self.evidence, self.provenance

        for target, name, value in [(api, "owned_plan", owned), (legacy, "owned_plan", owned),
                                    (api, "verify_arming_price", AsyncMock()),
                                    (api, "_now", lambda: self.now)]:
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.body["previewBinding"] = (await self.review())["previewBinding"]

    async def review(self, **overrides):
        choices = {k:v for k,v in self.body.items() if k not in {"expiresAt", "previewBinding"}}
        return (await self.client.post(PATH + "/preview", json={**choices, **overrides})).json()

    async def test_mnq_dec_11_arming_rechecks_native_trade_before_creating_monitor(self):
        self.now = api.datetime(2026, 12, 10, 20, 0, 5, tzinfo=api.UTC)
        self.evidence.update(side='sell', entryPrice='26054.75', stopLossPrice='26079.25',
                             takeProfitPrices=['25996.75'], entryPriceBoundary='26051.75',
                             minimumRewardRisk='2', adviceValidUntil=(self.now + timedelta(minutes=15)).timestamp())
        read_trade = AsyncMock()
        self.service.copilot_live_entry = SimpleNamespace(trade_for_admission=read_trade)
        preview = (await self.client.get(PATH)).json()
        body = dict(quantity=1, monitoringMinutes=30, previewBinding=preview['previewBinding'])
        with patch.object(api, 'verify_arming_price', verify_arming_price):
            for trade, reason in (
                (LiveTrade(self.now, Decimal('26103.75')), 'COPILOT_CONDITIONAL_PRE_ARM_STOP_TOUCHED'),
                (LiveTrade(self.now, Decimal('25996.75')), 'COPILOT_CONDITIONAL_PRE_ARM_TARGET_TOUCHED'),
                (LiveTrade(self.now - timedelta(seconds=6), Decimal('26070')), 'COPILOT_CONDITIONAL_PRE_ARM_TRADE_UNAVAILABLE'),
            ):
                read_trade.return_value = trade
                response = await self.client.post(PATH, json=body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()['detail']['code'], reason)
                self.assertIsNone(await api.read_row(self.repo, preview['operationId']))
        read_trade.assert_awaited_with(('MNQ', 42, 'MNQZ6'))
        self.publish.assert_not_called()
        self.orders.submit_order_intent.assert_not_awaited()

    async def test_auto_prepared_sell_floor_requires_no_price_review_and_rechecks_edits(self):
        self.evidence.update(side="sell", trigger="close_break", entryPrice="25805.50", stopLossPrice="25818.75",
                             takeProfitPrices=["25778.50"], entryPriceBoundary="25802.75", minimumRewardRisk="1.5")
        preview = (await self.client.get(PATH)).json()
        self.assertTrue(preview["canArm"])
        self.assertEqual(preview["conditionalPlan"]["entryPriceBoundary"], "25802.75")
        self.assertEqual(preview["conditionalPlan"]["entryRoomPoints"], "2.75")
        self.assertEqual(preview["conditionalPlan"]["minimumGrossRewardRisk"], "1.5")
        invalid = await self.client.post(PATH + "/preview", json={"quantity": 1, "entryPrice": 25802.50})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["detail"]["code"], "COPILOT_CONDITIONAL_ENTRY_REWARD_RISK_TOO_LOW")
        self.evidence["adviceValidUntil"] = (NOW + timedelta(minutes=4)).timestamp()
        expiring = (await self.client.get(PATH)).json()
        self.assertTrue(expiring["canArm"])
        self.evidence["adviceValidUntil"] = (NOW + timedelta(minutes=40)).timestamp()
        preview = (await self.client.get(PATH)).json()
        response = await self.client.post(PATH, json={"quantity": 1, "expiresAt": self.body["expiresAt"],
                                                     "previewBinding": preview["previewBinding"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "waiting_breakout")
        self.assertEqual(response.json()["conditionalPlan"]["entryPriceBoundary"], "25802.75")
        self.orders.submit_order_intent.assert_not_awaited()

    def direct(self, *, turn="1"):
        return {"turnId": turn * 32, "planId": "long", "executionMode": "direct",
                **{key: value for key, value in self.body.items() if key not in {"previewBinding", "entryPrice"}}}

    async def test_advice_deadline_clamps_user_expiry_and_preserves_admitted_cancel(self):
        horizon = NOW + timedelta(minutes=14, seconds=30)
        self.evidence["adviceValidUntil"] = horizon.timestamp()
        self.body["previewBinding"] = (await self.review())["previewBinding"]
        receipt = (await self.client.post(PATH, json=self.body)).json()
        self.assertEqual(receipt["expiresAt"], horizon.timestamp())
        # The raw archived card is no longer eligible, but the admitted
        # owner's receipt and cancellation must not be re-authorized as new.
        with patch.object(api, "owned_plan", AsyncMock(side_effect=HTTPException(409))):
            view = (await self.client.get(PATH)).json()
            self.assertEqual(view["operationId"], receipt["operationId"])
            self.assertEqual((await self.client.delete(PATH)).json()["status"], "cancelled")
        self.risk.assert_not_called()
        self.orders.assert_not_called()

    async def test_expiry_pushes_without_another_finalized_bar(self):
        armed = (await self.client.post(PATH, json=self.body)).json()
        self.publish.reset_mock()
        await api.expire_waiting_operations(self.service, NOW + timedelta(minutes=39))
        self.publish.assert_not_called()
        await api.expire_waiting_operations(self.service, NOW + timedelta(minutes=40))
        await api.expire_waiting_operations(self.service, NOW + timedelta(minutes=41))
        row = await api.read_row(self.repo, armed["operationId"])
        stored = json.loads(row["receipt_json"])
        self.assertEqual(stored["status"], "expired")
        self.assertEqual(stored["revision"], 2)
        self.publish.assert_awaited_once_with(api.STATUS_TOPIC, {
            "username":"owner_user", "operationId":armed["operationId"], "revision":2,
        })
        self.orders.submit_order_intent.assert_not_awaited()

    async def test_monitoring_window_starts_at_first_full_bar_and_includes_its_final_close(self):
        self.evidence.update(trigger="close_break", adviceValidUntil=(NOW + timedelta(minutes=4)).timestamp())
        preview = await self.review()
        self.assertTrue(preview["canArm"])
        self.assertEqual(preview["monitoringPolicy"], {"minMinutes":15, "maxMinutes":60, "stepMinutes":5, "defaultMinutes":30})
        body = {"quantity":1, "entryPrice":25895.0, "previewBinding":preview["previewBinding"]}
        for minutes in (14, 17, 65):
            self.assertEqual((await self.client.post(PATH, json={**body, "monitoringMinutes":minutes})).status_code, 422)
        body["monitoringMinutes"] = 15
        response = await self.client.post(PATH, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        receipt = response.json()
        self.assertEqual(receipt["firstEligibleBarStart"], NOW.replace(minute=35).isoformat())
        self.assertEqual(receipt["lastEligibleCloseAt"], NOW.replace(minute=50).timestamp())
        self.assertEqual(receipt["expiresAt"], NOW.replace(minute=51).timestamp())
        self.assertEqual((await self.client.post(PATH, json=body)).json(), receipt)
        for minute in (40, 45):
            self.now = NOW.replace(minute=minute, second=2)
            await api.consume_confirmed_bar(self.service, confirmed(minute, close=25885.50))
        self.risk.evaluate_order.assert_not_awaited()
        self.now = NOW.replace(minute=50, second=25)
        await api.expire_waiting_operations(self.service, self.now)
        self.risk.evaluate_order.return_value = SimpleNamespace(permitted=False)
        await api.consume_confirmed_bar(self.service, confirmed(50))
        result = (await self.client.get(PATH)).json()
        self.assertEqual(result["reason"], "COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED")
        self.risk.evaluate_order.assert_awaited_once()
        self.orders.submit_order_intent.assert_not_awaited()

    async def test_late_confirmation_cannot_arm_stale_advice(self):
        self.evidence["adviceValidUntil"] = (NOW + timedelta(seconds=1)).timestamp()
        preview = await self.review()
        self.assertTrue(preview["canArm"])
        self.now = NOW + timedelta(seconds=1)
        response = await self.client.post(PATH, json={"quantity":1, "entryPrice":25895.0,
            "monitoringMinutes":30, "previewBinding":preview["previewBinding"]})
        self.assertEqual(response.json()["detail"]["code"], "COPILOT_CONDITIONAL_ADVICE_EXPIRED")
        self.orders.submit_order_intent.assert_not_awaited()

    async def test_confirmed_breakout_waits_for_live_trade_and_releases_the_reviewed_limit_once(self):
        updates = []
        self.service.copilot_live_entry = SimpleNamespace(update=updates.append)
        self.evidence.update(trigger="close_break")
        preview = await self.review()
        self.assertEqual(preview["conditionalPlan"]["priceEvidence"], "live_trade_after_close")
        response = await self.client.post(PATH, json={"quantity":1, "entryPrice":25895.0,
            "monitoringMinutes":30, "previewBinding":preview["previewBinding"]})
        self.assertEqual(response.status_code, 200, response.text)
        operation = response.json()["operationId"]
        identity = ("MNQ", 42, "MNQZ6")
        self.now = NOW.replace(minute=40, second=2)
        await api.consume_confirmed_bar(self.service, confirmed(40, close=25896))
        waiting = (await self.client.get(PATH)).json()
        self.assertEqual(waiting["status"], "waiting_entry")
        self.assertTrue(waiting["setupConfirmed"])
        self.assertEqual(waiting["lastBarEnd"], confirmed(40)["end"])
        self.assertEqual(waiting["lastBarClosePrice"], "25896")
        self.assertEqual(waiting["expiresAt"], waiting["lastEligibleCloseAt"]+60)
        self.assertEqual(updates[-1]["status"], "waiting_entry")
        self.risk.evaluate_order.assert_not_awaited()

        self.now += timedelta(seconds=2)
        for event_identity, price, offset in ((identity, 25894, -4), (identity, 25896, 0),
                                               (("MNQ", 77, "MNQH7"), 25894, 0), (identity, 25886.75, 0)):
            trade = LiveTrade.from_native({"time":(self.now+timedelta(seconds=offset)).isoformat(), "price":price, "size":1})
            await api.consume_live_trade(self.service, operation, event_identity, trade)
        self.risk.evaluate_order.assert_not_awaited()
        self.assertEqual((await self.client.get(PATH)).json()["status"], "waiting_entry")

        self.risk.evaluate_order.return_value = SimpleNamespace(permitted=True)
        owner = "copilot-plan:" + operation
        self.orders.submit_order_intent.return_value = SimpleNamespace(order=dict(id=101, status="Submitted",
            command_id=owner, metrics_owner_id=owner, symbol="MNQ", side="buy", order_type="LMT",
            position_effect="OPEN", quantity=1, contract_fingerprint="conid:42", adapter_order_id="native-order"))
        eligible = LiveTrade.from_native({"time":self.now.isoformat(), "price":25894.75, "size":1})
        await api.consume_live_trade(self.service, operation, identity, eligible)
        await api.consume_live_trade(self.service, operation, identity, eligible)
        result = (await self.client.get(PATH)).json()
        self.assertEqual(result["status"], "submitted", result)
        self.assertEqual(result["observedTradePrice"], "25894.75")
        self.assertEqual(result["releasePriceSource"], "realtime_trade")
        self.orders.submit_order_intent.assert_awaited_once()
        self.assertEqual(self.orders.submit_order_intent.await_args.args[0]["limitPrice"], 25895.0)

    async def test_sunday_evening_arms_and_routes_only_after_the_confirmed_bar(self):
        armed_at = api.datetime(2026, 11, 22, 23, 31, tzinfo=api.UTC)
        self.now = armed_at
        self.evidence.update(trigger="close_break", adviceValidUntil=(armed_at + timedelta(minutes=15)).timestamp())
        preview = await self.review()
        self.assertTrue(preview["canArm"])
        self.assertNotIn("session", preview["conditionalPlan"])
        response = await self.client.post(PATH, json={**self.body, "previewBinding": preview["previewBinding"]})
        self.assertEqual(response.status_code, 200, response.text)
        receipt = response.json()
        self.assertEqual(receipt["firstEligibleBarStart"], armed_at.replace(minute=35).isoformat())
        self.assertEqual(receipt["expiresAt"], self.evidence["adviceValidUntil"])
        self.risk.evaluate_order.assert_not_awaited()
        self.orders.submit_order_intent.assert_not_awaited()

        self.now = armed_at.replace(minute=35, second=2)
        await api.consume_confirmed_bar(self.service, confirmed(35, clock=armed_at))
        self.risk.evaluate_order.assert_not_awaited()
        self.risk.evaluate_order.return_value = SimpleNamespace(permitted=False)
        self.now = armed_at.replace(minute=40, second=2)
        await api.consume_confirmed_bar(self.service, confirmed(40, clock=armed_at))
        result = (await self.client.get(PATH)).json()
        self.assertEqual(result["reason"], "COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED")
        self.risk.evaluate_order.assert_awaited_once()
        self.orders.submit_order_intent.assert_not_awaited()

    async def test_active_only_read_checks_owned_waiting_journal_and_never_previews_or_reconciles(self):
        path = PATH + "?activeOnly=true"
        self.market.list_subscriptions.reset_mock()
        with patch.object(api, "owned_plan", AsyncMock(side_effect=AssertionError("must not revalidate"))):
            absent = await self.client.get(path)
            self.assertEqual(absent.status_code, 404)
            self.assertEqual(absent.json()["detail"]["code"], "COPILOT_CONDITIONAL_NO_ACTIVE_WATCH")
        self.market.list_subscriptions.assert_not_awaited()
        receipt = (await self.client.post(PATH, json=self.body)).json()
        self.market.list_subscriptions.reset_mock()
        with patch.object(api, "owned_plan", AsyncMock(side_effect=HTTPException(409))):
            self.assertEqual((await self.client.get(path)).json(), receipt)
            self.owner = {"owner":"different-owner"}
            self.assertEqual((await self.client.get(path)).status_code, 404)
            self.owner = OWNER
            self.now = api.datetime.fromtimestamp(receipt["expiresAt"], api.UTC)
            self.assertEqual((await self.client.get(path)).status_code, 404)
        self.market.list_subscriptions.assert_not_awaited()
        self.assertEqual(self.orders.mock_calls, [])
        self.assertEqual(self.risk.mock_calls, [])

    async def test_expired_or_missing_advice_cannot_advance_new_arm(self):
        self.evidence["adviceValidUntil"] = NOW.timestamp()
        result = await self.client.post(PATH, json=self.body)
        self.assertEqual(result.json()["detail"]["code"], "COPILOT_CONDITIONAL_ADVICE_EXPIRED")
        del self.evidence["adviceValidUntil"]
        result = await self.client.get(PATH)
        self.assertEqual(result.json()["detail"]["code"], "COPILOT_CONDITIONAL_ADVICE_EXPIRED")
        self.market.list_subscriptions.assert_awaited_once()  # only setup preview
        self.assertEqual(await self.repo.fetch_all("SELECT * FROM strategy_copilot_plan_executions"), [])
        self.assertEqual(self.orders.mock_calls, [])

    async def test_post_only_arms_and_direct_endpoint_never_sends_conditioned_trade(self):
        preview = (await self.client.get(PATH)).json()
        self.assertEqual(preview["status"], "not_started")
        self.assertIs(preview["canArm"], False)
        self.assertEqual(preview["reason"], "COPILOT_CONDITIONAL_ENTRY_CAP_REQUIRES_REVIEW")
        self.assertEqual(preview["conditionalPlan"]["entryPriceBoundary"], "25886.75")
        self.assertNotIn("account", preview["conditionalPlan"])
        self.assertNotIn("feeAndSlippageEvidence", preview["conditionalPlan"])
        edited = await self.review()
        self.assertTrue(edited["canArm"])
        self.assertEqual(edited["conditionalPlan"]["entryPriceBoundary"], "25895")
        no_cap = {key:value for key,value in self.body.items() if key != "entryPrice"}
        denied = await self.client.post(PATH, json={**no_cap, "previewBinding":preview["previewBinding"]})
        self.assertEqual(denied.json()["detail"]["code"], "COPILOT_CONDITIONAL_ENTRY_CAP_REQUIRES_REVIEW")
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
        self.assertEqual((await self.client.get(PATH)).json(), {**receipt, "conditionalRolloutEnabled":True})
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
        self.assertEqual(result["reason"], "COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED")
        self.assertEqual(self.orders.mock_calls, [])
        self.risk.evaluate_order.assert_awaited_once()
        self.no_account.assert_not_awaited()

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
        refreshed = await self.review()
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
            fresh = await self.review()
            self.assertNotEqual(fresh["previewBinding"], original["previewBinding"])
            original = {**original, "previewBinding": fresh["previewBinding"]}
        response = await self.client.post(PATH, json=original)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["conditionalPlan"]["contract"]["id"], 77)
        self.assertEqual(response.json()["conditionalPlan"]["takeProfitPrice"], "25955.25")
        self.assertEqual(response.json()["previewBinding"], original["previewBinding"])
        self.assertEqual(self.orders.mock_calls, [])

    async def test_take_profit_selection_requires_the_specific_preview(self):
        self.evidence["takeProfitPrices"] = ["25953.25", "25990.75"]
        ready = await self.review()
        body = {**self.body, "previewBinding": ready["previewBinding"]}
        rejected = await self.client.post(PATH, json={**body, "targetIndex": 2})
        self.assertEqual(rejected.json()["detail"]["code"], "COPILOT_PLAN_TARGET_INVALID")
        stale = await self.client.post(PATH, json={**body, "targetIndex": 1})
        self.assertEqual(stale.json()["detail"]["code"], "COPILOT_CONDITIONAL_PREVIEW_CHANGED")
        updated = await self.review(targetIndex=1)
        self.assertEqual(updated["conditionalPlan"]["targetIndex"], 1)
        self.assertEqual(updated["conditionalPlan"]["takeProfitPrice"], "25990.75")
        approved = await self.client.post(PATH, json={**body, "targetIndex": 1,
                                                     "previewBinding": updated["previewBinding"]})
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

    async def exercise_ordinary_handoff(self, side, trigger, *, fail=None, options=None, levels=None):
        from src.strategy_spec_service.copilot_order_protection import active_records
        buy = side == "buy"
        stop, target = ("25859.75","25953.25") if buy else ("25886.75","25687.25")
        first, retest = ((confirmed(40, close=25889), confirmed(45, close=25890)) if buy else
                         (confirmed(40, low=25818, high=25827, close=25820),
                          confirmed(45, low=25818, high=25825, close=25822)))
        self.evidence.update(trigger=trigger, side=side, entryPrice="25886.75" if buy else "25825",
                             stopLossPrice=stop, takeProfitPrices=[target])
        choices = {"quantity":1, "targetIndex":0, "entryPrice":25891.0 if buy else 25819.0, **(options or {})}
        preview = await self.review(**choices)
        self.assertEqual(preview["conditionalPlan"]["trigger"], trigger)
        self.assertTrue(preview["canArm"], preview)
        self.assertEqual(preview["conditionalPlan"]["breakoutPrice"], self.evidence["entryPrice"])
        self.assertEqual(float(preview["conditionalPlan"]["entryPriceBoundary"]), choices["entryPrice"])
        self.assertIsNone(await self.repo.fetch_one("SELECT operation_id FROM strategy_copilot_plan_executions"))
        amp = await self.client.post(PATH, json={**self.body, **choices, "previewBinding":preview["previewBinding"]})
        self.assertEqual(amp.status_code, 200, amp.text)
        receipt = amp.json()
        operation = receipt["operationId"]
        owner = "copilot-plan:" + operation
        native_receipts, pending_at_send = [], []

        async def risk(_request):
            if fail == "stale":
                self.now += timedelta(seconds=61)
            return SimpleNamespace(permitted=fail != "risk")

        async def fake_ordinary_submit(intent):
            pending_at_send.append((await self.client.get(PATH)).json())
            self.orders.get_current_strategy_positions.return_value = {
                "schemaVersion":"strategy-positions.v1", "positions":[{"ownerId":owner}]}
            native_receipts.extend(await active_records(self.service, "MNQ"))
            if fail == "unknown":
                raise TimeoutError
            return SimpleNamespace(order=dict(
                id=101, status="Rejected" if fail == "rejected" else
                  "PendingSubmit" if fail in ("pending_ack","allocated_id") else "Submitted",
                command_id=owner, metrics_owner_id=owner, symbol="MNQ", side=side,
                order_type="LMT", position_effect="OPEN", quantity=choices["quantity"],
                contract_fingerprint="conid:77" if fail == "bad_contract" else "conid:42",
                adapter_order_id=None if fail in ("pending_ack","rejected") else "native-order",
            ))

        self.risk.evaluate_order = AsyncMock(side_effect=risk)
        self.orders.submit_order_intent = AsyncMock(side_effect=fake_ordinary_submit)
        self.orders.submit_order_intent.assert_not_awaited()
        self.net_count_before = self.service._ensure_market_data_client.await_count
        self.now = NOW.replace(minute=40, second=2)
        await api.consume_confirmed_bar(self.service, first, listener_since=NOW)
        if trigger == "close_break_retest":
            self.orders.submit_order_intent.assert_not_awaited()
            self.risk.evaluate_order.assert_not_awaited()
            self.now = NOW.replace(minute=45, second=2)
            await api.consume_confirmed_bar(self.service, retest, listener_since=NOW)
        result = (await self.client.get(PATH)).json()
        event = first if trigger == "close_break" else retest
        self.now += timedelta(seconds=1)
        await api.consume_confirmed_bar(self.service, event, listener_since=NOW)
        self.no_account.assert_not_awaited()
        self.assertEqual(self.service._ensure_market_data_client.await_count,self.net_count_before)

        if fail in {"risk","stale","edited_price"}:
            self.assertEqual(result["reason"], {
                "risk":"COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED",
                "stale":"COPILOT_CONDITIONAL_BAR_STALE",
                "edited_price":"COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY",
            }[fail])
            self.orders.submit_order_intent.assert_not_awaited()
            return result

        expected_status = {"unknown":"outcome_unknown","bad_contract":"outcome_unknown",
                           "rejected":"rejected","pending_ack":"submitted","allocated_id":"submitted"}.get(fail,"submitted")
        self.assertEqual(result["status"], expected_status, result)
        self.assertEqual(result["brokerSubmitted"], fail is None)
        self.assertNotIn("orderProtection", result)
        self.assertNotIn("_preparedNative", result)
        self.orders.submit_order_intent.assert_awaited_once()
        self.risk.evaluate_order.assert_awaited_once()
        intent = self.orders.submit_order_intent.await_args.args[0]
        risk_request = self.risk.evaluate_order.await_args.args[0].model_dump(by_alias=True)
        expected_levels = levels or {"copilotStop":float(stop), "copilotTarget":float(target)}
        self.assertEqual(risk_request["referenceLevels"], expected_levels)
        self.assertEqual(risk_request["stopPrice"], expected_levels["copilotStop"])
        self.assertEqual(risk_request["contractId"], 42)
        self.assertEqual(risk_request["decisionTraceId"], owner)
        self.assertIsNone(risk_request["account_equity"])
        self.assertEqual((intent["intentId"],intent["orderType"],intent["side"]),(owner,"limit",side))
        self.assertEqual(intent["limitPrice"], choices["entryPrice"])
        self.assertEqual(intent["quantity"], choices["quantity"])
        self.assertEqual(intent["metadata"]["entrySignal"]["referenceLevels"],expected_levels)
        for key in ("account", "executionPurpose", "executionContext", "conditionalTimeInForce",
                    "copilotConditionalRelease"):
            self.assertNotIn(key,intent["metadata"])
        self.assertEqual(pending_at_send[0]["status"], "outcome_unknown")
        if expected_status != "outcome_unknown":
            self.assertGreater(result["revision"],pending_at_send[0]["revision"])
        self.assertEqual(native_receipts[0]["metadata"]["metricsOwnerId"],owner)
        self.assertEqual(intent["metadata"]["specHash"],native_receipts[0]["specHash"])
        self.assertEqual(result["releasePriceSource"],"finalized_trade_bar_close")
        return result

    async def test_offline_fixed_buy_break_reuses_ordinary_risk_and_order(self):
        await self.exercise_ordinary_handoff("buy","close_break")

    async def test_offline_fixed_sell_retest_reuses_ordinary_risk_and_order(self):
        await self.exercise_ordinary_handoff("sell","close_break_retest")

    async def test_unknown_submit_never_releases_twice(self):
        await self.exercise_ordinary_handoff("buy","close_break",fail="unknown")

    async def test_wrong_native_contract_receipt_remains_unknown(self):
        await self.exercise_ordinary_handoff("buy","close_break",fail="bad_contract")

    async def test_explicit_order_rejection_is_terminal(self):
        await self.exercise_ordinary_handoff("buy","close_break",fail="rejected")

    async def test_ledger_admission_without_native_ack_is_not_broker_submitted(self):
        await self.exercise_ordinary_handoff("buy","close_break",fail="pending_ack")

    async def test_final_market_event_becoming_stale_during_risk_never_sends(self):
        await self.exercise_ordinary_handoff("buy","close_break",fail="stale")

    async def test_existing_risk_denial_never_sends(self):
        await self.exercise_ordinary_handoff("buy","close_break",fail="risk")

    async def test_original_fixed_split_protection_prepares_both_exact_targets_in_native_risk(self):
        await self.exercise_ordinary_handoff("buy","close_break",
            options={"quantity":2,"entryPrice":25890.0,"stopLossPrice":25859.50,"takeProfitPrices":[25953.25,26000.0],
                     "firstTakeProfitQuantity":1,"eeMode":"fixed"},
            levels={"copilotStop":25859.50,"copilotPartialTarget":25953.25,"copilotTarget":26000.0})

    async def test_original_trail_offsets_reuse_ordinary_rule_preparation(self):
        await self.exercise_ordinary_handoff("buy","close_break",
            options={"entryPrice":25890.0,"stopLossPrice":25859.50,"takeProfitPrices":[25955.0],"eeMode":"trail_stop"},
            levels={"copilotStop":25859.50,"copilotTarget":25955.0})

    async def test_price_beyond_reviewed_cap_does_not_rest_order(self):
        await self.exercise_ordinary_handoff("buy","close_break",fail="edited_price",
            options={"entryPrice":25888.75,"stopLossPrice":25859.50,"takeProfitPrices":[25955.0]})

    async def test_preview_edited_fields_cannot_change_at_arm_without_new_binding(self):
        edit = {"quantity":2,"entryPrice":25890,"stopLossPrice":25859.50,"takeProfitPrices":[25953.25,26000.0],
                "firstTakeProfitQuantity":1,"eeMode":"fixed","targetIndex":0}
        preview = (await self.client.post(PATH + "/preview", json=edit)).json()
        self.assertEqual(preview["conditionalPlan"]["takeProfitPrice"], "26000.0")
        self.assertEqual(preview["conditionalPlan"]["protection"]["firstTakeProfitQuantity"], 1)
        for changed in ({"stopLossPrice":25859.0},{"quantity":3},{"eeMode":"trail_stop"},
                        {"takeProfitPrices":[25953.25,26003.0]}):
            with self.subTest(changed=changed):
                res = await self.client.post(PATH, json={**self.body, **edit, **changed,
                                                        "previewBinding":preview["previewBinding"]})
                self.assertEqual(res.json()["detail"]["code"], "COPILOT_CONDITIONAL_PREVIEW_CHANGED")
        self.assertIsNone(await self.repo.fetch_one("SELECT operation_id FROM strategy_copilot_plan_executions"))
        arm = await self.client.post(PATH, json={**self.body, **edit, "previewBinding":preview["previewBinding"]})
        self.assertEqual(arm.status_code, 200)
        self.assertEqual(arm.json()["conditionalPlan"]["protection"], preview["conditionalPlan"]["protection"])
        self.orders.submit_order_intent.assert_not_called()

    async def test_rollout_off_does_not_change_authored_immediate_or_conditional(self):
        from src.strategy_spec_service import copilot_direct
        self.service._copilot_conditional_rollout = False
        # Neither existing read nor disabled conditional preview may probe a
        # live feed or bind the broker on the original delivery.
        generic = (await self.client.get(PATH.removesuffix("/conditional"))).json()
        self.assertEqual(generic, {"status":"not_started","conditionalRolloutEnabled":False,
                                   "executionDisposition":"conditional"})
        preview = (await self.client.get(PATH)).json()
        self.assertFalse(preview["canArm"])
        self.assertFalse(preview["conditionalRolloutEnabled"])
        self.assertEqual(preview["reason"], "COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
        blocked = await self.client.post(PATH, json=self.body)
        self.assertEqual(blocked.json()["detail"]["code"], "COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
        self.market.list_subscriptions.assert_awaited_once()  # Only the fixture startup preview.
        direct = await self.client.post("/spec/copilot/plans/execute", json=self.direct())
        self.assertEqual(direct.json()["detail"]["code"], "COPILOT_CONDITIONAL_ARM_REQUIRED")
        self.evidence["trigger"] = "immediate"
        self.evidence["timeframe"] = "15m"
        self.assertEqual((await self.client.get(PATH.removesuffix("/conditional"))).json()["executionDisposition"],
                         "immediate")
        fill = {"id":101,"status":"Submitted"}
        with patch.object(legacy, "time", SimpleNamespace(time=lambda: self.now.timestamp())), patch.object(
                copilot_direct, "prepare", AsyncMock(return_value={
                    "executionMode":"direct","orderType":"limit","marketPrice":25887,"entryPrice":25886.75})) as prepare:
            with patch.object(copilot_direct, "submit", AsyncMock(return_value=fill)) as submit:
                response = await self.client.post("/spec/copilot/plans/execute", json=self.direct())
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["order"], fill)
                self.assertEqual(response.json()["executionMode"], "direct")
                prepare.assert_awaited_once()
                submit.assert_awaited_once()

    async def test_rollout_off_never_treats_explicit_conditional_as_legacy_direct(self):
        self.service._copilot_conditional_rollout = False
        response = await self.client.post("/spec/copilot/plans/execute",
                                          json={**self.direct(), "executionMode":"conditional"})
        self.assertEqual(response.json()["detail"]["code"], "COPILOT_PLAN_DIRECT_EXECUTION_REQUIRED")
        self.assertEqual(self.orders.mock_calls, [])
        self.assertIsNone(await self.repo.fetch_one("SELECT operation_id FROM strategy_copilot_plan_executions"))

    async def test_turning_rollout_off_does_not_reinterpret_existing_conditional_receipt(self):
        response = await self.client.post(PATH, json=self.body)
        self.assertEqual(response.json()["executionMode"], "conditional")
        self.service._copilot_conditional_rollout = False
        result = await self.client.post("/spec/copilot/plans/execute", json=self.direct())
        self.assertEqual(result.status_code, 409)
        generic = (await self.client.get(PATH.removesuffix("/conditional"))).json()
        self.assertFalse(generic["conditionalRolloutEnabled"])
        self.assertEqual(generic["executionMode"], "conditional")
        self.assertEqual((await self.client.delete(PATH)).json()["status"], "cancelled")
        self.assertEqual(self.orders.mock_calls, [])

    async def test_previously_pending_direct_can_only_recover_same_frozen_request(self):
        import hashlib
        from src.strategy_spec_service import copilot_direct
        explicit = self.direct()
        payload = legacy.ExecutePlan.model_validate(explicit)
        operation = legacy.operation_id(OWNER["owner"], payload.turn_id, payload.plan_id)
        request = payload.model_dump()
        for key in ("entry_price", "stop_loss_price", "take_profit_prices", "first_take_profit_quantity", "ee_mode"):
            request.pop(key)
        digest = hashlib.sha256(legacy.canonical(request).encode()).hexdigest()
        from src.strategy_spec_service.copilot_order_protection import build
        retained = {"executionMode":"direct", "orderType":"limit", "marketPrice":25887,"entryPrice":25886.75,
                    "orderProtection":build(self.evidence, operation, {}, target_index=0)}
        self.repo.db.execute(
            "INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (operation,OWNER["owner"],payload.turn_id,payload.plan_id,digest,"{}",
             NOW.timestamp(),self.body["expiresAt"],None,"pending",json.dumps(retained),NOW.timestamp()),
        )
        self.assertTrue(self.service._copilot_conditional_rollout)
        with patch.object(copilot_direct, "prepare", AsyncMock()) as prepare:
            with patch.object(copilot_direct, "submit", AsyncMock(return_value={"id":101,"status":"Submitted"})) as submit:
                altered = await self.client.post("/spec/copilot/plans/execute", json={**explicit,"quantity":2})
                self.assertEqual(altered.status_code, 409)
                receipt = await self.client.post("/spec/copilot/plans/execute", json=explicit)
                self.assertEqual(receipt.status_code, 200, receipt.text)
                prepare.assert_not_awaited()
                submit.assert_awaited_once()
                self.assertEqual(submit.await_args.args[1], retained)

    async def test_standard_release_keeps_existing_owner_management_and_price_cap(self):
        from ati_shared_sdk.common.orders_api import OrderRecordPayload
        receipt = await self.exercise_ordinary_handoff("buy","close_break")
        native = OrderRecordPayload.model_validate({
            "id":receipt["order"]["id"], "symbol":"MNQ", "side":"BUY", "status":"Submitted",
            "adapter_id":"ibkr_paper","order_type":"LMT","quantity":1,"filled_quantity":0,
            "metrics_owner_id":"copilot-plan:"+receipt["operationId"],"sec_type":"FUT",
            "command_id":"copilot-plan:"+receipt["operationId"],"contract_fingerprint":"conid:42",
            "position_effect":"OPEN",
        })
        self.orders.list_orders = AsyncMock(return_value=SimpleNamespace(items=[native]))
        self.orders.get_order = AsyncMock(return_value=native)
        self.orders.cancel_order = AsyncMock(return_value=native.model_copy(update={"status":"Cancelled"}))
        path = PATH.removesuffix("/conditional")
        status = await self.client.get(path)
        self.assertEqual(status.json()["orders"][0]["id"],native.id)
        self.assertEqual(status.json()["ordersStatus"],"available")
        beyond = await self.client.patch(path+"/order",json={"limitPrice":25891.25})
        self.assertEqual(beyond.status_code,422,beyond.text)
        self.assertEqual(beyond.json()["detail"]["code"],"COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY")
        self.orders.modify_copilot_entry_limit.assert_not_called()
        cancelled = await self.client.delete(path+"/order")
        self.assertEqual(cancelled.json()["order"]["status"],"Cancelled")
        self.orders.cancel_order.assert_awaited_once_with(native.id)
        self.no_account.assert_not_awaited()

    async def test_preexisting_shadow_operation_never_silently_becomes_standard_writer(self):
        response = await self.client.post(PATH,json=self.body)
        receipt = response.json()
        self.assertEqual(receipt["dispatchMode"],"standard")
        row = await api.read_row(self.repo,receipt["operationId"])
        retained = {**json.loads(row["receipt_json"]),"dispatchMode":"shadow"}
        await api.persist(self.repo,retained)
        self.now = NOW.replace(minute=40,second=2)
        await api.consume_confirmed_bar(self.service,confirmed(40),listener_since=NOW)
        self.now = NOW.replace(minute=45,second=2)
        await api.consume_confirmed_bar(self.service,confirmed(45),listener_since=NOW)
        result = (await self.client.get(PATH)).json()
        self.assertEqual(result["reason"],"COPILOT_CONDITIONAL_LEGACY_OBSERVATION")
        self.assertFalse(result["brokerSubmitted"])
        self.orders.submit_order_intent.assert_not_called()
        self.risk.evaluate_order.assert_not_called()

    async def test_allocated_order_id_does_not_prove_broker_acknowledgement(self):
        result = await self.exercise_ordinary_handoff("buy","close_break",fail="allocated_id")
        self.assertEqual(result["orderOutcome"],"PendingSubmit")
        self.assertFalse(result["brokerSubmitted"])

    def working_ordinary_order(self, receipt):
        from ati_shared_sdk.common.orders_api import OrderRecordPayload
        command = "copilot-plan:" + receipt["operationId"]
        return OrderRecordPayload.model_validate({
            "id":101, "symbol":"MNQ", "side":"BUY", "status":"Submitted",
            "adapter_id":"ibkr_paper","adapter_order_id":"native-id","order_type":"LMT","quantity":1,
            "filled_quantity":0,"metrics_owner_id":command,"command_id":command,
            "contract_fingerprint":"conid:42","position_effect":"OPEN",
        })

    async def test_lost_response_then_exact_order_promotes_and_uses_normal_cancel(self):
        receipt = await self.exercise_ordinary_handoff("buy","close_break",fail="unknown")
        order = self.working_ordinary_order(receipt)
        path = PATH.removesuffix("/conditional")
        self.orders.list_orders = AsyncMock(return_value=SimpleNamespace(items=[order]))
        read = (await self.client.get(path)).json()
        self.assertEqual(read["status"],"submitted")
        self.assertEqual(read["order"]["id"],order.id)
        self.assertGreater(read["revision"],receipt["revision"])
        first_lookup = self.orders.list_orders.await_args_list[0].args[0]
        self.assertEqual(first_lookup,{"command_id":"copilot-plan:"+receipt["operationId"],"page_size":2})
        self.orders.get_order = AsyncMock(return_value=order)
        self.orders.cancel_order = AsyncMock(return_value=order.model_copy(update={"status":"Cancelled"}))
        cancelled = await self.client.delete(path+"/order")
        self.assertEqual(cancelled.status_code,200,cancelled.text)
        self.assertEqual(cancelled.json()["order"]["status"],"Cancelled")
        self.orders.cancel_order.assert_awaited_once_with(order.id)
        self.orders.submit_order_intent.assert_awaited_once()
        self.no_account.assert_not_awaited()

    async def test_wrong_or_ambiguous_order_cannot_promote_or_cancel_an_unknown_receipt(self):
        receipt = await self.exercise_ordinary_handoff("buy","close_break",fail="unknown")
        order = self.working_ordinary_order(receipt)
        path = PATH.removesuffix("/conditional")
        for mismatch in ({"command_id":"foreign"}, {"metrics_owner_id":"foreign"}, {"contract_fingerprint":"conid:77"},
                         {"side":"SELL"}, {"position_effect":"CLOSE"}, {"order_type":"STP"}, {"quantity":2}):
            with self.subTest(mismatch=mismatch):
                wrong = order.model_copy(update=mismatch)
                self.orders.list_orders = AsyncMock(return_value=SimpleNamespace(items=[wrong]))
                self.assertEqual((await self.client.get(path)).json()["status"],"outcome_unknown")
                denied = await self.client.delete(path+"/order")
                self.assertEqual(denied.status_code,409)
        self.orders.list_orders = AsyncMock(return_value=SimpleNamespace(items=[order,order]))
        self.assertEqual((await self.client.get(path)).json()["status"],"outcome_unknown")
        self.orders.get_order.assert_not_called()
        self.orders.cancel_order.assert_not_called()
        self.orders.submit_order_intent.assert_awaited_once()
        self.no_account.assert_not_awaited()

    async def test_recheck_exact_native_action_before_cancel_after_promotion(self):
        receipt = await self.exercise_ordinary_handoff("buy","close_break",fail="unknown")
        order = self.working_ordinary_order(receipt)
        path = PATH.removesuffix("/conditional")
        self.orders.list_orders = AsyncMock(return_value=SimpleNamespace(items=[order]))
        self.orders.get_order = AsyncMock(return_value=order.model_copy(update={"contract_fingerprint":"conid:77"}))
        # The ordinary cancel endpoint can reconcile itself, but cannot act
        # on a different record later returned by the native order read.
        blocked = await self.client.delete(path+"/order")
        self.assertEqual(blocked.status_code,409,blocked.text)
        self.orders.get_order.assert_awaited_once_with(order.id)
        self.orders.cancel_order.assert_not_called()
        self.orders.submit_order_intent.assert_awaited_once()

    async def test_operation_failure_does_not_block_sibling_on_same_final_bar(self):
        arm = (await self.client.post(PATH,json=self.body)).json()
        row = await api.read_row(self.repo,arm["operationId"])
        bad = "0"*64
        independent = {**json.loads(row["receipt_json"]),"operationId":bad}
        self.repo.db.execute("INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (bad,*[row[column] for column in ("owner","turn_id","plan_id","request_hash","request_json",
                                             "armed_at","expires_at","deployment_id","state")],
             json.dumps(independent),row["created_at"]))
        read = api.read_row
        once = True
        async def broken(repository, operation):
            nonlocal once
            if operation == bad and once:
                once = False
                raise RuntimeError("isolated read failed")
            return await read(repository,operation)
        self.now = NOW.replace(minute=40,second=2)
        with patch.object(api,"read_row",broken),self.assertLogs(api.LOGGER,level="WARNING"):
            await api.consume_confirmed_bar(self.service,confirmed(40),listener_since=NOW)
        bad_receipt = json.loads((await api.read_row(self.repo,bad))["receipt_json"])
        self.assertEqual(bad_receipt["reason"],"COPILOT_CONDITIONAL_PROCESSING_UNAVAILABLE")
        self.assertEqual((await self.client.get(PATH)).json()["status"],"waiting_retest")
        self.orders.submit_order_intent.assert_not_called()
        self.risk.evaluate_order.assert_not_called()
