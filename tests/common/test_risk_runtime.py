from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ati_shared_sdk.common.risk_runtime import (
    SUPPORTED_RUNTIME_RISK_RULE_SCOPES,
    evaluate_runtime_risk_rule,
    historical_market_close_protection_exit,
)


_RUNTIME_RISK_SMOKE_PARAMS = {
    "daily_trade_limit": {"maxTradesPerDay": 10},
    "time_window_gate": {"allowedWindows": [{"start": "00:00", "end": "23:59"}]},
    "market_close_protection": {
        "timezone": "America/New_York",
        "marketCloseTime": "17:00",
        "marketReopenTime": "18:00",
        "noEntryBeforeCloseMinutes": 60,
        "forceCloseBeforeCloseMinutes": 30,
        "forceClosePosition": True,
    },
    "loss_streak_gate": {"maxLossStreak": 3},
    "event_blackout_gate": {"windows": []},
    "cooldown_after_order": {"cooldownSeconds": 60},
    "entry_location_gate": {"referencePrice": 100, "maxDistancePoints": 10},
    "market_data_freshness_gate": {"maxAgeSeconds": 60},
    "regime_filter_gate": {"allowedRegimes": ["trend"]},
    "max_order_quantity": {"maxQuantity": 10},
    "max_notional": {"maxNotional": 100000},
    "max_risk_per_trade": {"maxRiskPerTrade": 1000, "stopDistancePoints": 5, "pointValue": 2},
    "duplicate_order_guard": {"windowSeconds": 60},
    "slippage_guard": {"maxSlippageTicks": 10},
    "stale_quote_reject": {"rejectIfStaleQuoteSeconds": 60},
    "limit_price_band": {"maxDistanceTicks": 10, "tickSize": 0.25},
    "daily_max_loss": {"dailyMaxLoss": 1000},
    "max_open_positions": {"maxOpenPositions": 10},
    "max_symbol_position": {"maxSymbolPosition": 10},
    "reduce_on_risk_score": {"degradeThreshold": 0.7, "blockThreshold": 0.9},
    "max_unrealized_loss": {"maxUnrealizedLoss": 1000},
    "max_position_age": {"maxAgeMinutes": 60},
    "max_drawdown": {"maxDrawdownPct": 0.2},
    "max_margin_usage": {"maxMarginUsagePct": 0.9},
    "global_halt": {},
    "loss_streak_days": {"maxLossStreakDays": 3},
    "feature_predicate_gate": {"path": "signal.action", "operator": "eq", "value": "BUY"},
    "reference_stop_distance_band": {"referencePath": "signal.entryPrice", "bufferTicks": 1},
    "risk_budget_position_sizing": {"riskPct": 0.01},
    "pending_order_max_age": {"maxBars": 5},
    "pending_order_reference_invalidation": {"leftPath": "signal.price", "rightPath": "signal.entryPrice", "operator": "lt"},
    "cooldown_after_realized_loss": {"seconds": 60},
    "period_loss_budget": {"period": "day", "maxLoss": 1000},
    "equity_floor": {"initialBalance": 100000, "amount": 1000},
    "period_loss_limit": {"window": "day", "amount": 1000},
    "period_profit_cap": {"window": "day", "amount": 1000},
    "period_profit_objective": {"window": "day", "amount": 1000},
    "best_period_ratio": {"maxRatio": 0.5},
    "minimum_active_periods": {"period": "day", "minimum": 5},
    "position_limit": {
        "defaultMultiplier": 1,
        "maxMiniEquivalent": 10,
    },
    "event_exposure_limit": {"maxExposure": 1000},
    "payout_cycle_gate": {"window": "payout_cycle"},
}

_RUNTIME_RISK_SMOKE_SIGNAL = {
    "symbol": "MNQ",
    "side": "BUY",
    "action": "BUY",
    "quantity": 1,
    "price": 100,
    "entryPrice": 100,
    "limitPrice": 100,
    "lastPrice": 100,
    "timestamp": "2026-04-27T14:40:00+00:00",
    "quoteTimestamp": "2026-04-27T14:39:55+00:00",
    "dataAgeSeconds": 1,
    "regime": "trend",
    "riskScore": 0.1,
    "unrealizedPnl": 0,
    "entryTimestamp": "2026-04-27T14:35:00+00:00",
    "dailyPnl": 0,
    "drawdownPct": 0,
    "marginUsagePct": 0.1,
    "globalHaltActive": False,
    "lossStreak": 0,
    "lossStreakDays": 0,
    "estimatedSlippageTicks": 1,
}


