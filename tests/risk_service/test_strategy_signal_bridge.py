"""Offline production wiring and admission tests for strategy signal batches.

Only the Account/Orders transports and exchange-hours clock are substituted;
the admission bridge, position attribution, canonical Risk evaluator, shared EE
engine, state receipts, and close-order construction are the production code.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.risk.engine import PositionRiskContext
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.spec_runtime import (
    SpecEEStateStore,
    SpecRiskRuntimeRegistry,
    build_spec_runtime_record,
)
from src.risk_service.state import RiskStateStore


class _AccountClient:
    def __init__(self, positions):
        self.positions = positions
        self.calls = 0
        self.unavailable = False

    async def fetch_positions(self, *, refresh):
        await asyncio.sleep(0)  # Real Account I/O yields to concurrent batches.
        assert refresh is True
        self.calls += 1
        if self.unavailable:
            raise RuntimeError("offline simulated Account snapshot failure")
        return {"positions": deepcopy(self.positions)}


class _OrdersClient:
    def __init__(self, items):
        self.items = items
        self.submissions = []
        self.cancellations = []

    async def spec_exit_admission_capability(self):
        return {"supported": True, "version": "v1"}

    async def get_order_for_spec_exit(self, order_id, scope):
        from ati_shared_sdk.common.strategy_orders_api import OrdersClientResponseError
        from src.orders.routes.orders import _strip_account_fields
        item = next((value for value in self.items if value.get("id") == order_id), None)
        if item is None or item.get("account") != scope["expected_account"]:
            raise OrdersClientResponseError(404, "Order not found")
        if item.get("deployment_id") not in (None, scope["expected_deployment_id"]):
            raise OrdersClientResponseError(404, "Order not found")
        if item.get("contract_id") not in (None, scope.get("expected_contract_id")):
            raise OrdersClientResponseError(404, "Order not found")
        result = _strip_account_fields(deepcopy(item))
        result["scopeVerified"] = "spec-exit.v1"
        return result

    async def list_orders(self, params):
        await asyncio.sleep(0)
        items = self.items
        if params.get("command_id"):
            items = [item for item in items if item.get("command_id") == params["command_id"]]
        if params.get("status"):
            items = [item for item in items if item.get("status") in params["status"]]
        page, size = params.get("page", 1), params.get("page_size", 100)
        return {"items": deepcopy(items[(page - 1) * size:page * size]), "total": len(items)}

    async def submit_order(self, submission):
        await asyncio.sleep(0)
        existing = next((item for item in self.items if item.get("command_id") == submission.command_id), None)
        if existing is not None:
            return existing
        self.submissions.append(submission)
        record = {"id": 100 + len(self.submissions), "status": "Submitted",
                  "symbol": submission.symbol, "account": submission.account,
                  "command_id": submission.command_id, "side": str(submission.side),
                  "position_effect": "CLOSE", "spec_exit_dispatch_state": "ORDER_KNOWN",
                  "raw_payload": submission.raw_payload, "deployment_id": submission.deployment_id,
                  "contract_id": 987, "local_symbol": submission.local_symbol}
        self.items.append(record)
        return record

    async def cancel_order(self, **payload):
        await asyncio.sleep(0)
        self.cancellations.append(payload)
        return {"id": payload.get("id"), "status": "Cancelled"}


def _runtime(*, scope="any_route", policy="close_only", reverse_enabled=True,
             runtime_kind="non_ml", protection=False):
    layers = {
        "risk": [], "profit": [],
        "state": [{"ruleId": "reverse_signal.reduce_then_close", "type": "reverseSignal",
                   "layer": "state", "enabled": reverse_enabled,
                   "params": {"policy": policy, "ownershipScope": scope}}],
    }
    if protection:
        layers["risk"] = [{"ruleId": "hard_stop.fixed_points", "type": "hardStop",
                           "layer": "risk", "enabled": True,
                           "params": {"mode": "fixed_points", "unit": "points", "value": 5,
                                      "orderType": "stop_market"}}]
        layers["profit"] = [{"ruleId": "take_profit.rr", "type": "takeProfit", "layer": "profit",
                             "enabled": True, "params": {"mode": "rr", "rr": 2,
                                                          "orderType": "limit"}}]
    return build_spec_runtime_record({
        "workflowId": "wf-signal-bridge", "strategyId": "strategy-signal-bridge",
        "specHash": "hash-signal-bridge",
        "metadata": {"deploymentId": 38, "symbolOverride": "MNQ", "runtimeKind": runtime_kind},
        "exitEngineSpec": {
            "schemaVersion": "ee.v2", "eeSpecId": "ee.signal-bridge", "enabled": True,
            "mode": "strategy_first", "strategyEESpec": {
                "scope": "strategy_position", "runtime": {"timeframe": "5m"},
                "arbitration": {"decisionPolicy": "highest_priority",
                                "oneCloseActionPerEvaluation": True,
                                "profitLayerMayOnlyTightenRisk": True},
                "layers": layers,
            },
        },
    })


async def _fixture(monkeypatch, *, quantity=4, price=100, **runtime_options):
    now = datetime.now(timezone.utc)
    opened_at = now - timedelta(minutes=30)
    positions = [{"symbol": "MNQ", "position": quantity, "avg_cost": 100,
                  "account": "DU123", "contract_id": 987, "local_symbol": "MNQZ6",
                  "sec_type": "FUT", "exchange": "CME", "currency": "USD"}]
    account = _AccountClient(positions)
    orders = _OrdersClient([{
        "id": 41, "symbol": "MNQ", "account": "DU123", "contract_id": 987,
        "local_symbol": "MNQZ6", "side": "BUY" if quantity > 0 else "SELL",
        "quantity": abs(quantity), "filled_quantity": abs(quantity), "status": "Filled",
        "position_effect": "OPEN", "strategy": "strategy-signal-bridge", "deployment_id": 38,
        "executed_at": opened_at.isoformat(), "routeKey": "entry-route",
        "routeEpisodeId": "entry-episode",
    }])
    state = RiskStateStore(position_epsilon=1e-6)
    await state.update_positions({"positions": positions})
    await state.update_price({"symbol": "MNQ", "last": price, "contract_id": 987,
                              "local_symbol": "MNQZ6", "timestamp": now.isoformat()})
    record = _runtime(**runtime_options)
    registry = SpecRiskRuntimeRegistry()
    registry.register(record)
    ee_state = SpecEEStateStore()
    service = RiskService(RiskServiceSettings(), orders_client=orders,
                          state_store=state, spec_runtime_registry=registry,
                          spec_ee_state_store=ee_state)
    service._account_client = account
    service._redis_manager = _MemoryRedis()
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    payload = {
        "workflowId": record.workflow_id, "strategyId": record.strategy_id,
        "specHash": record.spec_hash, "deploymentId": 38, "symbol": "MNQ", "contractId": 987,
        "marketTimestamp": now.isoformat(), "marketTimeframe": "5m", "isBarClose": True,
        "marketBar": {"symbol": "MNQ", "open": 100, "high": max(101, price), "low": min(99, price),
                      "close": price, "start": (now - timedelta(minutes=5)).isoformat(),
                      "end": now.isoformat(), "is_closed": True, "timeframe": "5m"},
        "signals": [{"signalId": "reverse-1", "action": "SELL" if quantity > 0 else "BUY",
                     "routeKey": "entry-route", "routeEpisodeId": "next-episode",
                     "timestamp": now.isoformat()}],
    }
    return SimpleNamespace(service=service, account=account, orders=orders, state=state,
                           ee_state=ee_state, record=record, payload=payload, opened_at=opened_at)


def _only_result(response):
    assert len(response["results"]) == 1
    return response["results"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity,action,side", [(4, "SELL", "SELL"), (-4, "BUY", "BUY"),
                                                  (4, "EXIT_LONG", "SELL"),
                                                  (-4, "EXIT_SHORT", "BUY")])
async def test_bridge_reaches_real_canonical_position_ee_and_orders(monkeypatch, quantity, action, side):
    f = await _fixture(monkeypatch, quantity=quantity)
    f.payload["signals"][0]["action"] = action
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "evaluated_by_position_ee"
    assert _only_result(response)["disposition"] == "consumed"
    assert len(response["events"]) == 1
    assert f.account.calls >= 1
    assert len(f.orders.submissions) == 1
    order = f.orders.submissions[0]
    assert order.ee_rule_id == "reverse_signal.reduce_then_close"
    assert order.quantity == abs(quantity)
    assert order.side.value == side
    assert order.position_effect == "CLOSE"
    assert order.deployment_id == 38
    assert order.workflow_id == "wf-signal-bridge"
    assert order.raw_payload["metadata"]["reduce_only"] is True
    assert order.raw_payload["metadata"]["close_position"] is True
    assert order.raw_payload["metadata"]["expected_position_opened_at"] == f.opened_at.isoformat()


@pytest.mark.asyncio
async def test_duplicate_same_bar_and_concurrent_batches_have_one_canonical_close(monkeypatch):
    f = await _fixture(monkeypatch)
    another = deepcopy(f.payload)
    another["signals"][0]["signalId"] = "retry-with-new-signal-id"
    replies = await asyncio.gather(f.service.evaluate_strategy_signals(f.payload),
                                   f.service.evaluate_strategy_signals(another))
    assert sum(len(reply["events"]) for reply in replies) >= 1
    assert len(f.orders.submissions) == 1
    contexts = list(f.ee_state._states.values())
    assert len(contexts) == 1
    assert len(contexts[0].orders["strategySignalReceipts"]) == 1
    assert (await f.service.evaluate_strategy_signals(f.payload))["events"] == []
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("price,expected_rule", [(94, "hard_stop.fixed_points"),
                                                 (111, "reverse_signal.reduce_then_close")])
async def test_reverse_signal_shares_hard_stop_and_take_profit_priority(monkeypatch, price, expected_rule):
    f = await _fixture(monkeypatch, protection=True)
    # Prime the existing canonical price path. Futures protection remains virtual.
    initial_context = PositionRiskContext(symbol="MNQ", account="DU123", contract_id=987,
                                         local_symbol="MNQZ6", quantity=4, avg_cost=100,
                                         market_price=100)
    await f.service.evaluate_position(initial_context)
    await f.service.evaluate_position(initial_context)
    assert f.orders.submissions == []
    await f.state.update_price({"symbol": "MNQ", "contract_id": 987, "local_symbol": "MNQZ6",
                                "last": price, "timestamp": datetime.now(timezone.utc).isoformat()})
    f.payload["marketBar"].update(close=price, high=max(101, price), low=min(99, price))
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].ee_rule_id == expected_rule
    assert f.orders.submissions[0].quantity == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity,action", [(4, "BUY"), (-4, "SELL"), (4, "EXIT_SHORT"),
                                             (-4, "EXIT_LONG")])
async def test_same_direction_and_wrong_side_exit_do_not_close(monkeypatch, quantity, action):
    f = await _fixture(monkeypatch, quantity=quantity)
    f.payload["signals"][0]["action"] = action
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["disposition"] == ("consumed" if action.startswith("EXIT_") else "allow_entry")
    assert response["events"] == []
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize('quantity,action', [(4, 'EXIT_SHORT'), (-40, 'EXIT_LONG'), (4, 'CLOSE_SHORT'), (-4, 'CLOSE_LONG')])
async def test_wrong_side_close_has_explicit_result_without_reading_opening_route(monkeypatch, quantity, action):
    from unittest.mock import AsyncMock
    from src.risk_service import strategy_signal_bridge as bridge
    f = await _fixture(monkeypatch, quantity=quantity)
    f.payload['signals'][0]['action'] = action
    read = AsyncMock(side_effect=ConnectionError('orders unavailable'))
    monkeypatch.setattr(bridge, '_opening_route', read)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)['disposition'] == 'consumed'
    assert _only_result(response)['reason'] == 'exit_side_does_not_match_position'
    read.assert_not_awaited()
    assert response['events'] == []
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,route,expected", [("entry_route_only", "other-route", False),
                                                 ("entry_route_only", "entry-route", True),
                                                 ("any_route", "other-route", True)])
async def test_owner_route_scope_is_enforced_by_bridge_and_shared_ee(monkeypatch, scope, route, expected):
    f = await _fixture(monkeypatch, scope=scope)
    f.payload["signals"][0]["routeKey"] = route
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["disposition"] == "consumed"
    assert bool(response["events"]) is expected
    assert bool(f.orders.submissions) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("action,disposition", [("SELL", "allow_entry"), ("EXIT_LONG", "consumed")])
async def test_confirmed_flat_position_only_allows_entry_signals(monkeypatch, action, disposition):
    f = await _fixture(monkeypatch)
    f.account.positions = []
    f.payload["signals"][0]["action"] = action
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response) == {"signalId": "reverse-1", "reason": "position_flat", "disposition": disposition}
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{"reverse_enabled": False}, {"policy": "ignore"}])
async def test_disabled_reverse_signal_preserves_existing_entry_flow(monkeypatch, options):
    f = await _fixture(monkeypatch, **options)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "reverse_signal_disabled"
    assert _only_result(response)["disposition"] == "allow_entry"
    assert f.account.calls == 0
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_kind", ["ml", None, "unknown"])
async def test_ml_or_unproven_runtime_never_uses_non_ml_signal_bridge(monkeypatch, runtime_kind):
    f = await _fixture(monkeypatch, runtime_kind=runtime_kind)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "non_ml_runtime_required"
    assert _only_result(response)["disposition"] == "rejected"
    assert f.account.calls == 0
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,reason", [
    ("specHash", "wrong", "runtime_identity_unavailable"),
    ("deploymentId", 39, "runtime_identity_unavailable"),
    ("contractId", 988, "contract_identity_mismatch"),
    ("contractId", None, "qualified_request_identity_required"),
    ("isBarClose", False, "completed_bar_required"),
    ("marketTimeframe", "", "completed_bar_required"),
    ("marketTimestamp", "2000-01-01T00:00:00Z", "signal_timestamp_pre_entry_or_missing"),
])
async def test_identity_and_market_admission_fail_closed(monkeypatch, field, value, reason):
    f = await _fixture(monkeypatch)
    f.payload[field] = value
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == reason
    assert _only_result(response)["disposition"] == "rejected"
    assert response["events"] == []
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [{"account": "DU456"}, {"contract_id": 988, "local_symbol": "MNQH7"}])
async def test_multiple_accounts_or_contracts_fail_closed_even_for_qualified_request(monkeypatch, second):
    f = await _fixture(monkeypatch)
    f.account.positions.append({**f.account.positions[0], **second})
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "position_identity_ambiguous"
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_account_snapshot_failure_is_not_misclassified_as_flat(monkeypatch):
    f = await _fixture(monkeypatch)
    f.account.unavailable = True
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "account_snapshot_unavailable"
    assert _only_result(response)["disposition"] == "rejected"
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_order_attribution_cannot_be_overridden_by_request_owner(monkeypatch):
    f = await _fixture(monkeypatch)
    f.orders.items[0]["deployment_id"] = 999
    f.orders.items[0]["strategy"] = "unrelated-strategy"
    f.payload["ownerRouteKey"] = "entry-route"
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "position_owner_mismatch"
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_missing_or_ambiguous_opening_route_fails_closed(monkeypatch):
    f = await _fixture(monkeypatch, scope="entry_route_only")
    f.orders.items.append({**f.orders.items[0], "id": 42, "routeKey": "conflicting-route"})
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "entry_route_ownership_unavailable"
    assert f.orders.submissions == []
    f.orders.items = [f.orders.items[0]]
    del f.orders.items[0]["routeKey"]
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "entry_route_ownership_unavailable"
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_per_signal_timestamp_must_match_batch(monkeypatch):
    f = await _fixture(monkeypatch)
    f.payload["signals"][0]["timestamp"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "signal_batch_timestamp_mismatch"
    assert _only_result(response)["disposition"] == "consumed"
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("signals", [[], [{}], [{"signalId": "same"}, {"signalId": "same"}], [{}] * 101])
async def test_malformed_batches_are_rejected_before_any_transport(monkeypatch, signals):
    f = await _fixture(monkeypatch)
    f.payload["signals"] = signals
    with pytest.raises(ValueError):
        await f.service.evaluate_strategy_signals(f.payload)
    assert f.account.calls == 0
    assert f.orders.submissions == []


def _at_bar(payload, stamp, *, seconds=5):
    payload["marketTimestamp"] = stamp.isoformat()
    payload["marketTimeframe"] = f"{seconds}s"
    payload["marketBar"].update(start=(stamp - timedelta(seconds=seconds)).isoformat(),
                                end=stamp.isoformat(), timeframe=f"{seconds}s")
    for signal in payload["signals"]:
        signal["timestamp"] = stamp.isoformat()


@pytest.mark.asyncio
async def test_http_batch_route_reaches_real_canonical_executor_and_rejects_bad_batch(monkeypatch):
    from fastapi import FastAPI
    import httpx
    from src.risk_service.routes.evaluation import router

    f = await _fixture(monkeypatch)
    app = FastAPI()
    app.state.risk_service = f.service
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        response = await client.post("/risk/evaluate/strategy-signals", json=f.payload)
        assert response.status_code == 200
        assert response.json()["results"][0]["disposition"] == "consumed"
        assert len(response.json()["events"]) == 1
        assert len(f.orders.submissions) == 1
        invalid = await client.post("/risk/evaluate/strategy-signals", json={**f.payload, "signals": []})
        assert invalid.status_code == 400
        assert "between 1 and 100" in invalid.json()["detail"]
        assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
async def test_same_direction_only_leaves_receipt_free_for_later_opposite_same_bar(monkeypatch):
    f = await _fixture(monkeypatch)
    ordinary = deepcopy(f.payload)
    ordinary["signals"][0]["action"] = "BUY"
    response = await f.service.evaluate_strategy_signals(ordinary)
    assert _only_result(response)["disposition"] == "allow_entry"
    assert f.ee_state._states == {}
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_first", [True, False])
async def test_opposite_batch_consumes_other_entries_and_closes_only_once(monkeypatch, reverse_first):
    f = await _fixture(monkeypatch)
    ordinary = {**f.payload["signals"][0], "signalId": "ordinary", "action": "BUY"}
    f.payload["signals"].insert(1 if reverse_first else 0, ordinary)
    response = await f.service.evaluate_strategy_signals(f.payload)
    by_id = {item["signalId"]: item for item in response["results"]}
    assert by_id["ordinary"]["reason"] == "close_batch_excludes_entry"
    assert all(item["disposition"] == "consumed" for item in response["results"])
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].quantity == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,reason", [
    ("is_closed", False, "completed_market_bar_required"),
    ("symbol", "NQ", "market_bar_identity_mismatch"),
    ("timeframe", "1m", "market_bar_identity_mismatch"),
    ("start", "2000-01-01T00:00:00Z", "market_bar_identity_mismatch"),
    ("end", "2000-01-01T00:00:00Z", "market_bar_identity_mismatch"),
    ("close", float("nan"), "market_bar_price_invalid"),
    ("high", 99, "market_bar_price_invalid"),
    ("low", 101, "market_bar_price_invalid"),
    ("open", 0, "market_bar_price_invalid"),
])
async def test_invalid_completed_market_bar_never_enters_canonical_executor(monkeypatch, field, value, reason):
    f = await _fixture(monkeypatch)
    f.payload["marketBar"][field] = value
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == reason
    assert _only_result(response)["disposition"] == "rejected"
    assert f.ee_state._states == {}
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_new_bar_after_partial_fill_evaluates_remaining_authoritative_quantity(monkeypatch):
    f = await _fixture(monkeypatch, policy="reduce_only")
    now = datetime.now(timezone.utc)
    _at_bar(f.payload, now - timedelta(seconds=10))
    clock = _freeze_bridge_clock(monkeypatch, now - timedelta(seconds=9))
    first = await f.service.evaluate_strategy_signals(f.payload)
    assert first["events"][0]["actions"][0]["quantity"] == 2
    assert f.orders.submissions[0].quantity == 2
    # Account confirms the partial fill, without changing its opening lifecycle.
    f.account.positions[0]["position"] = 2
    _at_bar(f.payload, now - timedelta(seconds=5))
    clock.current = now - timedelta(seconds=4)
    f.payload["signals"][0]["signalId"] = "next-bar"
    second = await f.service.evaluate_strategy_signals(f.payload)
    assert second["events"][0]["metrics"]["position"] == 2
    assert second["events"][0]["actions"][0]["quantity"] == 1
    ee_context = next(iter(f.ee_state._states.values()))
    assert len(ee_context.orders["strategySignalReceipts"]) == 2
    assert ee_context.position.quantity == 2
    # Existing execution cooldown/capacity may retain this new request. It must
    # never turn the partial-close intent into an opening or oversized order.
    assert sum(order.quantity for order in f.orders.submissions) <= 3
    assert all(order.side.value == "SELL" for order in f.orders.submissions)


@pytest.mark.asyncio
async def test_receipt_is_recorded_before_order_timeout_and_duplicate_does_not_enqueue_again(monkeypatch):
    f = await _fixture(monkeypatch)
    attempts = []

    async def timeout_submission(submission):
        state = next(iter(f.ee_state._states.values()))
        assert len(state.orders["strategySignalReceipts"]) == 1
        attempts.append(submission)
        raise TimeoutError("offline simulated uncertain Orders acknowledgement")

    monkeypatch.setattr(f.orders, "submit_order", timeout_submission)
    first = await f.service.evaluate_strategy_signals(f.payload)
    assert len(first["events"]) == 1
    assert len(attempts) == 1
    assert len(f.service._order_queue) == 1
    second = await f.service.evaluate_strategy_signals(f.payload)
    assert second["events"] == []
    assert len(attempts) == 1
    assert len(f.service._order_queue) == 1


@pytest.mark.asyncio
async def test_quote_and_duplicate_signal_batch_share_existing_close_guard(monkeypatch):
    f = await _fixture(monkeypatch, protection=True, price=94)
    context = PositionRiskContext(symbol="MNQ", account="DU123", contract_id=987,
                                  local_symbol="MNQZ6", quantity=4, avg_cost=100,
                                  market_price=94)
    await asyncio.gather(f.service.evaluate_position(context),
                         f.service.evaluate_strategy_signals(f.payload),
                         f.service.evaluate_strategy_signals(deepcopy(f.payload)))
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].quantity == 4
    assert f.orders.submissions[0].side.value == "SELL"
    assert len(f.service._close_order_guards) == 1
    assert len(next(iter(f.ee_state._states.values())).orders["strategySignalReceipts"]) == 1


@pytest.mark.asyncio
async def test_take_profit_still_closes_on_canonical_price_path_without_reverse_signal(monkeypatch):
    f = await _fixture(monkeypatch, protection=True, price=111)
    events = await f.service.evaluate_position(PositionRiskContext(
        symbol="MNQ", account="DU123", contract_id=987, local_symbol="MNQZ6",
        quantity=4, avg_cost=100, market_price=111))
    assert len(events) == 1
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].ee_rule_id == "take_profit.rr"
    assert f.orders.submissions[0].quantity == 4


class _MemoryRedis:
    """Only persistence/cooldown transport is replaced; serialization is real."""
    def __init__(self, *, fail_receipt=False, fail_restore=False):
        self.values = {}
        self.expirations = {}
        self.fail_receipt = fail_receipt
        self.fail_restore = fail_restore

    async def get_client(self):
        return self

    async def get(self, key):
        if self.fail_restore and key.startswith("risk:spec-ee-state:"):
            raise ConnectionError("offline simulated EE receipt restore failure")
        return self.values.get(key)

    async def set(self, key, value, *, ex=None, nx=False):
        if self.fail_receipt and key.startswith("risk:spec-ee-state:"):
            raise ConnectionError("offline simulated EE receipt persistence failure")
        if nx and key in self.values:
            return False
        self.values[key] = value
        self.expirations[key] = ex
        return True

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)

    async def scan_iter(self, *, match):
        import fnmatch
        for key in list(self.values):
            if fnmatch.fnmatch(key, match):
                yield key

    async def eval(self, script, numkeys, key, token):
        if self.values.get(key) == token:
            del self.values[key]
            return 1
        return 0


@pytest.mark.asyncio
async def test_durable_receipt_precedes_effects_and_survives_service_recreation(monkeypatch):
    import json

    f = await _fixture(monkeypatch)
    redis = _MemoryRedis()
    f.service._redis_manager = redis
    original_submit = f.orders.submit_order

    async def checked_submission(submission):
        persisted = [json.loads(value) for key, value in redis.values.items()
                     if key.startswith("risk:spec-ee-state:")]
        assert len(persisted) == 1
        assert len(persisted[0]["orders"]["strategySignalReceipts"]) == 1
        return await original_submit(submission)

    monkeypatch.setattr(f.orders, "submit_order", checked_submission)
    first = await f.service.evaluate_strategy_signals(f.payload)
    assert len(first["events"]) == 1
    assert len(f.orders.submissions) == 1
    restored = RiskService(RiskServiceSettings(), orders_client=f.orders, state_store=f.state,
                           spec_runtime_registry=f.service._spec_runtime_registry,
                           spec_ee_state_store=SpecEEStateStore())
    restored._account_client = f.account
    restored._redis_manager = redis
    monkeypatch.setattr(restored, "_is_submission_market_open", lambda _submission: (True, None))
    assert (await restored.evaluate_strategy_signals(f.payload))["events"] == []
    assert len(f.orders.submissions) == 1
    assert len(next(iter(restored._spec_ee_state_store._states.values())).orders["strategySignalReceipts"]) == 1


@pytest.mark.asyncio
async def test_receipt_write_failure_blocks_effects_instead_of_losing_restart_idempotency(monkeypatch):
    f = await _fixture(monkeypatch)
    f.service._redis_manager = _MemoryRedis(fail_receipt=True)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "signal_receipt_persistence_unavailable"
    assert response["events"] == []
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_receipt_restore_failure_blocks_effects_with_unknown_previous_admission(monkeypatch):
    f = await _fixture(monkeypatch)
    f.service._redis_manager = _MemoryRedis(fail_restore=True)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "signal_state_restore_unavailable"
    assert response["events"] == []
    assert f.orders.submissions == []


def _freeze_bridge_clock(monkeypatch, instant):
    import src.risk_service.strategy_signal_bridge as bridge

    class FrozenClock(datetime):
        current = instant

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(bridge, "datetime", FrozenClock)
    return FrozenClock


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe,seconds,age", [
    ("5m", 300, 121),
    ("5m", 300, 299.999),
    ("5m", 300, 300),
    ("5m", 300, -0.001),
    ("1h", 3600, 121),
    ("1h", 3600, 900),
    ("1h", 3600, 3599.999),
    ("1h", 3600, 3600),
    ("1h", 3600, -1),
])
async def test_completed_interval_admission_does_not_invent_wall_clock_cutoff(monkeypatch, timeframe, seconds, age):
    f = await _fixture(monkeypatch)
    now = datetime.now(timezone.utc)
    _freeze_bridge_clock(monkeypatch, now)
    f.orders.items[0]["executed_at"] = (now - timedelta(hours=3)).isoformat()
    _at_bar(f.payload, now - timedelta(seconds=age), seconds=seconds)
    f.payload["marketTimeframe"] = timeframe
    f.payload["marketBar"]["timeframe"] = timeframe
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "evaluated_by_position_ee"
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
async def test_completed_reverse_signal_can_follow_entry_inside_its_bar(monkeypatch):
    f = await _fixture(monkeypatch)
    now = datetime.now(timezone.utc)
    _freeze_bridge_clock(monkeypatch, now)
    f.orders.items[0]["executed_at"] = (now - timedelta(minutes=2)).isoformat()
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "evaluated_by_position_ee"
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
async def test_explicit_account_identity_mismatch_fails_closed(monkeypatch):
    f = await _fixture(monkeypatch)
    f.payload["account"] = "DU456"
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "account_identity_mismatch"
    assert response["events"] == []
    assert f.orders.submissions == []


async def _one_hour_monitor_fixture(monkeypatch, *, include_evidence=True, overlaps_entry=False):
    f = await _fixture(monkeypatch)
    rule = f.record.exit_engine_spec.strategy_ee_spec.layers.state[0]
    rule.params.update(triggerMode="bar_close_confirmed", monitorTimeframe="1h")
    stamp = datetime.fromisoformat(f.payload["marketTimestamp"])
    if not overlaps_entry:
        f.orders.items[0]["executed_at"] = (stamp - timedelta(hours=2)).isoformat()
    if include_evidence:
        f.payload["confirmedBars"] = [{**f.payload["marketBar"], "timeframe": "1h",
                                       "start": (stamp - timedelta(hours=1)).isoformat()}]
    return f


@pytest.mark.asyncio
@pytest.mark.parametrize("include_evidence,overlaps_entry,expected_close", [
    (False, False, False), (True, False, True), (True, True, True),
])
async def test_reverse_one_hour_monitor_requires_actual_closed_bar_evidence(
    monkeypatch, include_evidence, overlaps_entry, expected_close,
):
    f = await _one_hour_monitor_fixture(monkeypatch, include_evidence=include_evidence,
                                        overlaps_entry=overlaps_entry)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["disposition"] == "consumed"
    assert bool(response["events"]) is expected_close
    assert bool(f.orders.submissions) is expected_close
    if expected_close:
        assert f.orders.submissions[0].ee_rule_id == "reverse_signal.reduce_then_close"
        assert f.orders.submissions[0].quantity == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("is_closed", False),
    ("symbol", "NQ"),
    ("end", "2000-01-01T00:00:00Z"),
    ("start", "2000-01-01T00:00:00Z"),
    ("timeframe", "not-a-timeframe"),
    ("close", float("inf")),
    ("open", -1),
    ("high", 99),
    ("low", 101),
])
async def test_invalid_multitimeframe_evidence_rejects_before_receipt(monkeypatch, field, value):
    f = await _one_hour_monitor_fixture(monkeypatch)
    f.payload["confirmedBars"][0][field] = value
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "confirmed_bars_invalid"
    assert _only_result(response)["disposition"] == "rejected"
    assert response["events"] == []
    assert f.ee_state._states == {}
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_confirmed_bar_close_must_agree_with_triggering_bar(monkeypatch):
    f = await _one_hour_monitor_fixture(monkeypatch)
    f.payload["confirmedBars"][0]["close"] = 100.5
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "confirmed_bar_close_conflict"
    assert response["events"] == []
    assert f.ee_state._states == {}
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_bare_confirmed_timeframe_claim_cannot_satisfy_one_hour_monitor(monkeypatch):
    f = await _one_hour_monitor_fixture(monkeypatch, include_evidence=False)
    f.payload["confirmedTimeframes"] = ["5m", "1h"]
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert response["events"] == []
    assert f.orders.submissions == []


def _as_one_hour_batch(payload):
    hourly = deepcopy(payload)
    stamp = datetime.fromisoformat(hourly["marketTimestamp"])
    hourly["marketTimeframe"] = "1h"
    hourly["marketBar"].update(timeframe="1h", start=(stamp - timedelta(hours=1)).isoformat())
    hourly.pop("confirmedBars", None)
    hourly["signals"][0]["signalId"] = "hourly-reverse"
    return hourly


@pytest.mark.asyncio
@pytest.mark.parametrize("later_evidence", ["confirmed_bar", "hourly_batch"])
async def test_no_action_does_not_consume_boundary_before_later_hourly_confirmation(monkeypatch, later_evidence):
    f = await _one_hour_monitor_fixture(monkeypatch, include_evidence=False)
    first = await f.service.evaluate_strategy_signals(f.payload)
    assert first["events"] == []
    assert next(iter(f.ee_state._states.values())).orders.get("strategySignalReceipts", []) == []
    later = _as_one_hour_batch(f.payload)
    if later_evidence == "confirmed_bar":
        f.payload["confirmedBars"] = [later["marketBar"]]
        later = f.payload
    second = await f.service.evaluate_strategy_signals(later)
    assert len(second["events"]) == 1
    assert len(f.orders.submissions) == 1
    assert len(next(iter(f.ee_state._states.values())).orders["strategySignalReceipts"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_order", ["five_then_hour", "hour_then_five", "concurrent"])
async def test_same_boundary_across_timeframes_has_exactly_one_effective_close(monkeypatch, delivery_order):
    f = await _one_hour_monitor_fixture(monkeypatch)
    hourly = _as_one_hour_batch(f.payload)
    if delivery_order == "concurrent":
        replies = await asyncio.gather(f.service.evaluate_strategy_signals(f.payload),
                                       f.service.evaluate_strategy_signals(hourly))
    else:
        first, second = (f.payload, hourly) if delivery_order == "five_then_hour" else (hourly, f.payload)
        replies = [await f.service.evaluate_strategy_signals(first),
                   await f.service.evaluate_strategy_signals(second)]
    assert sum(len(reply["events"]) for reply in replies) >= 1
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].quantity == 4
    assert len(next(iter(f.ee_state._states.values())).orders["strategySignalReceipts"]) == 1


@pytest.mark.asyncio
async def test_same_boundary_other_timeframe_after_partial_fill_cannot_reduce_twice(monkeypatch):
    f = await _fixture(monkeypatch, policy="reduce_only")
    stamp = datetime.fromisoformat(f.payload["marketTimestamp"])
    f.orders.items[0]["executed_at"] = (stamp - timedelta(hours=2)).isoformat()
    first = await f.service.evaluate_strategy_signals(f.payload)
    assert first["events"][0]["actions"][0]["quantity"] == 2
    assert len(f.orders.submissions) == 1
    f.account.positions[0]["position"] = 2  # Confirm the first partial close filled.
    second = await f.service.evaluate_strategy_signals(_as_one_hour_batch(f.payload))
    assert second["events"] == []
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].quantity == 2
    assert len(next(iter(f.ee_state._states.values())).orders["strategySignalReceipts"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity,extreme_field,extreme_value", [(4, "low", 90), (-4, "high", 110)])
async def test_first_post_entry_reverse_ignores_pre_entry_hard_stop_extremes(
    monkeypatch, quantity, extreme_field, extreme_value,
):
    f = await _fixture(monkeypatch, quantity=quantity, protection=True)
    stamp = datetime.fromisoformat(f.payload["marketTimestamp"])
    f.orders.items[0]["executed_at"] = (stamp - timedelta(minutes=2)).isoformat()
    f.payload["marketBar"][extreme_field] = extreme_value
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].ee_rule_id == "reverse_signal.reduce_then_close"
    assert f.orders.submissions[0].quantity == abs(quantity)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_entry_delay", [0, 1])
async def test_event_at_or_before_current_entry_cannot_close_reopened_lifecycle(monkeypatch, new_entry_delay):
    f = await _fixture(monkeypatch)
    stamp = datetime.fromisoformat(f.payload["marketTimestamp"])
    f.orders.items[0]["executed_at"] = (stamp + timedelta(seconds=new_entry_delay)).isoformat()
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "signal_timestamp_pre_entry_or_missing"
    assert response["events"] == []
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity,close_price,extreme_field,extreme_value", [
    (4, 94, "low", 90), (-4, 106, "high", 110),
])
async def test_entry_overlap_still_obeys_hard_stop_when_close_itself_crosses(
    monkeypatch, quantity, close_price, extreme_field, extreme_value,
):
    f = await _fixture(monkeypatch, quantity=quantity, price=close_price, protection=True)
    stamp = datetime.fromisoformat(f.payload["marketTimestamp"])
    f.orders.items[0]["executed_at"] = (stamp - timedelta(minutes=2)).isoformat()
    f.payload["marketBar"][extreme_field] = extreme_value
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].ee_rule_id == "hard_stop.fixed_points"
    assert f.orders.submissions[0].quantity == abs(quantity)


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity,extreme_field,extreme_value", [(4, "low", 94), (-4, "high", 106)])
async def test_fully_post_entry_extreme_reaches_shared_ee_without_changing_close_based_stop(
    monkeypatch, quantity, extreme_field, extreme_value,
):
    f = await _fixture(monkeypatch, quantity=quantity, protection=True)
    f.payload["marketBar"][extreme_field] = extreme_value
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1
    # Shared hard stops use the close price. Preserve that policy while
    # proving real post-entry extrema still reach EE metrics/profit rules.
    assert f.orders.submissions[0].ee_rule_id == "reverse_signal.reduce_then_close"
    assert f.orders.submissions[0].quantity == abs(quantity)
    state = next(iter(f.ee_state._states.values()))
    assert state.state_metrics.mae_points == 6
    actual_extreme = (state.state_metrics.low_watermark if extreme_field == "low"
                      else state.state_metrics.high_watermark)
    assert actual_extreme == extreme_value


def _persisted_context(f, *, opened_at=None):
    return SpecEEStateStore().get_or_create(
        record=f.record, symbol="MNQ", quantity=4, avg_cost=100, side="long",
        position_opened_at=opened_at or f.opened_at, local_symbol="MNQZ6", contract_id=987,
    ).model_dump(by_alias=True, mode="json")


def _store_snapshot(f, snapshot):
    import json

    redis = _MemoryRedis()
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100,
                                  contract_id=987, local_symbol="MNQZ6", account="DU123")
    redis.values[f.service._spec_ee_state_redis_key(f.record, context)] = json.dumps(snapshot)
    f.service._redis_manager = redis


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_snapshot", [{}, [], {"orders": {"strategySignalReceipts": []}}])
async def test_corrupt_durable_context_is_not_treated_as_empty_receipt_history(monkeypatch, invalid_snapshot):
    f = await _fixture(monkeypatch)
    _store_snapshot(f, invalid_snapshot)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "signal_state_restore_unavailable"
    assert response["events"] == []
    assert f.orders.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_receipts", ["not-a-list", [12], ["valid-token", None], {"receipt": True}])
async def test_corrupt_durable_receipts_fail_closed(monkeypatch, invalid_receipts):
    f = await _fixture(monkeypatch)
    snapshot = _persisted_context(f)
    snapshot["orders"]["strategySignalReceipts"] = invalid_receipts
    _store_snapshot(f, snapshot)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "signal_state_restore_unavailable"
    assert response["events"] == []
    assert f.orders.submissions == []


@pytest.mark.asyncio
async def test_valid_persisted_previous_lifecycle_does_not_block_current_lifecycle(monkeypatch):
    f = await _fixture(monkeypatch)
    snapshot = _persisted_context(f, opened_at=f.opened_at - timedelta(hours=1))
    snapshot["orders"]["strategySignalReceipts"] = ["previous-lifecycle-receipt"]
    _store_snapshot(f, snapshot)
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert len(response["events"]) == 1
    assert len(f.orders.submissions) == 1
    state = next(iter(f.ee_state._states.values()))
    assert state.position.entry_time == f.opened_at.isoformat()
    assert len(state.orders["strategySignalReceipts"]) == 1
    assert "previous-lifecycle-receipt" not in state.orders["strategySignalReceipts"]


async def _restart_bridge(f, monkeypatch):
    state = RiskStateStore(position_epsilon=1e-6)
    await state.update_positions({"positions": f.account.positions})
    restored = RiskService(RiskServiceSettings(), orders_client=f.orders, state_store=state,
                          spec_runtime_registry=f.service._spec_runtime_registry,
                          spec_ee_state_store=SpecEEStateStore())
    restored._account_client = f.account
    restored._redis_manager = f.service._redis_manager
    monkeypatch.setattr(restored, "_is_submission_market_open", lambda _submission: (True, None))
    return restored


@pytest.mark.asyncio
async def test_partial_receipt_survives_hour_expiry_restart_and_quote_snapshot_write(monkeypatch):
    f = await _fixture(monkeypatch, policy="reduce_only")
    await f.service.evaluate_strategy_signals(f.payload)
    assert f.orders.submissions[0].quantity == 2
    redis = f.service._redis_manager
    # Normal later quote-context persistence must not restore the old TTL.
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, account="DU123",
                                  contract_id=987, local_symbol="MNQZ6")
    await f.service._persist_spec_ee_state(record=f.record, context=context)
    assert all(redis.expirations[key] is None for key in redis.values
               if key.startswith(("risk:spec-ee-state:", "risk:spec-ee-signal-receipt:")))
    # Simulate >1h expiration of every expiring key, and all process memory lost.
    for key in list(redis.values):
        if redis.expirations.get(key) is not None:
            del redis.values[key]
    f.account.positions[0]["position"] = 2
    restored = await _restart_bridge(f, monkeypatch)
    response = await restored.evaluate_strategy_signals(f.payload)
    assert response["events"] == []
    assert [item.quantity for item in f.orders.submissions] == [2]
    assert response["execution"]["state"] == "ORDER_KNOWN"


@pytest.mark.asyncio
async def test_known_predispatch_handoff_failure_retries_same_signal(monkeypatch):
    from unittest.mock import AsyncMock
    f = await _fixture(monkeypatch)
    handoff = AsyncMock(side_effect=[(False, None), (True, None)])
    monkeypatch.setattr(f.service, "_cancel_tracked_protective_stop", handoff)
    first = await f.service.evaluate_strategy_signals(f.payload)
    assert first["events"] == []
    assert first["execution"]["state"] == "PREPARED"
    second = await f.service.evaluate_strategy_signals(f.payload)
    assert len(second["events"]) == 1
    assert handoff.await_count == 2
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
async def test_claim_crash_before_orders_recovers_selected_intent_after_restart(monkeypatch):
    f = await _fixture(monkeypatch, policy="reduce_only")
    async def crash(**kwargs):
        raise RuntimeError("simulated process loss before protective handoff")
    monkeypatch.setattr(f.service, "_cancel_tracked_protective_stop", crash)
    with pytest.raises(RuntimeError, match="simulated process loss"):
        await f.service.evaluate_strategy_signals(f.payload)
    assert not f.orders.submissions
    restored = await _restart_bridge(f, monkeypatch)
    response = await restored.evaluate_strategy_signals(f.payload)
    assert len(response["events"]) == 1
    assert [item.quantity for item in f.orders.submissions] == [2]
    assert f.orders.submissions[0].command_id.startswith("risk-spec-ee:")


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [2, 6])
async def test_prepared_partial_target_does_not_expand_after_quantity_change(monkeypatch, remaining):
    from unittest.mock import AsyncMock
    f = await _fixture(monkeypatch, policy="reduce_only")
    monkeypatch.setattr(f.service, "_cancel_tracked_protective_stop", AsyncMock(return_value=(False, None)))
    await f.service.evaluate_strategy_signals(f.payload)
    f.account.positions[0]["position"] = remaining
    restored = await _restart_bridge(f, monkeypatch)
    response = await restored.evaluate_strategy_signals(f.payload)
    assert response["events"] == []
    assert not f.orders.submissions
    if remaining == 6:
        assert _only_result(response)["reason"] == "signal_entry_identity_changed_or_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,missing", [("any_route", ("routeKey", "routeEpisodeId")),
                                           ("entry_route_only", ("routeEpisodeId",))])
async def test_legacy_opening_route_episode_is_not_an_unrequested_gate(monkeypatch, scope, missing):
    f = await _fixture(monkeypatch, scope=scope)
    for key in missing:
        f.orders.items[0].pop(key)
    assert len((await f.service.evaluate_strategy_signals(f.payload))["events"]) == 1


@pytest.mark.asyncio
async def test_opening_route_reads_past_first_order_history_page(monkeypatch):
    f = await _fixture(monkeypatch, scope="entry_route_only")
    original = f.orders.items[0]
    f.orders.items = [{**original, "id": i + 1000, "filled_quantity": 0} for i in range(201)] + [original]
    assert len((await f.service.evaluate_strategy_signals(f.payload))["events"]) == 1


@pytest.mark.asyncio
async def test_absent_redis_disables_signal_bridge_without_consuming_entries(monkeypatch):
    f = await _fixture(monkeypatch)
    f.service._redis_manager = None
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["reason"] == "signal_receipt_persistence_unavailable"
    f.payload["signals"][0]["action"] = "BUY"
    response = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(response)["disposition"] == "allow_entry"


@pytest.mark.asyncio
async def test_partial_tp_marker_does_not_lose_known_no_effect_retry(monkeypatch):
    from unittest.mock import AsyncMock
    f = await _fixture(monkeypatch, protection=True, price=106)
    spec = f.record.exit_engine_spec.strategy_ee_spec
    spec.layers.profit = [spec.layers.state[0].model_copy(update={
        "rule_id": "partial_take_profit.rr_ladder", "type": "partialTakeProfit", "layer": "profit",
        "params": {"mode": "rr_ladder", "levels": [{"atRR": 1, "closePercent": 0.5}]}})]
    handoff = AsyncMock(side_effect=[(False, None), (True, None)])
    monkeypatch.setattr(f.service, "_cancel_tracked_protective_stop", handoff)
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=106,
        market_open=100, market_high=107, market_low=99, account="DU123", contract_id=987,
        local_symbol="MNQZ6", market_timestamp=end, market_bar_start=end-timedelta(minutes=5),
        market_bar_end=end, market_timeframe="5m", is_bar_close=True, confirmed_timeframes=("5m",))
    assert await f.service.evaluate_position(context) == ()
    second = await f.service.evaluate_strategy_signals(f.payload)
    assert len(second["events"]) == 1
    assert second["events"][0]["metrics"]["ee_reason"] == "partial_take_profit"
    assert f.orders.submissions[0].quantity == 2


@pytest.mark.asyncio
async def test_same_completed_quote_bar_and_signal_share_selected_partial_intent(monkeypatch):
    f = await _fixture(monkeypatch, protection=True, price=106)
    spec = f.record.exit_engine_spec.strategy_ee_spec
    spec.layers.profit = [spec.layers.state[0].model_copy(update={
        "rule_id": "partial_take_profit.rr_ladder", "type": "partialTakeProfit", "layer": "profit",
        "params": {"mode": "rr_ladder", "levels": [{"atRR": 1, "closePercent": 0.5}]}})]
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=106,
        market_open=100, market_high=107, market_low=99, account="DU123", contract_id=987,
        local_symbol="MNQZ6", market_timestamp=end, market_bar_start=end-timedelta(minutes=5),
        market_bar_end=end, market_timeframe="5m", is_bar_close=True, confirmed_timeframes=("5m",))
    events = await f.service.evaluate_position(context)
    assert len(events) == 1
    assert f.orders.submissions[0].quantity == 2
    f.account.positions[0]["position"] = 2
    assert (await f.service.evaluate_strategy_signals(f.payload))["events"] == []
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
async def test_more_than_256_boundary_receipts_are_not_evicted_or_cleared_by_stale_flat(monkeypatch):
    from unittest.mock import AsyncMock
    f = await _fixture(monkeypatch, policy="reduce_only")
    monkeypatch.setattr(f.service, "_cancel_tracked_protective_stop", AsyncMock(return_value=(False, None)))
    first_payload = deepcopy(f.payload)
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    for boundary in range(257):
        _at_bar(f.payload, end + timedelta(minutes=5 * boundary))
        await f.service.evaluate_strategy_signals(f.payload)
    redis = f.service._redis_manager
    keys = [key for key in redis.values if key.startswith("risk:spec-ee-signal-receipt:")]
    assert len(keys) == 257
    assert all(redis.expirations[key] is None for key in keys)
    await f.service.clear_spec_ee_state_for_flat_symbols(["MNQ"])
    # Flat callbacks are symbol-only; uncertain lifecycle receipts are retained
    # rather than accidentally deleting a newly opened lifecycle's receipt.
    assert all(key in redis.values for key in keys)
    restored = await _restart_bridge(f, monkeypatch)
    response = await restored.evaluate_strategy_signals(first_payload)
    assert len(response["events"]) == 1
    assert f.orders.submissions[0].quantity == 2
    assert len([key for key in redis.values if key.startswith("risk:spec-ee-signal-receipt:")]) == 257


@pytest.mark.asyncio
async def test_two_risk_instances_share_receipt_without_quote_snapshot_overwrite(monkeypatch):
    f = await _fixture(monkeypatch, policy="reduce_only")
    other = await _restart_bridge(f, monkeypatch)
    replies = await asyncio.gather(f.service.evaluate_strategy_signals(f.payload),
                                   other.evaluate_strategy_signals(f.payload))
    assert all(reply["results"][0]["disposition"] == "consumed" for reply in replies)
    assert len(f.orders.submissions) == 1
    assert f.orders.submissions[0].quantity == 2
    # Simulate another instance's stale mutable EE snapshot. The independently
    # stored boundary intent and canonical Orders identity remain authoritative.
    for key in list(f.service._redis_manager.values):
        if key.startswith("risk:spec-ee-state:"):
            del f.service._redis_manager.values[key]
    f.account.positions[0]["position"] = 2
    third = await _restart_bridge(f, monkeypatch)
    assert (await third.evaluate_strategy_signals(f.payload))["events"] == []
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,phase,expected", [("Rejected", "ORDER_KNOWN", "signal_order_rejected"),
    ("PendingSubmit", "DISPATCHING", "signal_submission_pending")])
async def test_replay_reports_actual_rejection_or_uncertain_dispatch(monkeypatch, status, phase, expected):
    f = await _fixture(monkeypatch)
    await f.service.evaluate_strategy_signals(f.payload)
    f.orders.items[-1].update(status=status, spec_exit_dispatch_state=phase)
    restored = await _restart_bridge(f, monkeypatch)
    result = await restored.evaluate_strategy_signals(f.payload)
    assert result["events"] == []
    assert _only_result(result)["reason"] == expected
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
async def test_unacknowledged_receipt_write_without_existing_key_fails_closed(monkeypatch):
    f = await _fixture(monkeypatch)
    redis = f.service._redis_manager
    original = redis.set
    async def unacknowledged(key, value, **kwargs):
        if key.startswith("risk:spec-ee-signal-receipt:"):
            return None
        return await original(key, value, **kwargs)
    monkeypatch.setattr(redis, "set", unacknowledged)
    result = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(result)["reason"] == "signal_receipt_persistence_unavailable"
    assert not f.orders.submissions
    monkeypatch.setattr(redis, "set", original)
    assert len((await f.service.evaluate_strategy_signals(f.payload))["events"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("redis_mode", ["absent", "read_failure", "write_failure"])
async def test_redis_outage_preserves_quote_partial_and_same_boundary_signal_identity(monkeypatch, redis_mode):
    f = await _fixture(monkeypatch, protection=True, price=106)
    spec = f.record.exit_engine_spec.strategy_ee_spec
    spec.layers.profit = [spec.layers.state[0].model_copy(update={
        "rule_id": "partial_take_profit.rr_ladder", "type": "partialTakeProfit", "layer": "profit",
        "params": {"mode": "rr_ladder", "levels": [{"atRR": 1, "closePercent": 0.5}]}})]
    if redis_mode == "absent":
        f.service._redis_manager = None
    else:
        f.service._redis_manager = _MemoryRedis(fail_restore=redis_mode == "read_failure",
                                                fail_receipt=redis_mode == "write_failure")
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=106,
        market_open=100, market_high=107, market_low=99, account="DU123", contract_id=987,
        local_symbol="MNQZ6", market_timestamp=end, market_bar_start=end-timedelta(minutes=5),
        market_bar_end=end, market_timeframe="5m", is_bar_close=True, confirmed_timeframes=("5m",))
    assert len(await f.service.evaluate_position(context)) == 1
    assert f.orders.submissions[0].quantity == 2
    assert f.orders.submissions[0].command_id.startswith("risk-spec-ee:")
    f.account.positions[0]["position"] = 2
    # Redis recovery with an entirely empty store cannot erase Orders identity.
    f.service._redis_manager = _MemoryRedis()
    restored = await _restart_bridge(f, monkeypatch)
    response = await restored.evaluate_strategy_signals(f.payload)
    assert response["events"] == []
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
async def test_missing_orders_migration_preserves_quote_but_disables_new_signal_path(monkeypatch):
    from unittest.mock import AsyncMock
    f = await _fixture(monkeypatch, protection=True, price=94)
    monkeypatch.setattr(f.orders, "spec_exit_admission_capability", AsyncMock(return_value={
        "supported": False, "version": "v1", "reason": "schema_or_unique_index_unavailable"}))
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=94,
        account="DU123", contract_id=987, local_symbol="MNQZ6", market_timestamp=end,
        market_bar_start=end-timedelta(minutes=5), market_bar_end=end, market_timeframe="5m",
        is_bar_close=True, confirmed_timeframes=("5m",))
    assert len(await f.service.evaluate_position(context)) == 1
    assert len(f.orders.submissions) == 1
    assert not f.orders.submissions[0].command_id.startswith("risk-spec-ee:")
    result = await f.service.evaluate_strategy_signals(f.payload)
    assert _only_result(result)["reason"] == "signal_durable_admission_unavailable"
    assert len(f.orders.submissions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("quote_read_failure", [False, True])
async def test_two_risk_instances_reach_real_sqlite_orders_unique_admission(tmp_path, monkeypatch, quote_read_failure):
    """Real Risk, repository, close-capacity guard and dispatch CAS; only broker I/O mocked."""
    import importlib.util
    from pathlib import Path
    from src.orders.models import OrderRecord, OrderSide, OrderStatus, OrderType, PositionEffect
    helper_path = Path(__file__).parents[1] / "orders" / "test_spec_exit_admission.py"
    spec = importlib.util.spec_from_file_location("bridge_sqlite_orders_fixture", helper_path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    path = helper.make_database(tmp_path, native_fills=True)
    repo = helper.repository(path)
    f = await _fixture(monkeypatch, policy="reduce_only")
    if quote_read_failure:
        spec_ee = f.record.exit_engine_spec.strategy_ee_spec
        spec_ee.layers.profit = [spec_ee.layers.state[0].model_copy(update={
            "rule_id": "partial_take_profit.rr_ladder", "type": "partialTakeProfit", "layer": "profit",
            "params": {"mode": "rr_ladder", "levels": [{"atRR": 1, "closePercent": 0.5}]}})]
        spec_ee.layers.risk = _runtime(protection=True).exit_engine_spec.strategy_ee_spec.layers.risk
    f.opened_at = f.opened_at.replace(microsecond=0)
    await repo.create(OrderRecord(adapter_id="ibkr_paper", account="DU123", symbol="MNQ",
        side=OrderSide.BUY, order_type=OrderType.MARKET, status=OrderStatus.FILLED,
        quantity=4, filled_quantity=4, remaining_quantity=0, deployment_id=38,
        strategy="strategy-signal-bridge", metrics_owner_id="spec-deployment:38",
        workflow_id=f.record.workflow_id, spec_hash=f.record.spec_hash, sec_type="FUT",
        contract_fingerprint="conid:987", local_symbol="MNQZ6", position_effect=PositionEffect.OPEN,
        executed_at=f.opened_at, raw_payload={"contract_id": 987, "metadata": {
            "routeKey": "entry-route", "routeEpisodeId": "entry-episode"}}))
    async def native_fill(order_id, quantity, identifier):
        import json
        async with repo.session_factory() as session:
            await session.execute("""INSERT INTO order_fills
                (order_id,adapter_execution_id,fill_time,adapter_id,quantity,price,commission,
                 currency,commission_currency,pnl_currency,price_multiplier,adapter_metadata)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (order_id, identifier, f.opened_at.strftime("%Y-%m-%d %H:%M:%S"),
                "ibkr_paper", quantity, 100, 0, "USD", "USD", "USD", 2,
                json.dumps({"extensions":{"accounting":{"performanceVersion":"fill-lot-performance.v2"}}})))
    await native_fill(1, 4, "native-opening")
    services = [helper.service(helper.repository(path)) for _ in range(2)]
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    async def broker_positions():
        return [SimpleNamespace(**row) for row in f.account.positions]
    for worker in services:
        worker._ensure_ib_client = AsyncMock(return_value=SimpleNamespace(get_positions=broker_positions))
    import httpx
    from fastapi import FastAPI
    from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient
    from src.orders.routes.orders import router as orders_router
    transports = []
    fault = {"enabled": quote_read_failure}
    for index in range(2):
        app = FastAPI()
        app.state.order_service = services[index]
        app.state.order_repository = services[index]._repository
        app.include_router(orders_router)
        @app.middleware("http")
        async def fail_command_lookup(request, call_next):
            if fault["enabled"] and request.query_params.get("command_id"):
                from fastapi.responses import JSONResponse
                return JSONResponse({"detail": "injected read outage"}, status_code=503)
            return await call_next(request)
        @app.get("/healthz")
        async def health():
            return {"status": "ok"}
        transports.append(AsyncOrdersClient("http://orders", transport=httpx.ASGITransport(app), max_retries=0))
    f.orders = transports[0]
    native_positions = await f.orders.strategy_positions("MNQ")
    assert float(native_positions["positions"][0]["quantity"]) == 4
    f.service._orders_client = f.orders
    other = await _restart_bridge(f, monkeypatch)
    other._orders_client = transports[1]
    if quote_read_failure:
        end = datetime.fromisoformat(f.payload["marketTimestamp"])
        context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=106,
            market_open=100, market_high=107, market_low=99, account="DU123", contract_id=987,
            local_symbol="MNQZ6", market_timestamp=end, market_bar_start=end-timedelta(minutes=5),
            market_bar_end=end, market_timeframe="5m", is_bar_close=True, confirmed_timeframes=("5m",))
        responses = await asyncio.gather(f.service.evaluate_position(deepcopy(context)),
                                         other.evaluate_position(deepcopy(context)))
        assert all(len(response) == 1 for response in responses)
        fault["enabled"] = False
    else:
        responses = await asyncio.gather(f.service.evaluate_strategy_signals(f.payload),
                                         other.evaluate_strategy_signals(f.payload))
    rows = await repo.fetch_all("SELECT * FROM orders WHERE spec_exit_key IS NOT NULL")
    assert len(rows) == 1, responses
    assert rows[0]["quantity"] == 2
    assert sum(service._submit_to_ib.await_count for service in services) == 1
    if not quote_read_failure:
        assert all(response["results"][0]["disposition"] == "consumed" for response in responses)
    assert rows[0]["spec_exit_dispatch_state"] == "ORDER_KNOWN"
    f.account.positions[0]["position"] = 2
    await native_fill(rows[0]["id"], 2, "native-partial-close")
    # A totally empty Redis store/process cannot forget the original Orders
    # identity; scoped detail supplies its bounded receipt without account echo.
    f.service._redis_manager = _MemoryRedis()
    restored = await _restart_bridge(f, monkeypatch)
    replay = await restored.evaluate_strategy_signals(f.payload)
    assert replay["events"] == []
    assert replay["execution"]["state"] == "ORDER_KNOWN"
    assert sum(service._submit_to_ib.await_count for service in services) == 1
    for transport in transports:
        await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [None, [], {}, {"supported": True}, {"supported": "true", "version": "v1"}, "failed"])
