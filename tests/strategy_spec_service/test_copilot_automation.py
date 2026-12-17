"""Copilot task tests with a synthetic broker and point-in-time snapshots."""
import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src.copilot_service.automatic_analysis import analyze
from src.copilot_service.conditional_advice import POLICY, atr_protection
from src.copilot_service.repository import CopilotError
from src.strategy_spec_service.copilot_automation import Automation, crossed
from src.strategy_spec_service.copilot_automation_contract import TaskConfig, first_review, schedule, windows
from src.copilot_service.latest_price import LatestPrice
from src.strategy_spec_service.copilot_conditional_state import latest_price_release


def config(**changes):
    defaults = dict(name="MNQ", symbol="MNQ", timeframe="5m", session="ETH",
                    timezone="America/New_York", interval=15, mode="hybrid", prompt="Find a MNQ trade plan")
    return TaskConfig(**(defaults | changes))


def test_schedule_keeps_bar_period_and_market_window_independent():
    settings = config(start="18:00", end="13:00")
    session = SimpleNamespace(opened=datetime(2026, 11, 26, 23, tzinfo=UTC),
                              closed=datetime(2026, 11, 27, 17, 30, tzinfo=UTC), matching_intervals=[])
    window = next(windows(settings, SimpleNamespace(sessions=[session])))
    assert window.start == session.opened and window.end == session.closed
    first = window.start + timedelta(seconds=5)
    second = first + timedelta(minutes=15)
    assert schedule(settings, window, window.start, {}) == (None, None, first)
    assert schedule(settings, window, first, {}) == ("session_open", first, second)
    watch = {"until": (window.start + timedelta(hours=1)).timestamp()}
    state = {"lastStart": (first + timedelta(seconds=1)).timestamp(), "watches": [watch]}
    assert schedule(settings, window, first + timedelta(minutes=5), state) == (None, None, second)
    assert schedule(settings, window, second, state)[0] == "review"
    assert schedule(settings, window, window.end, state) == (None, None, None)


@pytest.mark.parametrize("mode", ["hybrid", "scheduled"])
def test_ten_minute_schedule_keeps_its_slot_after_a_late_start_or_watch(mode):
    settings = config(start="07:30", end="17:00", interval=10, mode=mode)
    start = datetime(2026, 12, 10, 12, 30, tzinfo=UTC)
    session = SimpleNamespace(opened=start-timedelta(hours=4), closed=start+timedelta(hours=10),
                              matching_intervals=[])
    window = next(windows(settings, SimpleNamespace(sessions=[session])))
    first = start + timedelta(seconds=5)
    second = first + timedelta(minutes=10)
    third = second + timedelta(minutes=10)
    assert schedule(settings, window, first + timedelta(minutes=4), {}) == (None, None, second)
    delayed_run = {"lastStart": (first + timedelta(minutes=4)).timestamp()}
    assert schedule(settings, window, second - timedelta(seconds=1), delayed_run) == (None, None, second)
    expected = "scheduled" if mode == "scheduled" else "review"
    assert schedule(settings, window, second, delayed_run) == (expected, second, third)
    assert schedule(settings, window, second + timedelta(seconds=1), delayed_run) == (expected, second, third)
    assert schedule(settings, window, second + timedelta(seconds=1), {"lastStart": second.timestamp()}) == (None, None, third)
    assert schedule(settings, window, third, delayed_run) == (expected, third, third + timedelta(minutes=10))


def test_broker_break_keeps_configured_clock_phase():
    settings = config(start="07:32", end="17:00", interval=7)
    day = datetime(2026, 12, 10, 12, tzinfo=UTC)
    opened, closed = day, day + timedelta(hours=10)
    session = SimpleNamespace(opened=opened, closed=closed, matching_intervals=[
        (opened, day + timedelta(minutes=41)), (day + timedelta(minutes=47), closed),
    ])
    before_break, after_break = windows(settings, SimpleNamespace(sessions=[session]))
    assert first_review(settings, before_break) == day + timedelta(minutes=35, seconds=5)
    assert first_review(settings, after_break) == day + timedelta(minutes=55, seconds=5)


