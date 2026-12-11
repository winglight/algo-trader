"""Replay native MNQZ6 trades and the observed paper-account bid/ask for fills."""
from contextlib import aclosing
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.broker import client as broker_client
from ati_shared_sdk.common.ee_engine import EEMarketSnapshot, evaluate_ee
from ati_shared_sdk.common.risk.engine import PositionRiskContext

from src.copilot_entry_protection import TOUCH_REVIEW
from src.risk_service.entry_references import restore
from src.risk_service.position_protection import ee_state
from src.risk_service.spec_runtime import SpecEEStateStore, SpecRuntimeRecord
from src.strategy_spec_service import copilot_automation, copilot_conditional
from src.strategy_spec_service.copilot_automation_contract import TradingWindow
from src.strategy_spec_service.copilot_conditional_state import (
    TRADE_GAP, LiveTrade, defer_unverified_trade_gap, expire, observe_touch_review,
)
from src.strategy_spec_service.copilot_order_protection import restore as order_protection
from tests.strategy_spec_service.test_copilot_automation import config
from tests.strategy_spec_service.test_copilot_conditional_api import Repository


def at(clock):
    return datetime.fromisoformat(f"2026-12-10T{clock}+00:00")


def trade(clock, price):
    return LiveTrade.from_native({"time": at(clock).isoformat(), "price": price, "size": 1})