async def test_unverified_capability_preserves_existing_quote_protection(monkeypatch, capability):
    from unittest.mock import AsyncMock
    f = await _fixture(monkeypatch, protection=True, price=94)
    if capability is None:
        monkeypatch.setattr(f.orders, "spec_exit_admission_capability", None)
    elif capability == "failed":
        monkeypatch.setattr(f.orders, "spec_exit_admission_capability", AsyncMock(side_effect=ConnectionError("offline")))
    else:
        monkeypatch.setattr(f.orders, "spec_exit_admission_capability", AsyncMock(return_value=capability))
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=94,
        account="DU123", contract_id=987, local_symbol="MNQZ6", market_timestamp=end,
        market_bar_start=end-timedelta(minutes=5), market_bar_end=end, market_timeframe="5m",
        is_bar_close=True, confirmed_timeframes=("5m",))
    assert len(await f.service.evaluate_position(context)) == 1
    assert len(f.orders.submissions) == 1
    assert not f.orders.submissions[0].command_id.startswith("risk-spec-ee:")
    assert _only_result(await f.service.evaluate_strategy_signals(f.payload))["reason"] == "signal_durable_admission_unavailable"


@pytest.mark.asyncio
async def test_failed_selected_intent_write_does_not_consume_partial_tp_marker(monkeypatch):
    f = await _fixture(monkeypatch, protection=True, price=106)
    spec = f.record.exit_engine_spec.strategy_ee_spec
    spec.layers.profit = [spec.layers.state[0].model_copy(update={
        "rule_id": "partial_take_profit.rr_ladder", "type": "partialTakeProfit", "layer": "profit",
        "params": {"mode": "rr_ladder", "levels": [{"atRR": 1, "closePercent": 0.5}]}})]
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=106,
        account="DU123", contract_id=987, local_symbol="MNQZ6", market_timestamp=end,
        market_bar_start=end-timedelta(minutes=5), market_bar_end=end, market_timeframe="5m",
        is_bar_close=True, confirmed_timeframes=("5m",), signal_batch_id="b"*64,
        signal_spec_key=f.record.key)
    redis = f.service._redis_manager
    original = redis.set
    async def failed(key, value, **kwargs):
        if key.startswith("risk:spec-ee-signal-receipt:"):
            raise ConnectionError("receipt write unavailable")
        return await original(key, value, **kwargs)
    monkeypatch.setattr(redis, "set", failed)
    with pytest.raises(RuntimeError, match="strategy_signal_receipt_persistence_failed"):
        await f.service.evaluate_position(context)
    assert not f.orders.submissions
    monkeypatch.setattr(redis, "set", original)
    events = await f.service.evaluate_position(context)
    assert len(events) == 1
    assert events[0].metrics["ee_reason"] == "partial_take_profit"
    assert f.orders.submissions[0].quantity == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["absent", "unverified", "mismatch"])
