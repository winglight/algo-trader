from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.spec_runtime import (
    SpecRiskRuntimeRegistry, build_spec_runtime_record, evaluate_order_v2,
    evaluate_position_risk_v2,
)
from src.risk_service.state import RiskStateStore


WINDOWS = [{"sessionOpen": "2026-11-27T09:30:00-05:00", "sessionClose": "2026-11-27T13:00:00-05:00", "symbol": "MNQ"}]
NOW = datetime(2026, 11, 27, 17, 59, tzinfo=timezone.utc)


def record(*, windows=WINDOWS, enabled=True):
    return build_spec_runtime_record({
        "workflowId": "wf-session", "strategyId": "session-strategy", "specHash": "h-session",
        "metadata": {"symbols": ["MNQ"], "deploymentId": 10, "sessionWindows": windows},
        "riskManagementSpec": {"schemaVersion": "risk.v2", "riskSpecId": "risk-session", "enabled": True,
            "rules": {"position": [{"ruleId": "no-overnight", "type": "no_overnight_positions", "enabled": enabled,
                "params": {"noEntryBeforeCloseMinutes": 5, "forceCloseBeforeCloseMinutes": 1}}]}},
    })


def entry(rec, ts, **kwargs):
    return evaluate_order_v2(record=rec, symbol="MNQ", side=OrderSide.BUY,
        quantity=1, decision_trace_id="test", timestamp=ts, **kwargs)


def test_actual_early_close_cutoff_blocks_entry_exact_boundary():
    assert entry(record(), "2026-11-27T17:54:59Z").permitted
    assert not entry(record(), "2026-11-27T17:55:00Z").permitted


def test_no_entry_calendar_cannot_be_supplied_by_order_metadata():
    decision = entry(record(windows=None), "2026-11-27T16:00:00Z", metadata={"sessionWindows": WINDOWS})
    assert not decision.permitted
    assert decision.events[0].metrics["reasonCode"] == "SESSION_CALENDAR_MISSING"


def test_live_wall_clock_beats_old_signal_timestamp():
    assert not entry(record(), "2026-11-27T16:00:00Z", no_overnight_timestamp=NOW).permitted


def test_disabled_policy_does_not_change_entry():
    assert entry(record(windows=None, enabled=False), NOW).permitted


def test_account_block_remains_stricter():
    account = RiskEvent(rule_id="account-limit", symbol="MNQ", message="account limit",
        level=RiskEventLevel.CRITICAL, created_at=NOW,
        actions=(RiskAction(action=RiskActionType.BLOCK_ORDER, symbol="MNQ"),))
    decision = entry(record(), "2026-11-27T16:00:00Z", legacy_events=[account])
    assert not decision.permitted
    assert decision.events == (account,)


def test_original_entry_session_preserved_into_next_session():
    next_window = {"sessionOpen": "2026-11-30T09:30:00-05:00", "sessionClose": "2026-11-30T16:00:00-05:00", "symbol": "MNQ"}
    result = evaluate_position_risk_v2(record=record(windows=[*WINDOWS, next_window]),
        symbol="MNQ", quantity=-2, avg_cost=20000, market_price=20000,
        holding_seconds=100, position_opened_at="2026-11-27T15:00:00Z", timestamp="2026-11-30T15:00:00Z")
    assert result["action"]["quantity"] == 2
    assert result["metrics"]["sessionClose"] == "2026-11-27T18:00:00+00:00"


def test_mnq_night_entry_belongs_to_new_eth_session_not_previous_close():
    from src.risk_service.spec_runtime import no_overnight_state
    rec = record(windows=[
        {"symbol": "MNQ", "sessionOpen": "2026-11-03T23:00:00Z", "sessionClose": "2026-11-04T22:00:00Z"},
        {"symbol": "MNQ", "sessionOpen": "2026-11-04T23:00:00Z", "sessionClose": "2026-11-05T22:00:00Z"},
    ])
    rec.risk_management_spec.rules['position'][0]['params'] = {
        'noEntryBeforeCloseMinutes': 30, 'forceCloseBeforeCloseMinutes': 15}
    assert entry(rec, '2026-11-05T01:05:06Z').permitted
    _, state = no_overnight_state(rec, symbol='MNQ', timestamp='2026-11-05T01:05:13Z',
                                  position_entry='2026-11-05T01:05:07Z')
    assert state['forceCloseDue'] is False
    assert state['metrics']['sessionOpen'] == '2026-11-04T23:00:00+00:00'
    assert state['metrics']['forceCloseCutoff'] == '2026-11-05T21:45:00+00:00'