@pytest.mark.parametrize(("month", "day", "utc_hour"), [(7, 9, 11), (12, 10, 12)])
def test_enabled_task_waits_then_opens_at_730_new_york(monkeypatch, month, day, utc_hour):
    from src.strategy_spec_service import copilot_automation

    start = datetime(2026, month, day, utc_hour, 30, tzinfo=UTC)
    end = start + timedelta(hours=9, minutes=30)
    now = start - timedelta(seconds=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(copilot_automation, "datetime", Clock)

    async def run():
        nonlocal now
        binding = {"accountId": "paper"}
        identity = {"owner": "owner", "revision": "v1", "binding": {}}
        engine = Automation(SimpleNamespace(repository=SimpleNamespace(session_factory=None)), None)
        engine.account = AsyncMock(return_value=binding)
        engine.authorize = AsyncMock(return_value=identity)
        engine.instrument = AsyncMock(return_value={"conId": 42, "localSymbol": "MNQZ6"})
        engine.calendar = AsyncMock(return_value=[
            dict(symbol="MNQ", sessionOpen=(start-timedelta(hours=8)).isoformat(), sessionClose=end.isoformat()),
            dict(symbol="MNQ", sessionOpen=(start+timedelta(hours=16)).isoformat(),
                 sessionClose=(end+timedelta(days=1)).isoformat()),
        ])
        engine.launch = AsyncMock()

        async def persist(row, runtime):
            row["runtime_json"] = json.dumps(runtime)

        engine.update = persist
        settings = config(start="07:30", end="17:00", interval=10)
        row = dict(id="task", owner="owner", principal="fixture", revision=2, enabled=True,
                   config_json=settings.model_dump_json(), binding_json=json.dumps(binding),
                   runtime_json='{"revision": 1, "status": "paused"}')
        await engine.advance(row)
        state = json.loads(row["runtime_json"])
        first = start + timedelta(seconds=5)
        assert state["status"] == "waiting_session" and state["nextAt"] == first.timestamp()
        engine.launch.assert_not_awaited()

        now = start
        await engine.advance(row)
        engine.launch.assert_not_awaited()
        now = first
        await engine.advance(row)
        engine.launch.assert_awaited_once()
        assert engine.launch.await_args.args[4:] == (end, start, "session_open", None)
        assert engine.launch.await_args.kwargs == {"slot": first}

        now = end
        await engine.advance(row)
        state = json.loads(row["runtime_json"])
        assert state["status"] == "waiting_session" and state["nextAt"] == (first + timedelta(days=1)).timestamp()
        engine.launch.assert_awaited_once()

        now = start + timedelta(days=1)
        row.update(enabled=False, revision=3)
        await engine.advance(row)
        assert json.loads(row["runtime_json"])["status"] == "paused"
        engine.launch.assert_awaited_once()

    asyncio.run(run())


def test_clock_slot_identity_survives_retries_and_slow_preparation(monkeypatch):
    from src.strategy_spec_service import copilot_automation

    slot = datetime(2026, 12, 10, 12, 30, 5, tzinfo=UTC)
    now = slot
    monkeypatch.setattr(copilot_automation, "datetime", SimpleNamespace(now=lambda _: now))

    async def run():
        nonlocal now
        trader = SimpleNamespace(repository=SimpleNamespace(session_factory=None), _ensure_market_data_client=AsyncMock())
        engine = Automation(trader, None)
        engine.turns = SimpleNamespace(resolve=AsyncMock(return_value={"activeTurn": None, "id": "session"}),
                                       begin=AsyncMock(return_value={"id": "run"}))
        row = dict(id="task", revision=2, principal="fixture", binding_json='{"accountId":"paper","environment":"PAPER"}')
        identity = dict(owner="owner", revision="v1", binding={})
        settings = config()
        end = slot + timedelta(hours=1)
        start = slot - timedelta(seconds=5)
        runtime = {"contract": {"conId": 42}}
        await engine.launch(row, identity, settings, runtime.copy(), end, start, "session_open", None, slot=slot)
        first_args = engine.turns.begin.await_args.args
        assert first_args[3]["_automation"]["scheduledAt"] == slot.timestamp()
        now = slot + timedelta(seconds=1)
        await engine.launch(row, identity, settings, runtime.copy(), end, start, "review", None, slot=slot)
        assert engine.turns.begin.await_args.args[2] == first_args[2]
        now = slot + timedelta(seconds=3)
        await engine.launch(row, identity, settings, runtime.copy(), end, start, "review", None, slot=slot)
        assert engine.turns.begin.await_count == 2

    asyncio.run(run())


@pytest.mark.asyncio
async def test_task_owns_and_recovers_latest_price_separately_from_bars():
    contract = {"symbol": "MNQ", "secType": "FUT", "conId": 42, "localSymbol": "MNQZ6"}
    attempts = 0

    async def start(request):
        nonlocal attempts
        assert request.owner_id == "copilot-task:task" and request.contract == contract
        if request.enable_latest_price:
            attempts += 1
            assert not request.enable_bars
            if attempts == 1:
                raise ConnectionError("temporary outage")
            return SimpleNamespace(subscription_id="MNQ")
        assert request.enable_bars
        return dict(symbol="MNQ", enable_bars=True, sec_type="FUT", timeframe="bar_5m",
                    subscription_id="MNQ|bar_5m", confirmed_conditional_close=dict(
                        schemaVersion="market.confirmed-close-source.v1", timeframe="5m", whatToShow="TRADES",
                        contractId=42, localSymbol="MNQZ6", subscriptionId="MNQ|bar_5m"))

    async def provision(request):
        result = await start(request)
        return SimpleNamespace(subscription_id=result["subscription_id"], model_dump=lambda **_: result) if isinstance(result, dict) else result

    market = SimpleNamespace(start_subscription=AsyncMock(side_effect=provision), stop_subscription=AsyncMock())
    trader = SimpleNamespace(repository=SimpleNamespace(session_factory=None),
                             _ensure_market_data_client=AsyncMock(return_value=market))
    engine = Automation(trader, None)
    runtime = {"contract": contract}
    now = datetime(2026, 12, 10, 12, 30, tzinfo=UTC)
    row = {"id": "task"}
    await engine.sync_market_subscriptions(row, config(), runtime, now)
    assert runtime["barSource"] == runtime["marketSubscription"] == "MNQ|bar_5m"
    assert "priceSubscription" not in runtime
    await engine.sync_market_subscriptions(row, config(), runtime, now + timedelta(seconds=5))
    assert runtime["priceSubscription"] == "MNQ"
    await engine.sync_market_subscriptions(row, config(), runtime, now + timedelta(seconds=6))
    assert market.start_subscription.await_count == 4
    await engine.cleanup(row, runtime, now + timedelta(hours=1))
    price, bars = [call.args[0] for call in market.stop_subscription.await_args_list]
    assert price.subscription_id == "MNQ" and price.enable_latest_price is False and price.enable_bars is None
    assert bars.subscription_id == "MNQ|bar_5m" and bars.enable_bars is False and bars.enable_latest_price is None


def test_pending_run_waits_for_backend_events_before_reading_again():
    from src.copilot_conditional_events import RUN_CHANGED, STATUS_TOPIC, push_automation_runs
    from src.copilot_repository import CopilotRepository

    async def run():
        turn_id = "c" * 32
        now = datetime.now(UTC)
        binding = {"accountId": "paper"}
        contract = {"conId": 42, "localSymbol": "MNQZ6"}
        repo = SimpleNamespace(session_factory=None, fetch_one=AsyncMock(return_value={"state": "running"}))
        engine = Automation(SimpleNamespace(repository=repo), None, signals=object())
        engine.account = AsyncMock(return_value=binding)
        engine.authorize = AsyncMock(return_value={"owner": "owner"})
        engine.calendar = AsyncMock(return_value=[dict(symbol="MNQ",
            sessionOpen=(now-timedelta(hours=1)).isoformat(), sessionClose=(now+timedelta(hours=1)).isoformat())])
        engine.update = AsyncMock()
        row = dict(id="task", owner="owner", principal="fixture", revision=2, enabled=True,
                   config_json=config().model_dump_json(), binding_json=json.dumps(binding),
                   runtime_json=json.dumps(dict(revision=2, turn=turn_id, contract=contract,
                                                qualifyAt=(now+timedelta(hours=1)).timestamp())))
        await engine.advance(row)
        await engine.advance(row)
        repo.fetch_one.assert_awaited_once_with("SELECT * FROM copilot_turns WHERE id=?", (turn_id,))

        committed_run = json.dumps([turn_id, "fixture"])
        callbacks = []
        signals = SimpleNamespace(notify=Mock())
        session = SimpleNamespace(execute=AsyncMock(), after_commit=callbacks.append, _change_signals=signals)
        turns = CopilotRepository(None)
        turns._one = AsyncMock(return_value={"event_seq": 1})
        await turns._event(session, "session", turn_id, "turn.completed", {"state": "completed"}, principal="fixture")
        signals.notify.assert_not_called()
        for callback in callbacks:
            callback()
        run_subjects = {call.args[1] for call in signals.notify.call_args_list if call.args[0] == RUN_CHANGED}
        assert len(run_subjects) == 1

        hub = SimpleNamespace(broadcast_to_user=AsyncMock(), broadcast=AsyncMock())
        await push_automation_runs(hub, run_subjects)
        hub.broadcast_to_user.assert_awaited_once_with(
            STATUS_TOPIC, {"automation": True, "runId": turn_id}, username="fixture", require_authenticated=True,
        )
        hub.broadcast.assert_not_awaited()
        await engine.on_run_changes({committed_run})
        await engine.advance(row)
        assert repo.fetch_one.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("state", ["waiting_breakout", "waiting_retest", "outcome_unknown"])
def test_monitor_blocks_scheduled_and_event_reviews_until_terminal(state, monkeypatch):
    from src.strategy_spec_service import copilot_automation

    async def run():
        now = datetime(2026, 12, 10, 12, 45, 5, tzinfo=UTC)
        monkeypatch.setattr(copilot_automation, "datetime", SimpleNamespace(now=lambda _: now))
        binding = {"accountId": "paper"}
        contract = {"conId": 42, "symbol": "MNQ", "localSymbol": "MNQZ6"}
        receipt = dict(status=state, expiresAt=(now + timedelta(minutes=5)).timestamp(),
                       armedAt=(now - timedelta(minutes=20)).timestamp(),
                       conditionalPlan={"trigger": "close_break_retest", "contract": {"id": 42},
                                        "side": "buy", "breakoutPrice": "100",
                                        "stopLossPrice": "98", "takeProfitPrice": "106"})
        repo = SimpleNamespace(session_factory=None, fetch_one=AsyncMock(return_value={
            "receipt_json": json.dumps(receipt), "state": "conditional",
        }))
        engine = Automation(SimpleNamespace(repository=repo), None,
                            authority=SimpleNamespace(authorize=AsyncMock(return_value={"owner": "owner"})))
        engine.account = AsyncMock(return_value=binding)
        engine.calendar = AsyncMock(return_value=[
            dict(symbol="MNQ", sessionOpen=(now - timedelta(hours=1)).isoformat(),
                 sessionClose=(now + timedelta(hours=1)).isoformat()),
        ])
        engine.launch = AsyncMock()

        async def store(row, runtime):
            row["runtime_json"] = json.dumps(runtime)

        engine.update = store
        row = dict(id="task", enabled=True, revision=2, owner="owner", principal="fixture",
                   config_json=config(autoExecute=True).model_dump_json(), binding_json=json.dumps(binding),
                   runtime_json=json.dumps(dict(revision=2, operation="plan", contract=contract, turn="old-review",
                       qualifyAt=now.timestamp() + 60, decision="HOLD", lastStart=now.timestamp() - 16 * 60,
                       watches=[{"until": now.timestamp() - 1}])))
        await engine.advance(row)
        engine.launch.assert_not_awaited()
        blocked = json.loads(row["runtime_json"])
        assert blocked["planState"] == state and blocked["nextAt"] is None
        assert blocked["decision"] == "CONDITIONAL" and not blocked["watches"]
        assert blocked["ignoreTurn"] == "old-review"
        assert blocked["status"] == ("waiting_plan_outcome" if state == "outcome_unknown" else "monitoring_plan")

        receipt["status"] = "expired"
        repo.fetch_one.side_effect = [
            {"receipt_json": json.dumps(receipt), "state": "conditional"},
            {"id": "old-review", "state": "completed", "result_json": '{"recommendation":"HOLD"}'},
        ]
        await engine.advance(row)
        engine.launch.assert_awaited_once()
        resumed = json.loads(row["runtime_json"])
        assert resumed["turn"] is None and "ignoreTurn" not in resumed
        assert resumed["decision"] == "CONDITIONAL" and resumed["planState"] == "expired"

    asyncio.run(run())


def test_last_cross_does_not_confirm_a_bar_close_or_repeat():
    live = {"source": "last", "direction": "above", "price": "100", "condition": "cross", "invalidation": None}
    assert not crossed(live, None, Decimal("100.25"))
    assert not crossed(live, Decimal("101"), Decimal("102"))
    assert crossed(live, Decimal("99"), Decimal("100.25"))
    runtime = Automation(SimpleNamespace(repository=SimpleNamespace(session_factory=None)), None, authority=SimpleNamespace())
    now = datetime.now(UTC)
    contract = {"conId": 7, "localSymbol": "MNQZ6"}
    state = dict(watchFrom=now.timestamp()-30, barSource="MNQ|bar_5m",
                 watches=[dict(live, until=now.timestamp()+30)])
    runtime.add_event(7, "last", now-timedelta(seconds=1), Decimal("99"), Decimal("100.25"), "MNQZ6")
    runtime.add_event(7, "close", now-timedelta(seconds=1), Decimal("99"), Decimal("98"), "MNQZ6", "MNQ|bar_5m")
    assert runtime.match(state, contract, now)["cause"] == "watch_hit"
    state["watches"][0]["source"] = "close"
    assert runtime.match(state, contract, now) is None


def test_immediate_requires_fresh_last_inside_protection_and_entry_limit():
    now = datetime.now(UTC)
    receipt = dict(liveEntrySince=(now-timedelta(seconds=2)).isoformat(), conditionalPlan=dict(
        trigger="immediate", side="buy", breakoutPrice="100", entryPriceBoundary="100",
        tickSize="0.25", stopLossPrice="98", takeProfitPrice="104",
    ))
    assert latest_price_release(receipt, LatestPrice(now, Decimal("99.75")), now) == (None, Decimal(100))
    assert latest_price_release(receipt, LatestPrice(now, Decimal("101")), now)[0] == "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY"
    assert latest_price_release(receipt, LatestPrice(now-timedelta(seconds=16), Decimal("100")), now)[0] == "COPILOT_CONDITIONAL_TRADE_STALE"


def test_confirmed_short_accepts_the_better_price_while_it_is_still_below_the_trigger():
    now = datetime(2026, 12, 10, 21, 0, 5, tzinfo=UTC)
    receipt = dict(liveEntrySince=(now - timedelta(seconds=2)).isoformat(), conditionalPlan=dict(
        trigger='close_break_retest', side='sell', breakoutPrice='26054.75', entryPriceBoundary='26051.75',
        tickSize='0.25', stopLossPrice='26079.25', takeProfitPrice='25996.75',
    ))
    assert latest_price_release(receipt, LatestPrice(now, Decimal('26054.50')), now) == (None, Decimal('26051.75'))
    assert latest_price_release(receipt, LatestPrice(now, Decimal('26055')), now)[0] == 'COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY'


@pytest.mark.parametrize("trail_stop", [True, False])
@pytest.mark.parametrize("max_points", [24.25, 24.5])
def test_automation_arms_without_requesting_a_quote_or_checking_old_setup_history(monkeypatch, trail_stop, max_points):
    from src.strategy_spec_service import copilot_automation

    now = datetime(2026, 12, 10, 20, 10, 5, tzinfo=UTC)
    monkeypatch.setattr(copilot_automation, 'datetime', SimpleNamespace(now=lambda _: now))
    binding = {'accountId': 'paper', 'nativeAccount': 'fixture', 'environment': 'PAPER', 'adapterId': 'ibkr_paper'}
    contract = {'conId': 42, 'localSymbol': 'MNQZ6'}
    evidence = dict(symbol='MNQ', timeframe='5m', side='sell', trigger='close_break_retest',
                    entryPrice='26054.75', stopLossPrice='26079.25', takeProfitPrices=['25996.75'])
    monkeypatch.setattr(copilot_automation, 'owned_plan', AsyncMock(return_value=(evidence, {})))
    fetch = AsyncMock(return_value=None)
    insert = AsyncMock()
    market = AsyncMock()
    monitor = SimpleNamespace(update=Mock())
    service = SimpleNamespace(repository=SimpleNamespace(session_factory=None, fetch_one=fetch, execute=insert,
                                                        fetch_all=AsyncMock(return_value=[])),
        _copilot_conditional_rollout=True, _ensure_market_data_client=market, copilot_current_prices=monitor,
        _orders_client=SimpleNamespace(_request=AsyncMock()))
    engine = Automation(service, None)
    row = dict(id='task', owner='owner', revision=5, principal='fixture', enabled=True, binding_json=json.dumps(binding))
    engine.row = AsyncMock(return_value=row)
    engine.account = AsyncMock(return_value=binding)
    engine.turns.context = AsyncMock(return_value={})
    result = {'tradePlans': [{'id': 'short'}]}
    turn = dict(id='review', input_json=json.dumps({'_automation': {'deadline': (now + timedelta(minutes=2)).timestamp()}}))

    async def run():
        end = now + timedelta(hours=1)
        task_config = config(autoExecute=True, trailStop=trail_stop, maxInitialStopPoints=max_points)
        if max_points < 24.5:
            with pytest.raises(HTTPException) as refused:
                await engine.arm(row, {'owner': 'owner'}, task_config, contract, turn, result, now, end, {})
            assert refused.value.detail == {"code": "COPILOT_AUTOMATION_INITIAL_STOP_TOO_WIDE"}
            insert.assert_not_awaited()
            monitor.update.assert_not_called()
            return
        operation = await engine.arm(row, {'owner': 'owner'}, task_config, contract, turn, result, now, end,
                                     {'setups': [[42, 'sell', '26054.75']]})
        receipt = json.loads(insert.await_args.args[1][-2])
        assert receipt['status'] == 'waiting_price' and not receipt['brokerSubmitted']
        assert receipt['conditionalPlan']['breakoutPrice'] == evidence['entryPrice']
        assert receipt['conditionalPlan']['stopLossPrice'] == evidence['stopLossPrice']
        assert receipt['conditionalPlan']['trailStop'] is trail_stop
        assert receipt['conditionalPlan']['maxInitialStopPoints'] == max_points
        monitor.update.assert_called_once_with(receipt)
        market.assert_not_awaited()
        service._orders_client._request.assert_not_awaited()

        fetch.return_value = {'operation_id': operation}
        assert await engine.arm(row, {'owner': 'owner'}, task_config, contract, turn, result, now, end,
                                {}) == operation
        insert.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_entry_cooldown_uses_final_close_fill_and_survives_configuration_changes(monkeypatch):
    import hashlib
    from fastapi import HTTPException
    from ati_shared_sdk.common.accounting.performance import PerformanceLedger
    from src.strategy_spec_service import copilot_automation_cooldown as gate
    from tests.strategy_spec_service.test_copilot_conditional_api import Repository

    closed = datetime(2026, 12, 16, 14, 52, 16, tzinfo=UTC)
    clock = SimpleNamespace(now=lambda _: closed + timedelta(minutes=3, seconds=4))
    monkeypatch.setattr(gate, "datetime", clock)
    scope = dict(accountId="paper", nativeAccount="fixture", adapterId="ibkr_paper", environment="PAPER")
    row = dict(id="task", owner="owner", revision=6, binding_json=json.dumps(scope))
    repo = Repository()
    repo.db.create_function("CONCAT", 2, lambda a, b: a + b)
    repo.db.execute("CREATE TABLE orders (id INT, command_id TEXT, status TEXT, filled_quantity REAL,"
                    "adapter_id TEXT, account TEXT, position_effect TEXT)")
    repo.db.execute("CREATE TABLE order_fills (order_id INT, quantity REAL)")
    for operation, task, state in (("older", "task", "started"), ("rejected", "task", "started"),
                                   ("current", "task", "pending"),
                                   ("other", "another-task", "pending")):
        receipt = json.dumps({"_provenance": {
            "automation": {"taskId": task, "revision": 5}, "executionAccount": scope,
        }})
        repo.db.execute("INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (operation, "owner", operation, "plan", "", "{}", 0, 0, None, state, receipt, 0))
    repo.db.execute("INSERT INTO orders VALUES (2858,'copilot-plan:older','Filled',2,'ibkr_paper','fixture','OPEN')")
    repo.db.execute("INSERT INTO orders VALUES (2857,'copilot-plan:rejected','Rejected',0,'ibkr_paper',NULL,'OPEN')")
    request = AsyncMock()
    orders = SimpleNamespace(_request=request)

    def fill(identifier, at, side, effect, quantity):
        return dict(adapter_execution_id=f"fill-{identifier}", order_id=str(identifier), adapter_id="ibkr_paper",
                    account="fixture", contract_fingerprint="conid:42", symbol="MNQ", sec_type="FUT",
                    fill_time=at.isoformat(), quantity=quantity, price=26206.75, commission=0, currency="USD",
                    commission_currency="USD", price_multiplier=2, side=side, position_effect=effect,
                    metrics_owner_id="copilot-plan:older",
                    entry_order_links=[{"order_id": "2858", "quantity": quantity}] if effect == "CLOSE" else [])

    opening = fill(2858, closed-timedelta(hours=1), "SELL", "OPEN", 2)
    partial = fill(2859, closed-timedelta(minutes=8), "BUY", "CLOSE", 1)
    final = fill(2860, closed, "BUY", "CLOSE", 1)

    def set_fills(fills):
        request.return_value = {
            **PerformanceLedger(fills).to_read_model(),
            "accountScope": {"adapterId": "ibkr_paper", "environment": "PAPER",
                             "fingerprint": hashlib.sha256(b"fixture").hexdigest()},
        }

    async def check(minutes):
        await gate.require_entry_ready(repo, orders, row, config(cooldownMinutes=minutes), exclude_operation="current")

    try:
        with pytest.raises(HTTPException) as working:
            await gate.require_entry_ready(repo, orders, row, config())
        assert working.value.detail["code"] == gate.PREVIOUS_ENTRY_WORKING
        request.assert_not_awaited()

        set_fills([opening, partial])
        with pytest.raises(HTTPException) as open_position:
            await check(5)
        assert open_position.value.detail["code"] == gate.PREVIOUS_POSITION_OPEN

        set_fills([opening, partial, final])
        with pytest.raises(HTTPException) as cooling:
            await check(5)
        assert cooling.value.detail == {
            "code": gate.COOLDOWN, "cooldownUntil": (closed + timedelta(minutes=5)).timestamp(),
        }
        assert request.await_args.kwargs["params"]["as_of"] == clock.now(UTC).isoformat()

        clock.now = lambda _: closed + timedelta(minutes=5)
        await check(5)
        with pytest.raises(HTTPException) as longer:
            await check(10)
        assert longer.value.detail["cooldownUntil"] == (closed + timedelta(minutes=10)).timestamp()

        request.return_value["accountScope"]["environment"] = "LIVE"
        with pytest.raises(HTTPException) as changed:
            await check(5)
        assert changed.value.detail["code"] == gate.LIFECYCLE_UNAVAILABLE
        set_fills([opening, partial, final])
        repo.db.execute("UPDATE orders SET account=NULL WHERE id=2858")
        with pytest.raises(HTTPException) as missing_account:
            await check(5)
        assert missing_account.value.detail["code"] == gate.LIFECYCLE_UNAVAILABLE
    finally:
        repo.db.close()


def test_one_compact_inference_returns_typed_watches():
    now = datetime.now(UTC)
    context = dict(scope={"instrument": "MNQ", "timeframe": "1m"}, capturedAt=now.isoformat(),
                   parts=[{"id": "full-hash", "kind": "market.bars", "data": {"items": [{"close": i} for i in range(60)]}}])
    complete = AsyncMock(return_value={"candidate": None, "reason": "Waiting",
                                      "watches": [{"source": "last", "price": "100", "direction": "above", "minutes": 15}]})
    result = asyncio.run(analyze({"request_id": "test"}, {"text": "Find setups", "_minimumRewardRisk": "2",
                                                        "_automation": {}}, context, complete))
    assert result["recommendation"] == "HOLD"
    assert result["watches"][0]["condition"] == "cross"
    complete.assert_awaited_once()
    prompt = complete.await_args.kwargs["prompt"]
    assert json.loads(prompt)["market"][0]["data"]["items"] == [{"close": i} for i in range(36, 60)]
    assert "factPrefix" not in prompt and "full-hash" not in prompt


@pytest.mark.parametrize(('side', 'stop', 'target'), [
    ('buy', '26147.75', '26423.75'),
    ('sell', '26145.75', '25869.75'),
])
def test_conditional_prices_use_twice_atr_then_twice_risk(side, stop, target):
    trigger = Decimal('26238.75' if side == 'buy' else '26054.75')
    assert atr_protection(side, trigger, Decimal('46'), '.25', Decimal('2')) == (Decimal(stop), Decimal(target))


@pytest.mark.parametrize(('price', 'source'), [(26103.75, 'last'), (26156.00, 'bar_close_5s')])
def test_mnq_dec_11_review_derives_protection_from_closed_bars(price, source, monkeypatch):
    from fastapi import HTTPException
    from src.copilot_service import automatic_analysis
    from src.strategy_spec_service.copilot_plans import owned_plan

    now = datetime(2026, 12, 10, 20, 0, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(automatic_analysis, 'datetime', Clock)
    candles = [
        ('18:40', 26082.50, 26125.00, 26054.75, 26102.50),
        ('18:45', 26103.25, 26132.25, 26082.00, 26108.50),
        ('18:50', 26108.75, 26163.50, 26105.00, 26139.25),
        ('18:55', 26139.50, 26159.25, 26098.25, 26111.75),
        ('19:00', 26111.25, 26132.00, 26069.50, 26095.25),
        ('19:05', 26095.00, 26122.50, 26069.25, 26105.75),
        ('19:10', 26106.50, 26115.00, 26066.50, 26072.00),
        ('19:15', 26072.25, 26098.25, 26060.25, 26079.25),
        ('19:20', 26079.25, 26136.00, 26075.50, 26128.75),
        ('19:25', 26128.00, 26176.25, 26123.25, 26135.00),
        ('19:30', 26135.25, 26182.75, 26117.00, 26169.50),
        ('19:35', 26169.50, 26174.50, 26130.00, 26152.25),
        ('19:40', 26152.25, 26155.00, 26107.50, 26111.00),
        ('19:45', 26110.50, 26149.25, 26110.00, 26128.00),
        ('19:50', 26127.75, 26156.00, 26123.00, 26130.00),
        ('19:55', 26129.50, 26129.75, 26079.00, 26090.00),
    ]
    rows = []
    for clock, opened, high, low, close in candles:
        start = datetime.fromisoformat(f'2026-12-10T{clock}:00+00:00')
        rows.append(dict(timestamp=start.isoformat(), end=(start + timedelta(minutes=5)).isoformat(),
                         is_closed=True, open=opened, high=high, low=low, close=close))
    context = dict(contextHash='frozen', scope=dict(instrument='MNQ', timeframe='5m'), capturedAt=now.isoformat(),
        evidenceRefs=['bars', 'last'], missingInputs=[], parts=[
            dict(id='bars', kind='market.bars', source='market-data', nativePath='/market/historical',
                 data=dict(symbol='MNQ', timeframe='5m', windowEnd=rows[-1]['end'], items=rows)),
            dict(id='last', kind='market.price', source='market-data', nativePath='/market/price/latest',
                 data=dict(symbol='MNQ', timestamp=now.isoformat(), price_source=source, price=price)),
        ])
    # Replay a model still returning the old prices. The authored plan uses its trigger only.
    complete = AsyncMock(return_value=dict(reason='MNQ review', proposal=dict(side='sell',
        trigger='close_break_retest', entryPrice=26054.75, stopLossPrice=26079.25, takeProfitPrices=[25996.75])))
    result = asyncio.run(analyze({'request_id': 'mnq-dec-11'},
        dict(text='核对 MNQ 条件计划', _minimumRewardRisk='2', _automation={}), context, complete))
    plan, = result['tradePlans']
    assert result['advicePolicy'] == POLICY
    assert 'automaticRelease' not in result
    assert Decimal(plan['atr']).quantize(Decimal('.01')) == Decimal('51.10')
    assert plan['entryPrice'] == '26054.75' and plan['entryPriceBoundary'] == '26053.75'
    assert plan['stopLossPrice'] == '26156' and plan['takeProfitPrices'] == ['25849.25']
    assert '订阅最新价严格低于触发价 26054.75' in result['answer']
    assert '确认突破后，若下单时最新价不低于 26054.75，提交市价卖出单' in result['answer']
    assert '否则在 26054.75 提交限价卖出单' in result['answer']

    row = dict(session_id='fixture', feature='chat', input_json='{"_minimumRewardRisk":"2"}',
               result_json=json.dumps(dict(result, contextHash='frozen')), payload_json=json.dumps(context))
    repo = SimpleNamespace(fetch_one=AsyncMock(return_value=row))
    checked, _ = asyncio.run(owned_plan(repo, 'owner', 'turn', plan['id']))
    assert checked['stopLossPrice'] == '26156' and checked['takeProfitPrices'] == ['25849.25']
    plan['takeProfitPrices'] = ['25996.75']
    row['result_json'] = json.dumps(dict(result, contextHash='frozen'))
    with pytest.raises(HTTPException) as failure:
        asyncio.run(owned_plan(repo, 'owner', 'turn', plan['id']))
    assert failure.value.detail['code'] == 'COPILOT_PLAN_REVALIDATION_FAILED'


def test_market_analysis_survives_a_suggestion_without_executable_snapshot_prices():
    context = dict(parts=[
        {"id": "quote", "kind": "market.price", "data": {"price": 100}},
        {"id": "history", "kind": "market.bars", "data": {"items": [{"low": 97, "high": 110}]}},
    ], scope={"instrument": "MNQ", "timeframe": "5m"}, missingInputs=["MARKET_CURRENT_BAR_UNAVAILABLE"])
    complete = AsyncMock(return_value={
        "reason": "Last trade is 100. There is no forming bar.",
        "proposal": {"side": "buy", "trigger": "immediate", "entryPrice": 100,
                     "stopLossPrice": 98, "takeProfitPrices": [110]},
        "watches": [{"source": "last", "price": "105", "direction": "above", "minutes": 15}],
    })
    result = asyncio.run(analyze({"request_id": "test"}, {"text": "Review the market", "_minimumRewardRisk": "1",
                                                        "_automation": {}}, context, complete))
    assert result["answer"] == "Last trade is 100. There is no forming bar."
    assert result["recommendation"] == "OBSERVATION" and result["tradePlans"] == []
    assert result["suggestedPlan"]["stopLossPrice"] == "98"
    assert result["analysisNotes"] == ["COPILOT_AUTOMATION_PLAN_PRICE_UNSUPPORTED"]
    assert result["watches"][0]["price"] == "105"
    complete.assert_awaited_once()
    assert json.loads(complete.await_args.kwargs["prompt"])["missingInputs"] == context["missingInputs"]


@pytest.mark.parametrize(("stage", "failure", "error_code"), [
    ("context", TimeoutError(), "COPILOT_AUTOMATION_CONTEXT_TIMEOUT"),
    ("inference", TimeoutError(), "COPILOT_AUTOMATION_INFERENCE_TIMEOUT"),
    ("inference", CopilotError("COPILOT_REQUEST_FAILED", 502), "COPILOT_AUTOMATION_INFERENCE_FAILED"),
])
def test_automatic_worker_persists_failures_within_run_budget(monkeypatch, stage, failure, error_code):
    from src.copilot_service.service import CopilotService

    async def run():
        ready_context = dict(parts=[dict(id="quote", kind="market.price", data=dict(price=100))])
        capture = AsyncMock(return_value=ready_context, side_effect=failure if stage == "context" else None)
        complete = AsyncMock(side_effect=failure)
        repo = SimpleNamespace(session=AsyncMock(return_value={"scope_json": "{}"}),
                               save_context=AsyncMock(), finish=AsyncMock(), claim=AsyncMock())
        authority = SimpleNamespace(authorize=AsyncMock(return_value={"owner": "owner", "revision": "v1"}))
        worker = CopilotService(repo, SimpleNamespace(complete=complete), authority,
                                context=SimpleNamespace(capture=capture), concurrency=1)
        repo.claim.return_value = dict(id="turn", session_id="session", request_id="request", input={
            "feature": "chat", "text": "Find setups", "_principal": "fixture", "_authorizationRevision": "v1",
            "_productBinding": {}, "_minimumRewardRisk": "2", "_automation": {"deadline": time.time() + 40},
        })
        repo.finish.side_effect = lambda *_args, **_kwargs: worker.stopped.set()
        budgets = []
        timeout = asyncio.timeout

        def record_budget(seconds):
            budgets.append(seconds)
            return timeout(seconds)

        monkeypatch.setattr(asyncio, "timeout", record_budget)
        await worker._worker("worker")
        capture.assert_awaited_once()
        assert (len(budgets), complete.await_count) == ((1, 0) if stage == "context" else (2, 1))
        assert all(20 < seconds <= 40 for seconds in budgets)
        repo.finish.assert_awaited_once_with("turn", "worker", error=error_code)

    asyncio.run(run())


def test_performance_projects_matched_exits_to_the_original_plan_after_config_edit(monkeypatch):
    from datetime import date
    import hashlib
    import json

    from ati_shared_sdk.common.accounting.performance import PerformanceLedger
    from src.strategy_spec_service import copilot_automation_api as api

    operation = "a" * 64
    owner = "copilot-plan:" + operation
    now = datetime(2026, 11, 27, 15, tzinfo=UTC)
    profile = dict(adapterId="ibkr_paper", nativeAccount="fixture", accountId="paper-id", environment="PAPER")
    base = dict(adapter_id="ibkr_paper", account="fixture", contract_fingerprint="conid:1", symbol="MNQ",
                sec_type="FUT", currency="USD", commission_currency="USD", price_multiplier=2)
    ledger = PerformanceLedger([
        dict(base, adapter_execution_id="open", order_id="1", side="BUY", position_effect="OPEN",
             fill_time=(now-timedelta(days=1)).isoformat(), price=100, quantity=2, commission=2, metrics_owner_id=owner),
        dict(base, adapter_execution_id="partial", order_id="2", side="SELL", position_effect="CLOSE",
             fill_time=(now-timedelta(minutes=1)).isoformat(), price=102, quantity=1, commission=1,
             metrics_owner_id="MANUAL", entry_order_links=[{"order_id": "1", "quantity": 1}]),
        dict(base, adapter_execution_id="exit", order_id="3", side="SELL", position_effect="CLOSE",
             fill_time=now.isoformat(), price=103, quantity=1, commission=1,
             metrics_owner_id="MANUAL", entry_order_links=[{"order_id": "1", "quantity": 1}]),
    ])
    response = dict(ledger.to_read_model(), accountScope={
        "adapterId": profile["adapterId"], "fingerprint": hashlib.sha256(b"fixture").hexdigest(),
    })
    origin = dict(taskId="original", revision=3, cause="watch_hit", configuration=config().model_dump())

    async def select(sql, args):
        if "LEFT JOIN copilot_turns" in sql:
            return [dict(operation_id=operation, turn_id="t", plan_id="p",
                         input_json=json.dumps({"_automation": origin}),
                         receipt_json=json.dumps({"_provenance": {"automation": origin}}))]
        return []

    service = SimpleNamespace(account=AsyncMock(return_value=profile),
        trader=SimpleNamespace(_orders_client=SimpleNamespace(_request=AsyncMock(return_value=response))),
        repo=SimpleNamespace(fetch_all=select))
    monkeypatch.setattr(api, "backend", lambda _: service)
    monkeypatch.setattr(api, "authority", AsyncMock(return_value={"owner": "fixture-owner"}))

    day = date(2026, 11, 27)
    filtered = asyncio.run(api.performance(None, day, day, taskId="original", revision=3, user=None))
    assert Decimal(filtered["metrics"]["netRealizedPnl"]) == 8
    assert filtered["metrics"]["completedTradeCount"] == 1
    assert len(filtered["fills"]) == 2
    assert filtered["fills"][0]["attribution"]["execution"] == "automatic"
    assert filtered["fills"][0]["attribution"]["revision"] == 3
    empty = asyncio.run(api.performance(None, day, day, taskId="original", revision=4, user=None))
    assert empty["fills"] == []

    service.trader._orders_client._request.return_value = dict(response, reportingPolicy="paper_matched_only")
    matched = asyncio.run(api.performance(None, day, day, taskId="original", revision=3, user=None,
                                          matchedReporting=True))
    assert Decimal(matched["metrics"]["netRealizedPnl"]) == 6
    assert matched["fills"] == filtered["fills"]
    assert service.trader._orders_client._request.call_args.kwargs["params"] == {
        "include_account_scope": "true", "matched_reporting": "true",
    }


def test_task_save_enable_update_and_readback_through_http(monkeypatch):
    import sqlite3
    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.strategy_spec_service import copilot_automation_api as api
    from src.strategy_spec_service import copilot_automation

    @asynccontextmanager
    async def fixture_lock(*args):
        yield True

    monkeypatch.setattr(copilot_automation, "locked", fixture_lock)

    class SettingsRepository:
        session_factory = None

        def __init__(self):
            self.db = sqlite3.connect(":memory:", check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.execute("""CREATE TABLE copilot_trading_tasks (
                id TEXT PRIMARY KEY, owner TEXT, principal TEXT, revision INTEGER, enabled INTEGER,
                config_json TEXT, binding_json TEXT, runtime_json TEXT, deleted_at DOUBLE)""")

        async def execute(self, sql, args):
            return self.db.execute(sql, args)

        async def fetch_one(self, sql, args):
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

        async def fetch_all(self, sql, args):
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    repo = SettingsRepository()
    publish = AsyncMock()
    engine = Automation(SimpleNamespace(repository=repo, _event_publisher=SimpleNamespace(publish=publish)), None,
                        authority=SimpleNamespace())
    engine.account = AsyncMock(return_value=dict(accountId="paper", profileId="profile", environment="PAPER",
                                                 adapterId="ibkr_paper", nativeAccount="fixture"))
    engine.instrument = AsyncMock(return_value=dict(conId=12, secType="FUT", localSymbol="MNQZ6"))
    monkeypatch.setattr(api, "backend", lambda _: engine)
    monkeypatch.setattr(api, "authority", AsyncMock(return_value=dict(owner="fixture-owner")))
    app = FastAPI()
    app.dependency_overrides[api.get_current_user] = lambda: SimpleNamespace(username="fixture")
    app.include_router(api.router)
    with TestClient(app) as client:
        url = "/spec/copilot/automation/tasks"
        legacy_config = config().model_dump(exclude={"cooldownMinutes", "trailStop", "maxInitialStopPoints"})
        draft = client.post(url, params={"accountId": "paper"}, json=dict(revision=0, config=legacy_config))
        assert draft.status_code == 200 and not draft.json()["enabled"], draft.text
        item = draft.json()
        assert item["config"]["cooldownMinutes"] == 5
        assert item["config"]["trailStop"] is True
        repo.db.execute("UPDATE copilot_trading_tasks SET config_json=? WHERE id=?",
                        (json.dumps(legacy_config), item["id"]))
        restored = client.get(url).json()["items"][0]["config"]
        assert restored["cooldownMinutes"] == 5 and restored["trailStop"] is True
        assert restored["maxInitialStopPoints"] == 100
        location = f"{url}/{item['id']}"
        on = client.post(location + "/toggle", json=dict(revision=1, enabled=True))
        assert on.status_code == 200 and on.json()["enabled"], on.text
        assert on.json()["status"] == "waiting_session"
        conflict = client.put(location, params={"accountId": "paper"},
                              json=dict(revision=1, config=config().model_dump()))
        assert conflict.status_code == 409
        for invalid_limit in (0, -1, "65.25", True):
            invalid = client.put(location, params={"accountId": "paper"},
                                 json=dict(revision=2, enabled=True,
                                           config={**legacy_config, "maxInitialStopPoints": invalid_limit}))
            assert invalid.status_code == 422
        update = client.put(location, params={"accountId": "paper"},
                            json=dict(revision=2, enabled=True,
                                      config=config(start="07:30", end="17:00", cooldownMinutes=10,
                                                    trailStop=False, maxInitialStopPoints=65.25).model_dump()))
        assert update.status_code == 200 and update.json()["revision"] == 3, update.text
        readback = client.get(url).json()["items"][0]
        assert readback["config"]["start"] == "07:30" and readback["config"]["end"] == "17:00"
        assert readback["config"]["cooldownMinutes"] == 10
        assert readback["config"]["trailStop"] is False
        assert readback["config"]["maxInitialStopPoints"] == 65.25
        assert readback["enabled"] and readback["status"] == "waiting_session"
        assert client.delete(location, params={"revision": 2}).status_code == 409
        assert client.delete(location, params={"revision": 3}).status_code == 204
        assert client.get(url).json()["items"] == []
        assert client.post(location + "/toggle", json=dict(revision=4, enabled=True)).status_code == 404
        assert client.delete(location, params={"revision": 3}).status_code == 204
        assert publish.await_args.args[1] == {
            "username": "fixture", "operationId": item["id"], "automation": True, "taskChanged": True,
        }
        payload = dict(revision=0, requestId="c" * 32, enabled=True,
                       config=config(start="07:30", end="17:00").model_dump())
        active = client.post(url, params={"accountId": "paper"}, json=payload)
        assert active.status_code == 200 and active.json()["enabled"], active.text
        retry = client.post(url, params={"accountId": "paper"}, json=payload)
        assert retry.status_code == 200 and retry.json() == active.json(), retry.text


def test_task_configuration_serializes_revisions_in_mariadb():
    from fastapi import HTTPException
    from tests.mariadb_fixture import isolated_database
    from src.strategy_spec_service.copilot_automation_contract import TASKS, TaskToggle, TaskWrite
    from src.strategy_spec_service.repository import StrategySpecRepository

    async def run():
        async with isolated_database() as db:
            repo = StrategySpecRepository(db.session_factory())
            await repo.execute(TASKS)
            runtime = Automation(SimpleNamespace(repository=repo, _event_publisher=None), None,
                                 authority=SimpleNamespace())
            runtime.account = AsyncMock(return_value=dict(accountId="paper", profileId="profile", environment="PAPER",
                                                          adapterId="ibkr_paper", nativeAccount="fixture"))
            runtime.instrument = AsyncMock()
            task = await runtime.save("owner", "fixture", None, TaskWrite(revision=0, config=config()), "paper")
            row = await runtime.row(task["id"])
            results = await asyncio.gather(
                runtime.toggle(row, TaskToggle(revision=1, enabled=True)),
                runtime.toggle(row, TaskToggle(revision=1, enabled=True)),
                return_exceptions=True,
            )
            conflicts = [result for result in results if isinstance(result, HTTPException)]
            assert len(conflicts) == 1 and conflicts[0].status_code == 409
            assert (await runtime.row(task["id"]))["revision"] == 2
            runtime.push = AsyncMock()
            row = await runtime.row(task["id"])
            await runtime.update(row, {"revision": 2, "status": "waiting_session", "nextAt": 5, "qualifyAt": 10})
            runtime.push.assert_awaited_once_with("fixture", task["id"], revision=2,
                runtime={"status": "waiting_session", "nextAt": 5, "decision": None, "planState": None,
                         "planExpiresAt": None})
            await runtime.update(row, {"revision": 2, "status": "waiting_session", "nextAt": 5, "qualifyAt": 20})
            assert runtime.push.await_count == 1
            await runtime.delete("owner", task["id"], 2)
            removed = await runtime.row(task["id"])
            assert not removed["enabled"] and removed["revision"] == 3 and removed["deleted_at"]
            assert await runtime.tasks("owner") == []

    asyncio.run(run())


def test_scheduled_analysis_and_immediate_plan_use_native_handoff_with_mariadb(monkeypatch):
    from src.copilot_conditional_events import RUN_CHANGED, automation_run_identity
    from src.copilot_service.service import CopilotService
    from src.strategy_spec_service import copilot_automation
    from src.strategy_spec_service.copilot_automation_contract import TASKS, TaskToggle, TaskWrite
    from src.strategy_spec_service.copilot_conditional import consume_current_price
    from src.strategy_spec_service.copilot_current_price import CurrentPrice
    from src.strategy_spec_service.copilot_plans import SCHEMA
    from src.strategy_spec_service.repository import StrategySpecRepository
    from tests.mariadb_fixture import isolated_database

    async def run():
        async with isolated_database() as db:
            now = datetime.now(UTC)
            repo = StrategySpecRepository(db.session_factory())
            await repo.execute(TASKS)
            await repo.execute(SCHEMA)
            context = dict(schema="ati.copilot.context/1", contextHash="frozen",
                capturedAt=now.isoformat(), scope=dict(domain="chart", instrument="MNQ", timeframe="5m"),
                evidenceRefs=["trade", "history"], missingInputs=[], parts=[
                    dict(id="trade", kind="market.price", source="market-data", nativePath="/market/price/latest",
                         data=dict(price=100, symbol="MNQ", timestamp=now.isoformat(), sourceAgeSeconds=1,
                                   price_source="last", contractId=42)),
                    dict(id="history", kind="market.bars", source="market-data", nativePath="/market/history",
                         data=dict(items=[dict(low="97.5", high="110")], contractId=42)),
                ])
            inference = AsyncMock(return_value=dict(output=dict(
                proposal=dict(side="buy", trigger="immediate", entryPrice=100,
                              stopLossPrice="97.5", takeProfitPrices=[110]), watches=[]),
                usage={"total_tokens": 144}, model="fixture"))
            authority = SimpleNamespace(authorize=AsyncMock(return_value=dict(owner="owner", revision="v1", binding={})))
            contract = dict(symbol="MNQ", conId=42, secType="FUT", localSymbol="MNQZ6")
            market = SimpleNamespace(start_subscription=AsyncMock(return_value=SimpleNamespace(subscription_id="MNQ|bar_5m")),
                list_subscriptions=AsyncMock(return_value=[]))
            orders = SimpleNamespace(submit_order_intent=AsyncMock())
            trader = SimpleNamespace(repository=repo, _orders_client=orders,
                _event_publisher=None, _ensure_market_data_client=AsyncMock(return_value=market),
                _risk_client=SimpleNamespace(evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True))))

            async def submit(intent):
                assert intent["metadata"]["copilotExecutionBinding"]["accountId"] == "paper"
                operation = intent["intentId"].removeprefix("copilot-plan:")
                durable = await repo.fetch_one("SELECT state FROM strategy_copilot_plan_executions WHERE operation_id=?", (operation,))
                assert durable["state"] == "pending"
                return SimpleNamespace(order=dict(id=1, command_id=intent["intentId"], metrics_owner_id=intent["intentId"],
                    status="Submitted", order_type="LMT", side="BUY", symbol="MNQ", quantity=1,
                    position_effect="OPEN", contract_fingerprint="conid:42", adapter_order_id="fixture"))
            orders.submit_order_intent.side_effect = submit

            signals = SimpleNamespace(notify=Mock())
            runtime = Automation(trader, None, authority=authority, signals=signals)
            trader.copilot_automation = runtime
            runtime.account = AsyncMock(return_value=dict(accountId="paper", profileId="profile", environment="PAPER",
                                                          adapterId="ibkr_paper", nativeAccount="fixture"))
            runtime.instrument = AsyncMock(return_value=contract)
            runtime.calendar = AsyncMock(return_value=[
                dict(symbol="MNQ", sessionOpen=(now-timedelta(minutes=10)).isoformat(),
                     sessionClose=(now+timedelta(hours=1)).isoformat()),
            ])
            settings = TaskWrite(revision=0, config=config(autoExecute=True))
            task = await runtime.save("owner", "fixture", None, settings, "paper")
            task_id = task["id"]
            await runtime.toggle(await runtime.row(task_id), TaskToggle(revision=1, enabled=True))
            await runtime.turns.ensure_schema()

            worker = CopilotService(runtime.turns, SimpleNamespace(complete_with_receipt=inference), authority,
                                    context=SimpleNamespace(capture=AsyncMock(return_value=context)), concurrency=1)
            with monkeypatch.context() as clock:
                clock.setattr(copilot_automation, "schedule", lambda _config, _window, instant, _runtime:
                              ("session_open", instant, None))
                await runtime.advance(await runtime.row(task_id))
            turn = await runtime.turns.claim("fixture-worker")
            await worker._execute(turn, "fixture-worker")
            inference.assert_awaited_once()
            assert await runtime.turns.recent_sessions("owner") == []
            runs = await runtime.turns.automation_runs("owner", before=None, limit=1)
            assert len(runs["items"]) == 1 and runs["nextCursor"] is None
            run_record = runs["items"][0]
            assert run_record["taskId"] == task_id and run_record["state"] == "completed"
            assert run_record["recommendation"] == "IMMEDIATE" and run_record["tradePlans"][0]["entryPrice"] == "100"
            assert await runtime.turns.automation_run("other", turn["id"]) is None
            assert await runtime.turns.automation_run("owner", turn["id"]) == run_record
            assert await runtime.turns.automation_runs("owner", before=turn["id"], limit=1) == {
                "items": [], "nextCursor": None,
            }
            publisher = SimpleNamespace(publish=AsyncMock())
            assert [automation_run_identity(call.args[1]) for call in signals.notify.call_args_list
                    if call.args[0] == RUN_CHANGED] == [(turn["id"], "fixture")] * 3
            assert run_record["planMonitor"] == {"status": "unconfirmed"}
            before_arm = await runtime.row(task_id)
            trader._event_publisher = publisher
            publisher.publish.reset_mock()
            await runtime.advance(before_arm.copy())
            entry = await repo.fetch_one("SELECT * FROM strategy_copilot_plan_executions")
            assert entry is not None, (await runtime.row(task_id))["runtime_json"]
            assert entry["state"] == "conditional"
            operation = entry["operation_id"]
            await runtime.attach_plan_monitors("owner", [run_record])
            assert run_record["planMonitor"]["status"] == "waiting_price"
            assert run_record["planMonitor"]["expiresAt"] == entry["expires_at"]
            assert any(call.args[1].get("runId") == turn["id"] for call in publisher.publish.await_args_list)
            # Recover the committed monitor even if the runtime write was lost and the analysis window ended.
            await repo.execute("UPDATE copilot_trading_tasks SET runtime_json=? WHERE id=?",
                               (before_arm["runtime_json"], task_id))
            await repo.execute("UPDATE copilot_turns SET input_json=JSON_SET(input_json,'$._automation.deadline',0) WHERE id=?",
                               (turn["id"],))
            await runtime.advance(await runtime.row(task_id))
            recovered = json.loads((await runtime.row(task_id))["runtime_json"])
            assert recovered["operation"] == operation and recovered["status"] == "monitoring_plan"
            observed = CurrentPrice(datetime.now(UTC), Decimal("99.75"))
            await consume_current_price(trader, operation, ("MNQ", 42, "MNQZ6"), observed)
            await consume_current_price(trader, operation, ("MNQ", 42, "MNQZ6"), observed)
            orders.submit_order_intent.assert_awaited_once()
            assert (await repo.fetch_one("SELECT state FROM strategy_copilot_plan_executions"))["state"] == "started"
            await runtime.attach_plan_monitors("owner", [run_record])
            assert run_record["planMonitor"]["status"] == "submitted"

    asyncio.run(run())