async def test_unverified_original_detail_never_cancels_protection_or_consumes_ee(monkeypatch, failure):
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.strategy_orders_api import OrdersClientResponseError
    f = await _fixture(monkeypatch)
    if failure == "absent":
        monkeypatch.setattr(f.orders, "get_order_for_spec_exit", None)
    elif failure == "unverified":
        monkeypatch.setattr(f.orders, "get_order_for_spec_exit", AsyncMock(return_value=f.orders.items[0]))
    else:
        monkeypatch.setattr(f.orders, "get_order_for_spec_exit", AsyncMock(side_effect=OrdersClientResponseError(404, "Order not found")))
    cancel = AsyncMock()
    monkeypatch.setattr(f.service, "_cancel_tracked_protective_stop", cancel)
    result = await f.service.evaluate_strategy_signals(f.payload)
    assert result["events"] == []
    assert _only_result(result)["disposition"] == "rejected"
    cancel.assert_not_awaited()
    assert not f.orders.submissions
    assert not [key for key in f.service._redis_manager.values if key.startswith("risk:spec-ee-signal-receipt:")]


@pytest.mark.asyncio
async def test_cross_adapter_opening_attribution_rejected_before_protective_handoff(monkeypatch):
    from unittest.mock import AsyncMock
    f = await _fixture(monkeypatch)
    f.orders.items[0]["adapter_id"] = "ibkr_paper"
    other = deepcopy(f.orders.items[0])
    other.update(id=42, adapter_id="ibkr_live")
    f.orders.items.append(other)
    cancel = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(f.service, "_cancel_tracked_protective_stop", cancel)
    result = await f.service.evaluate_strategy_signals(f.payload)
    assert result["results"][0]["reason"] == "entry_adapter_ambiguous"
    assert not f.orders.submissions
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_quote_reuses_verified_opening_without_second_attribution_read(monkeypatch):
    from src.risk_service import strategy_signal_bridge as bridge
    f = await _fixture(monkeypatch, protection=True, price=94)
    original = bridge._opening_route
    calls = 0
    async def once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ConnectionError("second attribution read unavailable")
        return await original(*args, **kwargs)
    monkeypatch.setattr(bridge, "_opening_route", once)
    end = datetime.fromisoformat(f.payload["marketTimestamp"])
    context = PositionRiskContext(symbol="MNQ", quantity=4, avg_cost=100, market_price=94,
        market_open=100, market_high=101, market_low=93, account="DU123", contract_id=987,
        local_symbol="MNQZ6", market_timestamp=end, market_bar_start=end-timedelta(minutes=5),
        market_bar_end=end, market_timeframe="5m", is_bar_close=True, confirmed_timeframes=("5m",))
    assert len(await f.service.evaluate_position(context)) == 1
    assert calls == 1
    assert f.orders.submissions[0].quantity == 4
    assert f.orders.submissions[0].command_id.startswith("risk-spec-ee:")