class Account:
    def __init__(self, quantity=1):
        self.quantity = quantity
        self.calls = 0
        self.unavailable = False

    async def fetch_positions(self, *, refresh=False):
        self.calls += 1
        if self.unavailable:
            raise RuntimeError("Account unavailable")
        return {"updated_at": datetime.now(timezone.utc).isoformat(), "positions": [
            {"symbol": "MNQ", "position": self.quantity, "avg_cost": 20000, "account": "DU1",
             "sec_type": "FUT", "exchange": "CME", "currency": "USD", "contract_id": 123,
             "local_symbol": "MNQZ6"}
        ] if self.quantity else []}


class Orders:
    def __init__(self, pending=False):
        self.pending = pending
        self.cancels = []
        self.submissions = []
        self.reject = False
        self.fail_cancel = False
        self.active_exit = False

    async def list_orders(self, params):
        if "status" not in params:
            filled = (await self.list_orders({"status": ["Filled"]}))["items"]
            active = (await self.list_orders({"status": ["Submitted"]}))["items"]
            if self.cancels and not self.pending:
                active.append({"id": 3, "symbol": "MNQ", "status": "Cancelled", "account": "DU1"})
            return {"items": [*filled, *active]}
        if params.get("status") == ["Filled"]:
            return {"items": [{"id": 1, "symbol": "MNQ", "side": "BUY", "quantity": 1,
                "filled_quantity": 1, "status": "Filled", "account": "DU1", "position_effect": "OPEN",
                "strategy": "spec-deployment:10", "contract_id": 123, "executed_at": "2026-11-27T15:00:00Z"}]}
        if params.get("order_source") == "risk":
            return {"items": [{"id": 7, "symbol": "MNQ", "side": "SELL", "account": "DU1",
                 "status": "Submitted", "contract_id": 123, "raw_payload": {"metadata": {"close_position": True}}}] if self.active_exit else []}
        return {"items": [{"id": 3, "symbol": "MNQ", "side": "BUY", "quantity": 1,
            "status": "Submitted", "account": "DU1", "position_effect": "OPEN",
            "strategy": "spec-deployment:10", "contract_id": 123}] if self.pending else []}

    async def cancel_order(self, **kwargs):
        self.cancels.append(kwargs)
        if self.fail_cancel:
            raise RuntimeError("cancel transport failed")
        return {"id": 3, "status": "PendingCancel"}

    async def submit_order(self, submission):
        self.submissions.append(submission)
        if self.reject:
            return {"id": len(self.submissions), "status": "Rejected", "filled_quantity": 0}
        self.active_exit = True
        return {"id": 7, "status": "Submitted"}


async def service(*, pending=False, enabled=True):
    registry = SpecRiskRuntimeRegistry()
    registry.register(record(enabled=enabled))
    account, orders = Account(), Orders(pending)
    store = RiskStateStore(position_epsilon=1e-6)
    risk = RiskService(RiskServiceSettings(alert_dedup_seconds=180), state_store=store,
        orders_client=orders, spec_runtime_registry=registry)
    risk.set_account_client(account)
    registry.records()[0].metadata["sessionCalendarSources"] = [{
        "symbol": "MNQ", "session": "RTH", "contractIdentity": {"conId": 123}}]
    async def calendar(record, symbol, timestamp):
        return WINDOWS
    risk.set_session_calendar_loader(calendar)
    risk._is_submission_market_open = lambda submission: (True, None)
    return risk, account, orders