@pytest.mark.parametrize("rule_type", sorted(SUPPORTED_RUNTIME_RISK_RULE_SCOPES))
def test_declared_runtime_risk_rule_types_dispatch_to_shared_evaluator(rule_type: str) -> None:
    scopes = SUPPORTED_RUNTIME_RISK_RULE_SCOPES[rule_type]
    scope = sorted(scopes)[0]

    result = evaluate_runtime_risk_rule(
        {"ruleId": f"{rule_type}.smoke", "type": rule_type, "params": _RUNTIME_RISK_SMOKE_PARAMS[rule_type]},
        scope=scope,
        signal=_RUNTIME_RISK_SMOKE_SIGNAL,
        trade_count_by_day={"2026-04-27": 0},
        last_order_by_key={},
        positions_by_symbol={"MNQ": 0},
    )

    assert result is not None
    assert result["type"] == rule_type
    assert result["scope"] == scope


def test_runtime_risk_rule_daily_trade_limit_blocks_after_count() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "daily_trade_limit.default",
            "type": "daily_trade_limit",
            "params": {"maxTradesPerDay": 1},
        },
        scope="preEntry",
        signal={"timestamp": "2026-04-27T14:40:00+00:00"},
        trade_count_by_day={"2026-04-27": 1},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["currentTradesForDay"] == 1


def test_market_close_protection_blocks_entries_and_flattens_before_mnq_break() -> None:
    rule = {
        "ruleId": "market_close_protection.default",
        "type": "market_close_protection",
        "params": {
            "timezone": "America/New_York",
            "marketCloseTime": "17:00",
            "marketReopenTime": "18:00",
            "noEntryBeforeCloseMinutes": 60,
            "forceCloseBeforeCloseMinutes": 30,
            "forceClosePosition": True,
        },
    }

    before_cutoff = evaluate_runtime_risk_rule(
        rule,
        scope="preEntry",
        signal={"timestamp": "2026-07-08T19:59:00+00:00"},
    )
    no_entry = evaluate_runtime_risk_rule(
        rule,
        scope="preEntry",
        signal={"timestamp": "2026-07-08T20:00:00+00:00"},
    )
    flatten = evaluate_runtime_risk_rule(
        rule,
        scope="position",
        signal={"timestamp": "2026-07-08T20:30:00+00:00"},
    )
    reopened = evaluate_runtime_risk_rule(
        rule,
        scope="preEntry",
        signal={"timestamp": "2026-07-08T22:00:00+00:00"},
    )

    assert before_cutoff is not None and before_cutoff["decision"] == "allow"
    assert no_entry is not None and no_entry["decision"] == "block"
    assert no_entry["metrics"]["localTimestamp"].startswith("2026-07-08T16:00:00")
    assert flatten is not None and flatten["decision"] == "block"
    assert flatten["action"] == "flatten"
    assert reopened is not None and reopened["decision"] == "allow"


def test_historical_market_close_protection_uses_last_causal_bar_open() -> None:
    params = {
        "timezone": "America/Chicago",
        "marketCloseTime": "15:10",
        "marketReopenTime": "17:00",
        "noEntryBeforeCloseMinutes": 5,
        "forceCloseBeforeCloseMinutes": 2,
        "forceClosePosition": True,
    }
    before = historical_market_close_protection_exit(
        {"timestamp": "2026-07-08T20:00:00Z", "open": 22000},
        "5m",
        params,
        symbol="MNQ",
    )
    exit_intent = historical_market_close_protection_exit(
        {"timestamp": "2026-07-08T20:05:00Z", "open": 22010},
        "5m",
        params,
        symbol="MNQ",
    )

    assert before is None
    assert exit_intent is not None
    assert exit_intent["timestamp"].isoformat() == "2026-07-08T20:05:00+00:00"
    assert exit_intent["price"] == 22010