@pytest.mark.asyncio
@pytest.mark.parametrize('fraction,expected_quantity', [(0.5, 2), (1, 4)])
async def test_canonical_partial_fraction_preserves_selected_and_submitted_quantity(monkeypatch, fraction, expected_quantity):
    """The shared compiler, receipt and real RiskService must use one fraction unit."""
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    f = await _fixture(monkeypatch, protection=True, price=106)
    compiled = compile_strategy_v3_exit({
        'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [{
            'ruleId': 'partial_take_profit.rr_ladder', 'layer': 'profit',
            'semantic': 'partial_take_profit.rr_ladder',
            'triggerParams': {'levels': [{'atRR': 1, 'closePercent': fraction}]},
        }],
    }, timeframe='5m')
    f.record.exit_engine_spec.strategy_ee_spec.layers.profit = compiled.strategy_ee_spec.layers.profit
    end = datetime.fromisoformat(f.payload['marketTimestamp'])
    context = PositionRiskContext(symbol='MNQ', quantity=4, avg_cost=100, market_price=106,
        account='DU123', contract_id=987, local_symbol='MNQZ6', market_timestamp=end,
        market_bar_start=end-timedelta(minutes=5), market_bar_end=end, market_timeframe='5m',
        is_bar_close=True, confirmed_timeframes=('5m',))
    events = await f.service.evaluate_position(context)
    assert len(events) == 1
    submission = f.orders.submissions[0]
    assert submission.quantity == expected_quantity
    receipt = submission.raw_payload['metadata']['spec_exit_receipt']
    assert receipt['maximumCloseQuantity'] == expected_quantity
    assert receipt['targetRemaining'] == 4 - expected_quantity
    assert receipt['decision']['action']['closePercent'] == fraction


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_fraction', [50, 100, 0, -1, True, None, 'NaN', 'Infinity'])
async def test_invalid_partial_fraction_cannot_create_risk_exit_order(monkeypatch, invalid_fraction):
    f = await _fixture(monkeypatch, protection=True, price=106)
    spec = f.record.exit_engine_spec.strategy_ee_spec
    spec.layers.profit = [spec.layers.state[0].model_copy(update={
        'rule_id': 'partial_take_profit.rr_ladder', 'type': 'partialTakeProfit', 'layer': 'profit',
        'params': {'levels': [{'atRR': 1, 'closePercent': invalid_fraction}]}})]
    end = datetime.fromisoformat(f.payload['marketTimestamp'])
    context = PositionRiskContext(symbol='MNQ', quantity=4, avg_cost=100, market_price=106,
        account='DU123', contract_id=987, local_symbol='MNQZ6', market_timestamp=end,
        market_bar_start=end-timedelta(minutes=5), market_bar_end=end, market_timeframe='5m',
        is_bar_close=True, confirmed_timeframes=('5m',))
    assert await f.service.evaluate_position(context) == ()
    # A malformed adapter decision that bypassed the evaluator is also rejected.
    assert f.service._spec_exit_event_from_decision(record=f.record, context=context,
        decision={'action': {'type': 'PARTIAL_EXIT', 'closePercent': invalid_fraction}},
        decision_trace_id='invalid-partial') is None
    assert not f.orders.submissions