@pytest.mark.asyncio
async def test_wall_clock_supervisor_works_without_price_and_without_ee():
    risk, account, orders = await service()
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.submissions) == 1
    assert orders.submissions[0].side is OrderSide.SELL
    assert orders.submissions[0].account == "DU1"
    assert orders.submissions[0].quantity == 1
    assert orders.submissions[0].raw_payload["metadata"]["runtime_exit_trigger_type"] == "risk"
    assert account.quantity == 1  # Submission is not a fill.
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.submissions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("at_cutoff", [False, True])
async def test_live_sweep_uses_clock_after_reading_new_position(monkeypatch, at_cutoff):
    from datetime import timedelta

    from src.risk_service import session_risk

    risk, _, orders = await service()
    rec = risk._spec_runtime_registry.records()[0]
    observed_at = NOW if at_cutoff else datetime(2026, 11, 27, 16, tzinfo=timezone.utc)
    opened_at = observed_at - timedelta(seconds=2)
    clock_time = observed_at - timedelta(seconds=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock_time.astimezone(tz)

    async def strategy_positions(symbol):
        nonlocal clock_time
        clock_time = observed_at
        return {"schemaVersion": "strategy-positions.v1", "positions": [{
            "account": "DU1", "symbol": symbol, "contractId": 123,
            "ownerId": "spec-deployment:10", "workflowId": rec.workflow_id,
            "specHash": rec.spec_hash, "side": "LONG", "quantity": 1,
            "avgCost": 20000, "strategyName": "Synthetic session strategy",
            "positionId": "new-position", "openedAt": opened_at.isoformat(),
            "entryLinks": [{"order_id": "1", "quantity": "1"}],
        }]}

    monkeypatch.setattr(session_risk, "datetime", Clock)
    orders.strategy_positions = strategy_positions
    await risk.enforce_no_overnight_positions()

    if at_cutoff:
        assert len(orders.submissions) == 1
        assert "position must be flattened by its exchange session cutoff" in orders.submissions[0].notes
    else:
        assert not orders.submissions


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["in_session", "at_cutoff", "persistent_future", "explicit_observation"])
async def test_live_session_sweep_observes_clock_after_calendar_await(monkeypatch, scenario):
    from datetime import timedelta

    from src.risk_service import session_risk

    risk, _, orders = await service()
    rec = risk._spec_runtime_registry.records()[0]
    observed_at = NOW if scenario == "at_cutoff" else datetime(2026, 11, 27, 16, tzinfo=timezone.utc)
    opened_at = observed_at - timedelta(seconds=1)
    clock_time = observed_at - timedelta(seconds=2)
    explicit = clock_time if scenario == "explicit_observation" else None
    calendar_calls = 0

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock_time.astimezone(tz)

    async def strategy_positions(symbol):
        return {"schemaVersion": "strategy-positions.v1", "positions": [{
            "account": "DU1", "symbol": symbol, "contractId": 123,
            "ownerId": "spec-deployment:10", "workflowId": rec.workflow_id,
            "specHash": rec.spec_hash, "side": "LONG", "quantity": 1,
            "avgCost": 20000, "strategyName": "Synthetic session strategy",
            "positionId": "new-position", "openedAt": opened_at.isoformat(),
            "entryLinks": [{"order_id": "1", "quantity": "1"}],
        }]}

    async def load_calendar(record, symbol, timestamp):
        nonlocal calendar_calls, clock_time
        calendar_calls += 1
        if calendar_calls == 2 and scenario != "persistent_future":
            clock_time = observed_at
        return WINDOWS

    monkeypatch.setattr(session_risk, "datetime", Clock)
    orders.strategy_positions = strategy_positions
    risk.set_session_calendar_loader(load_calendar)
    await risk.enforce_no_overnight_positions(explicit)

    assert calendar_calls == 2
    if scenario == "in_session":
        assert not orders.submissions
    else:
        assert len(orders.submissions) == 1
        reason = ("position must be flattened by its exchange session cutoff" if scenario == "at_cutoff"
                  else "position entry is later than the current risk observation")
        assert reason in orders.submissions[0].notes


@pytest.mark.asyncio
async def test_fixed_clock_liquidates_without_broker_calendar_or_price():
    risk, account, orders = await service()
    rec = risk._spec_runtime_registry.records()[0]
    rec.risk_management_spec.rules['position'][0]['params'] = {
        'noEntryBeforeCloseMinutes': 30, 'forceCloseBeforeCloseMinutes': 15,
        'fixedSession': {'timezone': 'America/New_York', 'open': '09:30',
                         'close': '16:00', 'weekdays': [0, 1, 2, 3, 4]}}
    rec.metadata.pop('sessionWindows', None)
    rec.metadata.pop('sessionCalendarSources', None)
    async def unavailable(*args):
        pytest.fail('Fixed session must not request a broker calendar')
    risk.set_session_calendar_loader(unavailable)
    cutoff = datetime(2026, 11, 27, 20, 45, tzinfo=timezone.utc)
    await risk.enforce_no_overnight_positions(cutoff)
    assert rec.metadata['sessionCalendarStatus'] == 'fixed_clock'
    assert len(orders.submissions) == 1
    assert orders.submissions[0].quantity == 1
    assert orders.submissions[0].side is OrderSide.SELL