def test_market_close_protection_uses_symbol_specific_sessions() -> None:
    rule = {
        "ruleId": "market_close_protection.default",
        "type": "market_close_protection",
        "params": {
            "sessions": [
                {
                    "symbols": ["MNQ", "MES"],
                    "timezone": "America/New_York",
                    "marketCloseTime": "17:00",
                    "marketReopenTime": "18:00",
                },
                {
                    "symbols": ["SPY", "QQQ"],
                    "timezone": "America/New_York",
                    "marketCloseTime": "16:00",
                    "marketReopenTime": "09:30",
                },
            ],
            "noEntryBeforeCloseMinutes": 60,
            "forceCloseBeforeCloseMinutes": 30,
            "forceClosePosition": True,
        },
    }

    spy_blocked = evaluate_runtime_risk_rule(
        rule,
        scope="preEntry",
        signal={"symbol": "SPY", "timestamp": "2026-07-08T19:00:00+00:00"},
    )
    mnq_allowed = evaluate_runtime_risk_rule(
        rule,
        scope="preEntry",
        signal={"symbol": "MNQ", "timestamp": "2026-07-08T19:00:00+00:00"},
    )

    assert spy_blocked is not None and spy_blocked["decision"] == "block"
    assert spy_blocked["metrics"]["marketCloseTime"] == "16:00"
    assert mnq_allowed is not None and mnq_allowed["decision"] == "allow"
    assert mnq_allowed["metrics"]["marketCloseTime"] == "17:00"


def test_runtime_risk_rule_cooldown_after_order_is_side_aware() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "cooldown.default",
            "type": "cooldown_after_order",
            "params": {"cooldownSeconds": 600},
        },
        scope="order",
        signal={"timestamp": "2026-04-27T14:40:00+00:00", "symbol": "MNQ", "side": "BUY"},
        last_order_by_key={"MNQ|BUY": datetime(2026, 4, 27, 14, 35, tzinfo=UTC)},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["elapsedSeconds"] == pytest.approx(300)


def test_runtime_risk_rule_loss_streak_gate_blocks() -> None:
    result = evaluate_runtime_risk_rule(
        {"ruleId": "loss_streak.default", "type": "loss_streak_gate", "params": {"maxLossStreak": 3}},
        scope="preEntry",
        signal={"lossStreak": 3},
    )

    assert result is not None
    assert result["decision"] == "block"


def test_runtime_risk_rule_event_blackout_gate_blocks_matching_window() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "event_blackout.default",
            "type": "event_blackout_gate",
            "params": {
                "windows": [
                    {
                        "start": "2026-04-27T14:00:00+00:00",
                        "end": "2026-04-27T15:00:00+00:00",
                        "label": "FOMC",
                    }
                ]
            },
        },
        scope="preEntry",
        signal={"timestamp": "2026-04-27T14:40:00+00:00"},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["matchedWindow"]["label"] == "FOMC"


def test_runtime_risk_rule_entry_location_degrades_quantity() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "entry_location.default",
            "type": "entry_location_gate",
            "params": {
                "referencePrice": 100,
                "degradeDistancePoints": 2,
                "maxDistancePoints": 10,
                "degradePositionMultiplier": 0.25,
            },
        },
        scope="preEntry",
        signal={"price": 105, "entryPrice": 105, "quantity": 4},
        default_quantity=2,
    )

    assert result is not None
    assert result["decision"] == "degrade"
    assert result["adjustment"]["effectiveQuantity"] == pytest.approx(1)


def test_runtime_risk_rule_max_order_quantity_blocks() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "max_order_quantity.default",
            "type": "max_order_quantity",
            "params": {"maxQuantity": 1},
        },
        scope="order",
        signal={"quantity": 2},
        default_quantity=1,
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["quantity"] == pytest.approx(2)


