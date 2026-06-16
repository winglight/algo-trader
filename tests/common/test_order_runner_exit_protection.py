from __future__ import annotations

from src.common.order_runner import (
    ExitExecutionIntent,
    build_exit_execution_plan,
    validate_order_runner_spec,
)


def _order_spec() -> dict:
    return {
        "schemaVersion": "order.v2",
        "orderSpecId": "order.mnq.exit.v1",
        "enabled": True,
        "defaults": {"orderType": "limit", "timeInForce": "DAY"},
        "capabilities": {
            "allowedOrderTypes": ["MKT", "LMT"],
            "brokerSupportsStopOrders": False,
            "brokerSupportsTakeProfitOrders": False,
        },
        "exitProtection": {
            "enabled": True,
            "tickSize": 0.25,
            "trigger": {
                "mode": "pre_cross",
                "priceSource": "bid_ask",
                "preExitTicks": 4,
                "staleQuoteRejectMs": 1000,
            },
            "execution": {
                "primaryOrderType": "LMT",
                "limitPolicy": "marketable_limit",
                "maxInitialSlippageTicks": 8,
                "retry": {
                    "enabled": True,
                    "timeoutMs": 400,
                    "maxAttempts": 3,
                    "widenTicksPerAttempt": 4,
                    "cancelBeforeReplace": True,
                },
                "marketFallback": {
                    "enabled": False,
                    "requiresHumanReview": True,
                    "afterAttempts": 3,
                    "afterElapsedMs": 1500,
                },
            },
        },
    }


def _long_intent() -> ExitExecutionIntent:
    return ExitExecutionIntent.model_validate(
        {
            "intentId": "exit-1",
            "symbol": "MNQ",
            "side": "SELL",
            "quantity": 4,
            "positionSide": "LONG",
            "targetStopPrice": 30931.5,
            "triggerPrice": 30932.25,
            "reason": "current_stop_crossed",
            "decisionTraceId": "dt-1",
            "metricsOwnerId": "spec-deployment:1",
        }
    )


def test_validate_order_runner_spec_rejects_unsupported_order_types() -> None:
    spec = _order_spec()
    spec["capabilities"]["allowedOrderTypes"] = ["MKT", "LMT", "STP"]

    issues = validate_order_runner_spec(spec)

    assert any("unsupported order types: STP" in issue.message for issue in issues)


def test_long_sell_uses_marketable_limit_with_stop_slippage_floor() -> None:
    plan = build_exit_execution_plan(
        order_spec=_order_spec(),
        intent=_long_intent(),
        quote={"symbol": "MNQ", "bid": 30920.0, "ask": 30920.25, "last": 30920.0},
    )

    assert plan.status == "planned"
    assert plan.pre_exit_price == 30932.5
    action = plan.actions[0]
    assert action.type == "SUBMIT_ORDER"
    assert action.order_type == "LMT"
    assert action.side == "SELL"
    assert action.limit_price == 30929.5
    assert action.metadata["max_initial_slippage_ticks"] == 8


def test_short_buy_uses_marketable_limit_with_stop_slippage_ceiling() -> None:
    intent = {
        "intentId": "exit-short",
        "symbol": "MNQ",
        "side": "BUY",
        "quantity": 2,
        "positionSide": "SHORT",
        "targetStopPrice": 30931.5,
        "triggerPrice": 30930.75,
    }

    plan = build_exit_execution_plan(
        order_spec=_order_spec(),
        intent=intent,
        quote={"symbol": "MNQ", "bid": 30945.0, "ask": 30945.25, "last": 30945.0},
    )

    assert plan.status == "planned"
    assert plan.pre_exit_price == 30930.5
    action = plan.actions[0]
    assert action.order_type == "LMT"
    assert action.side == "BUY"
    assert action.limit_price == 30933.5


def test_pre_exit_not_triggered_returns_armed_plan() -> None:
    intent = _long_intent().model_copy(update={"trigger_price": 30933.0})

    plan = build_exit_execution_plan(
        order_spec=_order_spec(),
        intent=intent,
        quote={"symbol": "MNQ", "bid": 30933.0, "ask": 30933.25, "last": 30933.0},
    )

    assert plan.status == "armed"
    assert plan.reason == "pre_exit_not_triggered"
    assert plan.actions == []


def test_retry_widens_limit_but_does_not_emit_market_when_fallback_disabled() -> None:
    plan = build_exit_execution_plan(
        order_spec=_order_spec(),
        intent=_long_intent(),
        quote={"symbol": "MNQ", "bid": 30931.0, "ask": 30931.25, "last": 30931.0},
        attempt=2,
    )

    assert plan.actions[0].order_type == "LMT"
    assert plan.actions[0].limit_price == 30930.0

    exhausted = build_exit_execution_plan(
        order_spec=_order_spec(),
        intent=_long_intent(),
        quote={"symbol": "MNQ", "bid": 30931.0, "ask": 30931.25, "last": 30931.0},
        attempt=4,
    )
    assert exhausted.status == "rejected"
    assert exhausted.actions[0].type == "REJECT"


def test_market_fallback_requires_review_before_emitting_market_order() -> None:
    spec = _order_spec()
    spec["exitProtection"]["execution"]["marketFallback"]["enabled"] = True

    plan = build_exit_execution_plan(
        order_spec=spec,
        intent=_long_intent(),
        quote={"symbol": "MNQ", "bid": 30931.0, "ask": 30931.25, "last": 30931.0},
        attempt=4,
    )

    assert plan.status == "review_required"
    assert plan.actions[0].type == "REVIEW_REQUIRED"

    approved = build_exit_execution_plan(
        order_spec=spec,
        intent=_long_intent(),
        quote={"symbol": "MNQ", "bid": 30931.0, "ask": 30931.25, "last": 30931.0},
        attempt=4,
        market_fallback_approved=True,
    )
    assert approved.status == "planned"
    assert approved.actions[0].order_type == "MKT"
    assert approved.actions[0].metadata["fallback_used"] is True


def test_same_order_spec_generates_same_plan_for_live_backtest_and_simulation_adapters() -> None:
    spec = _order_spec()
    kwargs = {
        "order_spec": spec,
        "intent": _long_intent(),
        "quote": {"symbol": "MNQ", "bid": 30920.0, "ask": 30920.25, "last": 30920.0},
    }

    live = build_exit_execution_plan(**kwargs, runtime_adapter="live")
    backtest = build_exit_execution_plan(**kwargs, runtime_adapter="backtest")
    simulation = build_exit_execution_plan(**kwargs, runtime_adapter="simulation")

    assert live.actions[0].model_dump(exclude_none=True) == backtest.actions[0].model_dump(exclude_none=True)
    assert live.actions[0].model_dump(exclude_none=True) == simulation.actions[0].model_dump(exclude_none=True)
    assert live.trace == backtest.trace == simulation.trace