@pytest.mark.asyncio
async def test_cancel_ack_and_refreshed_position_required_before_close():
    risk, account, orders = await service(pending=True)
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.cancels) == 1
    assert not orders.submissions
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.cancels) == 1
    assert not orders.submissions
    orders.pending = False
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.submissions) == 1
    assert account.calls >= 3


@pytest.mark.asyncio
async def test_failed_cancel_keeps_exit_pending_and_observable():
    risk, account, orders = await service(pending=True)
    orders.fail_cancel = True
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions
    assert any(log["event"] == "risk.no_overnight.cancel_failed" for log in risk._exit_logs)


@pytest.mark.asyncio
async def test_rejected_close_is_retried_and_never_counted_as_flat():
    risk, account, orders = await service()
    orders.reject = True
    await risk.enforce_no_overnight_positions(NOW)
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.submissions) == 2
    assert account.quantity == 1
    assert all(order["status"] == "Rejected" for order in risk._exit_orders)


@pytest.mark.asyncio
async def test_restart_uses_filled_owner_and_existing_exit_order():
    risk, account, orders = await service()
    orders.active_exit = True
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions
    position = (await risk._state_store.list_positions())[0]
    owner, opened = await risk._session_risk_supervisor._position_owner(position, [])
    assert owner.strategy_id == "session-strategy"
    assert opened == datetime(2026, 11, 27, 15, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_account_unavailable_prevents_stale_quantity_close():
    risk, account, orders = await service()
    account.unavailable = True
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions
    assert any(log["event"] == "risk.no_overnight.position_unavailable" for log in risk._exit_logs)


@pytest.mark.asyncio
async def test_disabled_policy_never_cancels_or_closes():
    risk, account, orders = await service(pending=True, enabled=False)
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.cancels and not orders.submissions


@pytest.mark.asyncio
@pytest.mark.parametrize("session,expected_orders", [("RTH", 1), ("ETH", 0)])
async def test_selected_broker_calendar_drives_actual_supervisor(session, expected_orders):
    from src.risk_service.session_calendar import BrokerSessionCalendar
    class Broker:
        async def request_session_calendar(self,contract,**kwargs):
            assert contract['conId'] == 123
            return [dict(symbol='MNQ',date='2026-11-27',session=kwargs['session'],
                startTime='2026-11-27T14:30:00+00:00',sessionOpen='2026-11-27T14:30:00+00:00',
                sessionClose='2026-11-27T18:00:00+00:00' if kwargs['session']=='RTH' else '2026-11-27T22:00:00+00:00')]
    risk, _, orders = await service()
    rec = risk._spec_runtime_registry.records()[0]
    rec.metadata.pop("sessionWindows")
    rec.metadata["sessionCalendarSources"] = [{"symbol": "MNQ", "session": session,
                                               "contractIdentity": {"conId": 123}}]
    risk.set_session_calendar_loader(BrokerSessionCalendar(Broker()))
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.submissions) == expected_orders
    assert rec.metadata["sessionCalendarStatus"] == "broker_confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("at_cutoff", [False, True])
