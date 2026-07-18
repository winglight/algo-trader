from datetime import datetime, timezone

from ati_shared_sdk.common.strategy_runtime_simulation import evaluate_strategy_runtime_simulation


def test_strategy_runtime_simulation_disabled_allows_order() -> None:
    decision = evaluate_strategy_runtime_simulation(
        simulation_spec=None,
        order={},
        symbol="MNQ",
        side="BUY",
        quantity=1,
        order_type="MARKET",
        invoker_price=100.0,
        evaluated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert decision.status == "disabled"
    assert decision.action == "allow"
    assert decision.trace["enabled"] is False


def test_strategy_runtime_simulation_blocks_on_threshold_breach() -> None:
    decision = evaluate_strategy_runtime_simulation(
        simulation_spec={
            "enabled": True,
            "runtime": {
                "enabled": True,
                "mode": "block",
                "thresholds": {"maxPLoss": 0.2},
            },
        },
        order={},
        symbol="MNQ",
        side="BUY",
        quantity=10,
        order_type="MARKET",
        invoker_price=100.0,
        limit_price=90.0,
        evaluated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert decision.status == "blocked"
    assert decision.action == "block"
    assert decision.reason == "strategy_simulation_threshold_breach"
    assert decision.trace["breaches"][0]["threshold"] == "maxPLoss"


def test_strategy_runtime_simulation_degrades_on_threshold_breach() -> None:
    decision = evaluate_strategy_runtime_simulation(
        simulation_spec={
            "enabled": True,
            "runtime": {
                "enabled": True,
                "mode": "degrade",
                "thresholds": {"maxExpectedSlippage": 2},
                "degrade": {
                    "quantityMultiplier": 0.5,
                    "orderType": "LIMIT",
                    "limitOffsetTicks": 2,
                    "tickSize": 0.25,
                },
            },
        },
        order={},
        symbol="MNQ",
        side="BUY",
        quantity=4,
        order_type="MARKET",
        invoker_price=100.0,
        evaluated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert decision.status == "degraded"
    assert decision.action == "degrade"
    assert decision.adjusted_quantity == 2
    assert decision.adjusted_order_type == "LIMIT"
    assert decision.adjusted_limit_price == 99.5
    assert decision.trace["adjustment"]["quantity"] == 2


def test_strategy_runtime_simulation_requires_price_input() -> None:
    decision = evaluate_strategy_runtime_simulation(
        simulation_spec={"enabled": True, "runtime": {"mode": "block"}},
        order={},
        symbol="MNQ",
        side="BUY",
        quantity=1,
        order_type="MARKET",
        evaluated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert decision.status == "not_evaluated"
    assert decision.action == "allow"
    assert decision.reason == "strategy_simulation_price_unavailable"