@pytest.fixture
def mnq_repository():
    class AutomationRepository(Repository):
        async def execute(self, sql, args=()):
            return await super().execute(sql.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"), args)

    repository = AutomationRepository()
    yield repository
    repository.db.close()


@pytest.mark.asyncio
async def test_dec_11_mnq_touch_reviews_once_then_reanchors_from_fill(monkeypatch, mnq_repository):
    clock = at("20:00:16.114")
    end = at("22:00:00")
    session_start = at("12:30:00")
    contract = {"id": 815824267, "localSymbol": "MNQZ6"}
    identity = ("MNQ", contract["id"], contract["localSymbol"])
    # Verified ATR(14) and generated bracket from the captured 04:00 review.
    evidence = dict(symbol="MNQ", timeframe="5m", side="sell", trigger="close_break_retest", entryPrice="26054.75",
                    stopLossPrice="26156", takeProfitPrices=["25849.25"], entryPriceBoundary="26053.75",
                    minimumRewardRisk="2", atr="51.099489795918366", adviceValidUntil=at("20:02:00").timestamp())
    source = dict(schemaVersion="market.confirmed-close-source.v1", contractId=contract["id"],
                  localSymbol=contract["localSymbol"], subscriptionId="MNQ|bar_5m", timeframe="5m", whatToShow="TRADES")
    market = SimpleNamespace(list_subscriptions=AsyncMock(return_value=[
        dict(symbol="MNQ", subscription_id="MNQ|bar_5m", sec_type="FUT", timeframe="bar_5m", enable_bars=True,
             symbol_metadata={"contractId": contract["id"], "localSymbol": contract["localSymbol"]},
             confirmed_conditional_close=source)]))
    service = SimpleNamespace(repository=mnq_repository, _copilot_conditional_rollout=True,
        _ensure_market_data_client=AsyncMock(return_value=market), _orders_client=AsyncMock(), _risk_client=AsyncMock(),
        copilot_live_entry=SimpleNamespace(trade_for_admission=AsyncMock(return_value=trade("20:00:16", "26103.75")),
                                           update=lambda receipt: None))
    service._risk_client.evaluate_order.return_value = SimpleNamespace(permitted=True)
    monkeypatch.setattr(copilot_automation, "datetime", SimpleNamespace(now=lambda _: clock))
    monkeypatch.setattr(copilot_automation, "owned_plan", AsyncMock(return_value=(evidence, {"turnId": "turn"})))
    monkeypatch.setattr(copilot_conditional, "_now", lambda: clock)
    ready = SimpleNamespace(is_set=lambda: True)
    automation = service.copilot_automation = copilot_automation.Automation(service, None, ready)
    binding = {"nativeAccount": "fixture"}
    row = dict(id="task", owner="owner", revision=5, principal="fixture", enabled=True, binding_json=json.dumps(binding))
    automation.row = AsyncMock(return_value=row)
    automation.account = AsyncMock(return_value=binding)
    automation.turns.context = AsyncMock(return_value={})
    automation.authorize_entry = AsyncMock()
    task = config(autoExecute=True, start="07:30", end="17:00", interval=10)
    turn = dict(id="turn", input_json=json.dumps({"_automation": {"deadline": at("20:02:00").timestamp()}}))
    analysis = {"tradePlans": [{"id": "short"}], "automaticRelease": TOUCH_REVIEW}
    window = TradingWindow(start=session_start, end=end, anchor=session_start)
    operation = await automation.arm(row, {"owner": "owner"}, task, dict(conId=contract["id"], localSymbol="MNQZ6"),
                                     turn, analysis, clock, end, {}, window=window)

    async def receipt():
        row = await copilot_conditional.read_row(mnq_repository, operation)
        return json.loads(row["receipt_json"])

    async def observe(clock_text, price, *, scope=identity):
        nonlocal clock
        observation = trade(clock_text, price)
        clock = observation.time + timedelta(milliseconds=78)
        await copilot_conditional.consume_live_trade(service, operation, scope, observation)
        return await receipt()

    armed = await receipt()
    assert armed["status"] == "waiting_touch"
    assert armed["conditionalPlan"]["fillRiskDistance"] == "102.25"
    assert await observe("20:10:05", "26097.75") == armed
    assert await observe("20:24:59", "26054.75", scope=("MNQ", 42, "MNQH7")) == armed
    def event(sequence, stamp, price):
        return {"stream_id": "mnq-last", "stream_type": "tick_by_tick", "event_kind": "data",
                "sequence": sequence, "payload": {"time": at(stamp).isoformat(), "price": price, "size": 1}}

    async def messages():
        yield event(1, "20:24:58", "26055")
        yield event(3, "20:25:00", "26050.50")

    clock = at("20:25:00.078")

    class ReplayClock(datetime):
        @classmethod
        def now(cls, tz):
            return clock.astimezone(tz)

    monkeypatch.setattr(broker_client, "datetime", ReplayClock)
    broker = BrokerRunnerClient(object())
    broker._pubsub = SimpleNamespace(listen=AsyncMock(return_value=messages()))
    broker._post = AsyncMock(side_effect=[
        {"stream_id": "mnq-last", "channel": "fixture", "owner_id": "fixture-owner", "replayable": True},
        {"events": [event(2, "20:24:59", "26054.75")]},
    ])
    broker._delete = AsyncMock()
    async with aclosing(await broker.stream_tick_by_tick_data({"symbol": "MNQ"}, tick_type="Last")) as stream:
        await copilot_conditional.consume_live_trade(service, operation, identity, LiveTrade.from_native(await anext(stream)))
        assert await receipt() == armed
        await copilot_conditional.consume_live_trade(service, operation, identity, LiveTrade.from_native(await anext(stream)))
        touched = await receipt()
        await copilot_conditional.consume_live_trade(service, operation, identity, LiveTrade.from_native(await anext(stream)))
    assert await receipt() == touched
    assert (touched["status"], touched["touchAt"], touched["reviewAt"]) == (
        "waiting_review", at("20:24:59").isoformat(), at("20:30:05").timestamp())
    assert (await copilot_conditional.read_row(mnq_repository, operation))["expires_at"] == at("20:30:08").timestamp()
    assert await observe("20:25:02", "26050.50") == touched
    assert await observe("20:30:04", "26105.50") == touched
    service._orders_client.submit_order_intent.assert_not_awaited()

    async def native_fill(intent):
        assert intent["orderType"] == "market" and intent["limitPrice"] is None
        assert intent["contractId"] == contract["id"] and intent["localSymbol"] == contract["localSymbol"]
        assert intent["metadata"]["copilotExecutionBinding"] == binding
        # The first review Last was 26106.00, while the executable bid was 26105.50.
        return SimpleNamespace(order=dict(id=123, command_id=intent["intentId"], metrics_owner_id=intent["intentId"],
            contract_fingerprint="conid:815824267", symbol="MNQ", side="SELL", position_effect="OPEN",
            order_type="MKT", quantity=1, filled_quantity=1, status="Filled", avg_fill_price=26105.50,
            adapter_order_id=10))

    service._orders_client.submit_order_intent.side_effect = native_fill
    submitted = await observe("20:30:05", "26106.00")
    assert submitted["status"] == "submitted" and submitted["brokerSubmitted"] is True
    assert submitted["order"]["avg_fill_price"] == 26105.50
    assert Decimal(submitted["confirmedStopLossPrice"]) == Decimal("26207.75")
    assert list(map(Decimal, submitted["confirmedTakeProfitPrices"])) == [Decimal("25901.00")]
    assert await observe("20:30:06", "26105.50") == submitted
    service._orders_client.submit_order_intent.assert_awaited_once()
    assert automation.authorize_entry.await_count == 2
    request = service._risk_client.evaluate_order.await_args.args[0]
    assert request.risk_distance == 102.25 and request.entry_price == 26106.00 and request.stop_price == 26208.25

    durable = submitted["orderProtection"]
    protection = order_protection(durable)
    record = SpecRuntimeRecord(protection.workflow_id, "copilot", protection.spec_hash,
                               protection.risk_management_spec, protection.exit_engine_spec, metadata=durable["metadata"])
    position = PositionRiskContext(symbol="MNQ", quantity=-1, avg_cost=26105.50, market_price=26105.50,
                                   local_symbol="MNQZ6", contract_id=contract["id"], position_lifecycle_id="opening",
                                   position_opened_at=at("20:30:05"), position_entry_links=({"order_id": 123},))
    risk = SimpleNamespace(_spec_ee_state_store=SpecEEStateStore())
    await restore(risk, record, position)
    state = ee_state(risk, record, position)
    assert (state.risk.initial_stop_price, state.risk.initial_take_profit_price) == (26207.75, 25901.00)
    before_target = evaluate_ee(record.exit_engine_spec, state, EEMarketSnapshot(price=25901.25))
    assert before_target.action.type != "EXIT_POSITION"
    exit_signal = evaluate_ee(record.exit_engine_spec, state, EEMarketSnapshot(price=25900.00, timestamp=at("21:42:34").isoformat()))
    assert exit_signal.action.type == "EXIT_POSITION" and exit_signal.action.target_price == 25901.00
    gross = (Decimal("26105.50") - Decimal("25915.50")) * 2  # 05:42:35 Beijing ask, $2 per MNQ point.
    assert gross == Decimal("380.00")
    assert gross - 2 * Decimal("0.61") == Decimal("378.78")


@pytest.mark.parametrize(("clock", "price", "status", "reason"), [
    ("20:27:03", "26156", "invalidated", "PRE_ENTRY_STOP_TOUCHED"),
    ("20:27:03", "25849.25", "invalidated", "PRE_ENTRY_TARGET_TOUCHED"),
    ("20:30:05", "26054.75", "invalidated", "TOUCH_REVIEW_NO_REBOUND"),
    ("20:30:08", "26106", "expired", "TOUCH_REVIEW_EXPIRED"),
    ("20:40:05", "26106", "expired", "TOUCH_REVIEW_EXPIRED"),
])
def test_touch_cannot_survive_protection_or_next_review(clock, price, status, reason):
    armed = dict(status="waiting_touch", revision=1, armedAt=at("20:00:16").timestamp(),
                 expiresAt=at("20:35:00").timestamp(), reviewAnchorAt=at("12:30:05").timestamp(),
                 reviewIntervalSeconds=600, conditionalPlan={"breakoutPrice": "26054.75",
                     "stopLossPrice": "26156", "takeProfitPrice": "25849.25"})
    first = trade("20:24:59", "26054.75")
    touched = observe_touch_review(armed, first, first.time)
    assert expire(touched, at("20:30:08"))["status"] == "expired"  # Missing a fresh trade.
    observed = trade(clock, price)
    receipt = observe_touch_review(touched, observed, observed.time)
    assert receipt["status"] == status and receipt["reason"] == "COPILOT_CONDITIONAL_" + reason


@pytest.mark.parametrize("already_touched", [False, True])
def test_unrecoverable_trade_gap_preserves_only_the_original_mnq_review(already_touched):
    review = at("20:30:05").timestamp()
    armed = dict(status="waiting_touch", revision=1, armedAt=at("20:00:16").timestamp(),
                 expiresAt=at("20:35:00").timestamp(), reviewAnchorAt=at("12:30:05").timestamp(),
                 reviewIntervalSeconds=600, conditionalPlan={"breakoutPrice": "26054.75",
                     "stopLossPrice": "26156", "takeProfitPrice": "25849.25"})
    first = trade("20:24:59", "26054.75")
    if already_touched:
        armed = observe_touch_review(armed, first, first.time)
    blocked = defer_unverified_trade_gap(armed, at("20:25:02"))
    assert blocked["status"] == "waiting_data_review" and blocked["reason"] == TRADE_GAP
    assert blocked["reviewAt"] == review and blocked["expiresAt"] == review + 3
    rebound = trade("20:30:05", "26106")
    assert observe_touch_review(blocked, rebound, rebound.time) is blocked
    expired = expire(blocked, at("20:30:08"))
    assert expired["status"] == "expired" and expired["reason"] == TRADE_GAP