@pytest.mark.parametrize("native_projection", [False, True])
async def test_registration_reload_between_calendar_and_owner_resolution(at_cutoff, native_projection):
    """The MNQ incident: a fresh SPEC object has no process-local calendar."""
    from copy import deepcopy
    risk, account, orders = await service()
    original = risk._spec_runtime_registry.records()[0]
    fresh = deepcopy(original)
    fresh.metadata.pop("sessionWindows")
    fetch = account.fetch_positions

    async def reload_after_calendar(**kwargs):
        payload = await fetch(**kwargs)
        if account.calls == 2:
            # Another position/entry worker reloads the authoritative SPEC
            # after this sweep's calendar refresh, before it resolves ownership.
            assert original.metadata["sessionCalendarStatus"] == "broker_confirmed"
            risk._spec_runtime_registry.register(fresh)
        return payload

    account.fetch_positions = reload_after_calendar
    if native_projection:
        async def strategy_positions(symbol):
            return {"schemaVersion": "strategy-positions.v1", "positions": [{
                "account": "DU1", "symbol": "MNQ", "contractId": 123,
                "ownerId": "spec-deployment:10", "workflowId": fresh.workflow_id,
                "specHash": fresh.spec_hash, "side": "LONG", "quantity": 1,
                "avgCost": 20000, "strategyName": "Synthetic session strategy",
                "positionId": "synthetic-lifecycle", "openedAt": "2026-11-27T15:00:00Z",
                "entryLinks": [{"order_id": "1", "quantity": "1"}]}]}
        orders.strategy_positions = strategy_positions
    observed_at = NOW if at_cutoff else datetime(2026, 11, 27, 16, tzinfo=timezone.utc)
    assert entry(original, observed_at).permitted is (not at_cutoff)
    await risk.enforce_no_overnight_positions(observed_at)
    assert len(orders.submissions) == (1 if at_cutoff else 0)
    assert fresh.metadata["sessionCalendarStatus"] == "broker_confirmed"
    if at_cutoff:
        assert "calendar is missing" not in orders.submissions[0].notes


@pytest.mark.asyncio
async def test_broker_failure_invalidates_previous_session_evidence():
    risk, _, orders = await service()
    rec = risk._spec_runtime_registry.records()[0]
    rec.metadata["sessionCalendarSources"] = [{"symbol": "MNQ", "session": "RTH",
                                               "contractIdentity": {"conId": 123}}]
    async def broken(*args):
        raise RuntimeError("broker unavailable")
    risk.set_session_calendar_loader(broken)
    await risk.refresh_session_calendar(rec, "MNQ", NOW)
    assert not entry(rec, "2026-11-27T16:00:00Z").permitted
    assert any(log["event"] == "risk.no_overnight.calendar_unavailable" for log in risk._exit_logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate_workflow", [False, True])
async def test_entry_http_route_uses_registered_calendar_and_actual_clock(monkeypatch, duplicate_workflow):
    from types import SimpleNamespace
    from src.risk_service.routes import evaluation
    from src.risk_service.schemas import OrderEvaluationPayload
    from ati_shared_sdk.common.risk_api import OrderEvaluationRequest
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(evaluation, "datetime", Clock)
    risk, _, _ = await service()
    rec = risk._spec_runtime_registry.records()[0]
    if duplicate_workflow:
        from copy import deepcopy
        other = deepcopy(rec)
        other.metadata["deploymentId"] = 20
        risk._spec_runtime_registry.register(other)
    payload = OrderEvaluationPayload.model_validate(OrderEvaluationRequest.model_validate({
        "symbol": "MNQ", "side": "BUY", "quantity": 1,
        "workflowId": rec.workflow_id, "strategyId": rec.strategy_id, "specHash": rec.spec_hash,
        "deploymentId": rec.metadata["deploymentId"],
        "timestamp": "2026-11-27T16:00:00Z",  # An old allowed signal cannot bypass the cutoff.
        "riskManagementSpec": rec.risk_management_spec.model_dump(by_alias=True),
        "metadata": {"sessionWindows": [{"sessionOpen": "2026-11-27T00:00:00Z", "sessionClose": "2026-12-01T00:00:00Z"}]},
    }).model_dump(by_alias=True))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        risk_service=risk, spec_runtime_registry=risk._spec_runtime_registry)))
    result = await evaluation.evaluate_order(payload, request)
    assert not result.permitted
    assert result.events[0].metrics["sessionClose"] == "2026-11-27T18:00:00+00:00"