def test_runtime_risk_rule_slippage_guard_blocks() -> None:
    result = evaluate_runtime_risk_rule(
        {"ruleId": "order.slippage", "type": "slippage_guard", "params": {"maxSlippageTicks": 1}},
        scope="order",
        signal={"estimatedSlippageTicks": 2},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["slippageTicks"] == pytest.approx(2)


def test_runtime_risk_rule_stale_quote_reject_blocks() -> None:
    result = evaluate_runtime_risk_rule(
        {"ruleId": "order.stale_quote", "type": "stale_quote_reject", "params": {"rejectIfStaleQuoteSeconds": 5}},
        scope="order",
        signal={
            "timestamp": "2026-04-27T14:40:10+00:00",
            "quoteTimestamp": "2026-04-27T14:40:00+00:00",
        },
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["quoteAgeSeconds"] == pytest.approx(10)


def test_runtime_risk_rule_limit_price_band_blocks() -> None:
    result = evaluate_runtime_risk_rule(
        {"ruleId": "order.limit_band", "type": "limit_price_band", "params": {"maxDistanceTicks": 2, "tickSize": 0.25}},
        scope="order",
        signal={"limitPrice": 101.0, "lastPrice": 100.0},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["distancePoints"] == pytest.approx(1.0)


def test_runtime_risk_rule_max_risk_per_trade_blocks_with_stop_distance() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "max_risk_per_trade.default",
            "type": "max_risk_per_trade",
            "params": {"maxRiskPerTrade": 10, "stopDistancePoints": 8, "pointValue": 2},
        },
        scope="order",
        signal={"quantity": 1},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["estimatedRisk"] == pytest.approx(16)


def test_runtime_risk_rule_max_risk_per_trade_uses_atr_multiple() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "max_risk_per_trade.default",
            "type": "max_risk_per_trade",
            "params": {"maxRiskPerTrade": 20, "pointValue": 2},
        },
        scope="order",
        signal={"quantity": 1, "atr": 4.0, "atrMultiple": 1.25},
    )

    assert result is not None
    assert result["decision"] == "allow"
    assert result["metrics"]["estimatedRisk"] == pytest.approx(10)


def test_runtime_risk_rule_duplicate_order_guard_blocks_recent_signal() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "duplicate_order_guard.default",
            "type": "duplicate_order_guard",
            "params": {"windowSeconds": 600},
        },
        scope="order",
        signal={"timestamp": "2026-04-27T14:40:00+00:00", "symbol": "MNQ", "side": "BUY"},
        last_order_by_key={"MNQ|BUY": datetime(2026, 4, 27, 14, 35, tzinfo=UTC)},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["elapsedSeconds"] == pytest.approx(300)


def test_runtime_risk_rule_account_daily_max_loss_requires_configured_pnl() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "account.daily_max_loss",
            "type": "daily_max_loss",
            "params": {"dailyMaxLoss": 500},
        },
        scope="account",
        signal={},
    )

    assert result is not None
    assert result["decision"] == "not_evaluated"
    assert "PnL input unavailable" in result["reason"]


def test_runtime_risk_rule_max_open_positions_blocks_new_symbol() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.max_open",
            "type": "max_open_positions",
            "params": {"maxOpenPositions": 1},
        },
        scope="position",
        signal={"symbol": "MNQ", "quantity": 1},
        positions_by_symbol={"MES": 1},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["currentOpenPositions"] == 1
    assert result["metrics"]["proposedOpenPositions"] == 2


def test_runtime_risk_rule_max_open_positions_blocks_same_symbol_add_on() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.max_open",
            "type": "max_open_positions",
            "params": {"maxOpenPositions": 1},
        },
        scope="position",
        signal={"symbol": "MNQ", "side": "BUY", "quantity": 1},
        positions_by_symbol={"MNQ": 1},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["currentOpenPositions"] == 1
    assert result["metrics"]["proposedOpenPositions"] == 1
    assert result["metrics"]["isReducingExistingPosition"] is False


def test_runtime_risk_rule_max_open_positions_allows_reducing_existing_position() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.max_open",
            "type": "max_open_positions",
            "params": {"maxOpenPositions": 1},
        },
        scope="position",
        signal={"symbol": "MNQ", "side": "SELL", "quantity": 1},
        positions_by_symbol={"MNQ": 1},
    )

    assert result is not None
    assert result["decision"] == "allow"
    assert result["metrics"]["currentOpenPositions"] == 1
    assert result["metrics"]["isReducingExistingPosition"] is True


def test_runtime_risk_rule_max_symbol_position_blocks_added_quantity() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.max_symbol",
            "type": "max_symbol_position",
            "params": {"maxSymbolPosition": 2},
        },
        scope="position",
        signal={"symbol": "MNQ", "quantity": 2},
        positions_by_symbol={"MNQ": 1},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["currentPosition"] == pytest.approx(1)
    assert result["metrics"]["proposedPosition"] == pytest.approx(3)


def test_runtime_risk_rule_max_notional_blocks_when_entry_price_is_missing() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "order.max_notional",
            "type": "max_notional",
            "params": {"maxNotional": 500},
        },
        scope="order",
        signal={"symbol": "MNQ", "quantity": 2},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert "missing entry price" in result["reason"]


def test_runtime_risk_rule_reduce_on_risk_score_blocks_at_block_threshold() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.reduce_risk_score",
            "type": "reduce_on_risk_score",
            "params": {"degradeThreshold": 0.7, "blockThreshold": 0.9},
        },
        scope="position",
        signal={"riskScore": 0.95, "quantity": 2},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["riskScore"] == pytest.approx(0.95)