@pytest.mark.asyncio
async def test_uncertain_close_reuses_existing_queue_command():
    from ati_shared_sdk.common.strategy_orders_api import OrdersClientUnavailable
    risk, _, orders = await service()
    calls = []
    async def uncertain(submission):
        calls.append(submission.command_id)
        raise OrdersClientUnavailable("unavailable")
    orders.submit_order = uncertain
    await risk.enforce_no_overnight_positions(NOW)
    await risk.enforce_no_overnight_positions(NOW)
    assert len(risk._order_queue) == 1
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.asyncio
async def test_multiaccount_same_symbol_close_uses_exact_account_quantity():
    risk, account, orders = await service()
    fetch = account.fetch_positions
    async def both_accounts(**kwargs):
        payload = await fetch(**kwargs)
        payload["positions"].append({**payload["positions"][0], "account": "DU2", "position": 2})
        return payload
    account.fetch_positions = both_accounts
    list_orders = orders.list_orders
    async def both_fills(params):
        payload = await list_orders(params)
        if params.get("status") == ["Filled"]:
            payload["items"].append({**payload["items"][0], "account": "DU2", "quantity": 2, "filled_quantity": 2})
        return payload
    orders.list_orders = both_fills
    await risk.enforce_no_overnight_positions(NOW)
    assert [(order.account, order.quantity) for order in orders.submissions] == [("DU1", 1), ("DU2", 2)]


def test_selected_eth_bounds_are_not_overridden_by_generic_rth_gate():
    from datetime import timedelta
    from types import SimpleNamespace
    risk = RiskService()
    risk._is_submission_market_open = lambda submission: (False, None)
    now = datetime.now(timezone.utc)
    pending = SimpleNamespace(submission=object(), event=SimpleNamespace(metrics={
        "risk_rule_type": "no_overnight_positions", "sessionOpen": (now-timedelta(hours=1)).isoformat(),
        "sessionClose": (now+timedelta(minutes=1)).isoformat(),
    }))
    assert risk._session_exit_market_open(pending) == (True, None)


@pytest.mark.asyncio
async def test_missing_broker_provider_rejects_raw_registered_windows():
    risk, _, _ = await service()
    rec = risk._spec_runtime_registry.records()[0]
    risk.set_session_calendar_loader(None)
    await risk.refresh_session_calendar(rec, "MNQ", NOW)
    assert rec.metadata["sessionWindows"] == []
    assert not entry(rec, "2026-11-27T16:00:00Z").permitted


@pytest.mark.asyncio
async def test_missing_qualified_fill_does_not_claim_different_futures_expiry():
    risk, _, orders = await service()
    list_orders = orders.list_orders
    async def wrong_contract(params):
        result = await list_orders(params)
        return {"items": [{**item, "contract_id": 999} for item in result["items"]]}
    orders.list_orders = wrong_contract
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions
    assert any(log["event"] == "risk.no_overnight.attribution_unavailable" for log in risk._exit_logs)


@pytest.mark.asyncio
async def test_disappearance_from_active_orders_is_not_cancel_confirmation():
    risk, _, orders = await service(pending=True)
    await risk.enforce_no_overnight_positions(NOW)
    orders.pending = False
    list_orders = orders.list_orders
    async def omit_terminal(params):
        result = await list_orders(params)
        return {"items": [item for item in result["items"] if item.get("id") != 3]}
    orders.list_orders = omit_terminal
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions
    assert any(log["event"] == "risk.no_overnight.cancel_pending" for log in risk._exit_logs)


def test_reused_broker_id_cannot_confirm_different_persisted_order():
    from src.risk_service.session_risk import NoOvernightPositionSupervisor
    assert not NoOvernightPositionSupervisor._same_order(
        {"id": 1, "adapter_order_id": "7", "status": "Cancelled"},
        {"id": 3, "adapter_order_id": "7", "status": "Submitted"},
    )


@pytest.mark.asyncio
async def test_other_expiry_close_order_does_not_suppress_this_contract():
    risk, _, orders = await service()
    orders.active_exit = True
    list_orders = orders.list_orders
    async def other_expiry(params):
        result = await list_orders(params)
        return {"items": [{**item, "contract_id": 999} if item.get("id") == 7 else item
                          for item in result["items"]]}
    orders.list_orders = other_expiry
    await risk.enforce_no_overnight_positions(NOW)
    assert len(orders.submissions) == 1
    assert orders.submissions[0].contract_fingerprint == "conid:123"


@pytest.mark.asyncio
async def test_incomplete_fill_ledger_does_not_claim_position_owner():
    risk, _, orders = await service()
    list_orders = orders.list_orders
    async def incomplete(params):
        result = await list_orders(params)
        if "status" not in params:
            result["items"].append({"id": 2, "symbol": "MNQ", "side": "SELL", "quantity": 1,
                "filled_quantity": 1, "status": "Filled", "account": "DU1", "contract_id": 123,
                "position_effect": "CLOSE", "executed_at": "2026-11-27T16:00:00Z"})
        return result
    orders.list_orders = incomplete
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions
    assert any(log["event"] == "risk.no_overnight.attribution_unavailable" for log in risk._exit_logs)


def test_overdue_position_can_close_in_current_eth_session():
    from datetime import timedelta
    from types import SimpleNamespace
    risk = RiskService()
    risk._is_submission_market_open = lambda submission: (False, None)
    now = datetime.now(timezone.utc)
    pending = SimpleNamespace(submission=object(), event=SimpleNamespace(metrics={
        "risk_rule_type": "no_overnight_positions", "sessionOpen": (now-timedelta(days=2)).isoformat(),
        "sessionClose": (now-timedelta(days=1)).isoformat(),
        "executionSessionOpen": (now-timedelta(hours=1)).isoformat(),
        "executionSessionClose": (now+timedelta(minutes=30)).isoformat(),
    }))
    assert risk._session_exit_market_open(pending) == (True, None)


@pytest.mark.asyncio
async def test_missing_tracked_stop_cannot_trigger_unbarriered_cancel_and_close():
    from src.risk_service.service import _ProtectiveStopState
    from ati_shared_sdk.common.risk.engine import PositionRiskContext
    risk, _, orders = await service()
    rec = risk._spec_runtime_registry.records()[0]
    context = PositionRiskContext(symbol="MNQ", account="DU1", quantity=1, avg_cost=20000)
    risk._protective_stops[risk._protective_stop_key(record=rec, context=context)] = _ProtectiveStopState(
        symbol="MNQ", account="DU1", side=OrderSide.SELL, quantity=1, stop_price=19900,
        client_order_id="missing-stop", order_id=999, submitted_at=NOW, updated_at=NOW)
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions and not orders.cancels
    assert any(log["event"] == "risk.no_overnight.protection_unavailable" for log in risk._exit_logs)


@pytest.mark.asyncio
async def test_shared_net_position_never_closes_another_strategys_share():
    risk, account, orders = await service()
    account.quantity = 2
    list_orders = orders.list_orders
    async def mixed_owners(params):
        result = await list_orders(params)
        if "status" not in params:
            result["items"].append({"id": 9, "symbol": "MNQ", "side": "BUY", "quantity": 1,
                "filled_quantity": 1, "status": "Filled", "account": "DU1", "contract_id": 123,
                "position_effect": "OPEN", "strategy": "manual-other-strategy",
                "executed_at": "2026-11-27T16:00:00Z"})
        return result
    orders.list_orders = mixed_owners
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.submissions
    assert any(log["event"] == "risk.no_overnight.ownership_ambiguous" for log in risk._exit_logs)


@pytest.mark.asyncio
async def test_exact_deployment_owner_wins_over_shared_package_identity():
    risk, _, orders = await service(pending=True)
    original = risk._spec_runtime_registry.records()[0]
    newer = record()
    newer.workflow_id = "wf-other"
    newer.spec_hash = "hash-newer"
    newer.activated_at = "2027-01-01T00:00:00Z"
    newer.metadata["deploymentId"] = 20
    newer.metadata["sessionCalendarSources"] = original.metadata["sessionCalendarSources"]
    risk._spec_runtime_registry.register(newer)
    order = {"symbol": "MNQ", "account": "DU1", "status": "Submitted", "contract_id": 123,
             "strategy": original.strategy_id, "metrics_owner_id": "spec-deployment:10", "deployment_id": 10}
    supervisor = risk._session_risk_supervisor
    assert supervisor._resolve_order_owner(order, "MNQ").key == original.key
    assert supervisor._entry_belongs_to_record(order, original, "MNQ", "DU1")
    assert not supervisor._entry_belongs_to_record(order, newer, "MNQ", "DU1")
    assert supervisor._resolve_order_owner({**order, "deployment_id": 20}, "MNQ") is None