def test_runtime_risk_rule_reduce_on_risk_score_degrades_quantity() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.reduce_risk_score",
            "type": "reduce_on_risk_score",
            "params": {"degradeThreshold": 0.7, "blockThreshold": 0.9, "degradePositionMultiplier": 0.25},
        },
        scope="position",
        signal={"riskScore": 0.8, "quantity": 4},
    )

    assert result is not None
    assert result["decision"] == "degrade"
    assert result["adjustment"]["effectiveQuantity"] == pytest.approx(1)
    assert result["adjustment"]["quantityMultiplier"] == pytest.approx(0.25)


def test_runtime_risk_rule_max_unrealized_loss_blocks_from_signal_pnl() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.max_unrealized_loss",
            "type": "max_unrealized_loss",
            "params": {"maxUnrealizedLoss": 500},
        },
        scope="position",
        signal={"unrealizedPnl": -750},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["unrealizedPnl"] == pytest.approx(-750)


def test_runtime_time_window_uses_persisted_utc_dst_boundaries() -> None:
    params = {
        "timezone": "America/New_York",
        "windows": [
            {
                "windowId": "RTH",
                "label": "RTH",
                "startUtcStandard": "14:30",
                "endUtcStandard": "21:00",
                "startUtcDaylight": "13:30",
                "endUtcDaylight": "20:00",
            }
        ],
    }
    summer = evaluate_runtime_risk_rule(
        {"ruleId": "rth", "type": "time_window_gate", "params": params},
        scope="preEntry",
        signal={"timestamp": "2026-07-15T13:30:00Z"},
    )
    winter = evaluate_runtime_risk_rule(
        {"ruleId": "rth", "type": "time_window_gate", "params": params},
        scope="preEntry",
        signal={"timestamp": "2026-01-15T13:30:00Z"},
    )

    assert summer is not None and summer["decision"] == "allow"
    assert winter is not None and winter["decision"] == "block"


def test_runtime_cooldown_after_realized_loss_uses_canonical_threshold() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "loss-cooldown",
            "type": "cooldown_after_realized_loss",
            "params": {"cooldownSeconds": 900},
        },
        scope="preEntry",
        signal={"timestamp": "2026-07-15T14:10:00Z"},
        runtime_context={
            "clock": {"timestamp": "2026-07-15T14:10:00Z"},
            "lifecycle": {"lastRealizedLossAt": "2026-07-15T14:00:00Z"},
        },
    )

    assert result is not None and result["decision"] == "block"
    assert result["metrics"]["remainingSeconds"] == pytest.approx(300)


def test_runtime_risk_rule_max_position_age_blocks_from_entry_timestamp() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "position.max_age",
            "type": "max_position_age",
            "params": {"maxAgeMinutes": 30},
        },
        scope="position",
        signal={
            "timestamp": "2026-04-27T15:10:00+00:00",
            "entryTimestamp": "2026-04-27T14:35:00+00:00",
        },
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["metrics"]["positionAgeSeconds"] == pytest.approx(2100)


def test_runtime_risk_rule_account_rules_block_from_signal_inputs() -> None:
    drawdown = evaluate_runtime_risk_rule(
        {"ruleId": "account.max_drawdown", "type": "max_drawdown", "params": {"maxDrawdownPct": 0.1}},
        scope="account",
        signal={"drawdownPct": 0.12},
    )
    margin = evaluate_runtime_risk_rule(
        {"ruleId": "account.max_margin", "type": "max_margin_usage", "params": {"maxMarginUsagePct": 0.8}},
        scope="account",
        signal={"marginUsagePct": 0.85},
    )
    halt = evaluate_runtime_risk_rule(
        {"ruleId": "account.global_halt", "type": "global_halt", "params": {}},
        scope="account",
        signal={"globalHaltActive": True},
    )
    streak = evaluate_runtime_risk_rule(
        {"ruleId": "account.loss_streak", "type": "loss_streak_days", "params": {"maxLossStreakDays": 3}},
        scope="account",
        signal={"lossStreakDays": 3},
    )

    assert drawdown is not None and drawdown["decision"] == "block"
    assert margin is not None and margin["decision"] == "block"
    assert halt is not None and halt["decision"] == "block"
    assert streak is not None and streak["decision"] == "block"