@pytest.mark.asyncio
async def test_other_expiry_protection_is_not_cancelled_for_this_close():
    risk, _, orders = await service()
    list_orders = orders.list_orders
    async def with_other_protection(params):
        result = await list_orders(params)
        if params.get("status") != ["Filled"]:
            result["items"].append({"id": 888, "symbol": "MNQ", "account": "DU1", "side": "SELL",
                "status": "Submitted", "contract_id": 999, "strategy": "spec-deployment:10",
                "order_source": "risk", "position_effect": "CLOSE", "protective_stop": True,
                "raw_payload": {"metadata": {"close_position": True}}})
        return result
    orders.list_orders = with_other_protection
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.cancels
    assert len(orders.submissions) == 1
    assert orders.submissions[0].contract_fingerprint == "conid:123"


@pytest.mark.asyncio
async def test_missing_pending_order_contract_blocks_instead_of_cancelling_wider_scope():
    risk, _, orders = await service(pending=True)
    list_orders = orders.list_orders
    async def missing_contract(params):
        result = await list_orders(params)
        for item in result["items"]:
            if item.get("id") == 3:
                item.pop("contract_id", None)
        return result
    orders.list_orders = missing_contract
    await risk.enforce_no_overnight_positions(NOW)
    assert not orders.cancels and not orders.submissions
    assert any(log["event"] == "risk.no_overnight.order_contract_unavailable" for log in risk._exit_logs)


@pytest.mark.asyncio
async def test_disabled_sibling_keeps_bare_package_ownership_ambiguous():
    risk, _, _ = await service()
    enabled = risk._spec_runtime_registry.records()[0]
    disabled = record(enabled=False)
    disabled.workflow_id = "wf-disabled"
    disabled.spec_hash = "hash-disabled"
    disabled.metadata["deploymentId"] = 20
    risk._spec_runtime_registry.register(disabled)
    owner = risk._session_risk_supervisor._resolve_order_owner(
        {"symbol": "MNQ", "strategy": enabled.strategy_id}, "MNQ")
    assert owner is None


@pytest.mark.asyncio
async def test_disabled_rule_waits_for_actual_discovery_or_new_enabled_policy():
    risk, account, orders = await service(enabled=False)
    await risk.enforce_no_overnight_positions(NOW)
    calls = account.calls
    await risk.enforce_no_overnight_positions(NOW)
    assert account.calls == calls
    rec = record(enabled=True)
    rec.metadata["sessionCalendarSources"] = [{"symbol": "MNQ", "session": "RTH",
                                               "contractIdentity": {"conId": 123}}]
    risk._spec_runtime_registry.register(rec)
    await risk.enforce_no_overnight_positions(NOW)
    assert account.calls > calls
    assert len(orders.submissions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["conId", "contractId", "con_id", "contract_id"])
async def test_qualified_calendar_source_contract_id_aliases(alias):
    risk, _, _ = await service()
    rec = risk._spec_runtime_registry.records()[0]
    rec.metadata["sessionCalendarSources"] = [{"symbol": "MNQ", "session": "RTH",
                                               "contractIdentity": {alias: 123}}]
    order = {"symbol": "MNQ", "account": "DU1", "contract_id": 123,
             "strategy": "spec-deployment:10", "position_effect": "OPEN"}
    assert risk._session_risk_supervisor._entry_belongs_to_record(order, rec, "MNQ", "DU1")


@pytest.mark.asyncio
async def test_session_cancel_uses_one_identifier_and_retries_failed_rpc():
    risk, account, orders = await service(pending=True)
    rows = [{"id": 3, "client_order_id": "entry-3", "adapter_order_id": "native-3",
        "symbol": "MNQ", "side": "BUY", "quantity": 1, "status": "Submitted",
        "account": "DU1", "position_effect": "OPEN", "strategy": "spec-deployment:10", "contract_id": 123}]
    supervisor = risk._session_risk_supervisor
    orders.fail_cancel = True
    for _ in range(2):
        assert not await supervisor.cancel_entries(record(), symbol="MNQ", account="DU1",
                                                   contract_id=123, orders=rows)
    assert orders.cancels == [{"id": 3, "reason": "no_overnight_positions"}] * 2
    assert not supervisor._cancel_requested
    assert not orders.submissions
