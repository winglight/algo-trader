"""Shared Strategy Studio research defaults.

Keep these helpers aligned with the Studio backtest/simulation forms. Research
scripts should not invent a separate execution protocol from the UI.
"""

from __future__ import annotations

import copy
from typing import Any, Iterable


EXIT_SCENARIO_TYPES = ("spec", "fixed", "atr", "trail_atr")


def primary_symbol(symbols: Iterable[str]) -> str:
    for symbol in symbols:
        normalized = str(symbol or "").strip().upper()
        if normalized:
            return normalized
    return "SPY"


def asset_defaults(symbols: Iterable[str]) -> dict[str, Any]:
    symbol = primary_symbol(symbols)
    if symbol == "MNQ":
        return {
            "defaultQuantity": 1,
            "fixedStopPoints": 40,
            "maxOrderQuantity": 1,
            "maxRiskPerTrade": 500,
            "dailyMaxLoss": 1500,
            "tickSize": 0.25,
        }
    return {
        "defaultQuantity": 100,
        "fixedStopPoints": 4,
        "maxOrderQuantity": 100,
        "maxRiskPerTrade": 500,
        "dailyMaxLoss": 1500,
        "tickSize": 0.01,
    }


def timeframe_minutes(timeframe: str) -> int:
    text = str(timeframe or "").strip().lower()
    if not text:
        return 1
    try:
        value = int(text[:-1])
    except ValueError:
        return 1
    unit = text[-1]
    if unit == "h":
        return value * 60
    if unit == "d":
        return value * 1440
    return value


def build_exit_engine_spec(
    exit_type: str,
    *,
    workflow_id: str,
    timeframe: str,
    symbols: Iterable[str],
    profit_loss_ratio: float = 2.0,
    atr_period: int = 14,
    atr_multiplier: float = 2.0,
    activate_at_rr: float = 1.0,
    max_holding_minutes: int = 0,
) -> dict[str, Any]:
    if exit_type == "spec" or exit_type not in EXIT_SCENARIO_TYPES:
        raise ValueError(f"unsupported exit type: {exit_type}")
    defaults = asset_defaults(symbols)
    max_holding_bars = (
        max(1, (max_holding_minutes + timeframe_minutes(timeframe) - 1) // timeframe_minutes(timeframe))
        if max_holding_minutes > 0
        else 0
    )
    if exit_type == "fixed":
        risk_rules: list[dict[str, Any]] = [
            {
                "ruleId": "hard_stop.fixed_points",
                "layer": "risk",
                "type": "hardStop",
                "enabled": True,
                "params": {"value": defaults["fixedStopPoints"], "orderType": "stop"},
            }
        ]
    else:
        risk_rules = [
            {
                "ruleId": "hard_stop.atr_multiple",
                "layer": "risk",
                "type": "hardStop",
                "enabled": True,
                "params": {"atrPeriod": atr_period, "atrMultiplier": atr_multiplier, "orderType": "stop"},
            }
        ]
    if max_holding_bars > 0:
        risk_rules.append(
            {
                "ruleId": "time_stop.not_profitable",
                "layer": "risk",
                "type": "timeStop",
                "enabled": True,
                "params": {"maxHoldingBars": max_holding_bars, "maxHoldingMinutes": max_holding_minutes},
            }
        )
    profit_rules = [
        {
            "ruleId": "take_profit.rr",
            "layer": "profit",
            "type": "takeProfit",
            "enabled": True,
            "params": {"rr": profit_loss_ratio, "action": "exit_position", "orderType": "limit"},
        }
    ]
    if exit_type == "trail_atr":
        profit_rules.append(
            {
                "ruleId": "trailing_stop.atr",
                "layer": "profit",
                "type": "trailingStop",
                "enabled": True,
                "params": {
                    "atrPeriod": atr_period,
                    "atrMultiplier": atr_multiplier,
                    "activateAtRR": activate_at_rr,
                    "monotonic": True,
                },
            }
        )
    return {
        "schemaVersion": "ee.v2",
        "eeSpecId": f"ee.{workflow_id}.{exit_type}",
        "enabled": True,
        "mode": "strategy_first",
        "fallbackPolicy": {"whenStrategyEEMissing": "fail", "whenRuleUnsupported": "fail"},
        "strategyEESpec": {
            "scope": "strategy_position",
            "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": timeframe, "priceSource": "close"},
            "layers": {"risk": risk_rules, "profit": profit_rules, "state": []},
            "arbitration": {"profitLayerMayOnlyTightenRisk": True},
        },
    }


def build_backtest_exit_engine(
    exit_type: str,
    *,
    workflow_id: str,
    timeframe: str,
    symbols: Iterable[str],
) -> dict[str, Any]:
    if exit_type == "spec":
        return {"source": "spec"}
    return {
        "id": exit_type,
        "source": "inline",
        "overrideId": exit_type,
        "overrideSpec": build_exit_engine_spec(
            exit_type,
            workflow_id=workflow_id,
            timeframe=timeframe,
            symbols=symbols,
        ),
    }


def build_minimal_risk_spec(*, workflow_id: str, symbols: Iterable[str], asset_class: str | None = None) -> dict[str, Any]:
    normalized_symbols = [str(item).strip().upper() for item in symbols if str(item).strip()]
    defaults = asset_defaults(normalized_symbols)
    return {
        "schemaVersion": "risk.v2",
        "riskSpecId": f"risk.{workflow_id}.minimal_guardrails",
        "enabled": True,
        "mode": "strategy_first",
        "scope": "strategy",
        "target": {
            "workflowId": workflow_id,
            "strategyId": workflow_id,
            "symbols": normalized_symbols,
            "assetClass": asset_class,
        },
        "fallbackPolicy": {
            "whenStrategyRiskMissing": "reject_spec",
            "whenSameSymbolConflicts": "strategy_overrides_asset",
            "whenRuleUnsupported": "reject_spec",
            "emitAuditEvent": True,
        },
        "rules": {
            "preEntry": [
                {
                    "ruleId": "daily_trade_limit.research_default",
                    "type": "daily_trade_limit",
                    "enabled": True,
                    "params": {"maxTradesPerDay": 20},
                }
            ],
            "order": [
                {
                    "ruleId": "max_order_quantity.research_default",
                    "type": "max_order_quantity",
                    "enabled": True,
                    "params": {"maxQuantity": defaults["maxOrderQuantity"]},
                },
                {
                    "ruleId": "max_risk_per_trade.research_default",
                    "type": "max_risk_per_trade",
                    "enabled": True,
                    "params": {"maxRiskPerTrade": defaults["maxRiskPerTrade"]},
                },
            ],
            "position": [
                {
                    "ruleId": "max_open_positions.research_default",
                    "type": "max_open_positions",
                    "enabled": True,
                    "params": {"maxOpenPositions": 1},
                }
            ],
            "account": [
                {
                    "ruleId": "daily_max_loss.research_default",
                    "type": "daily_max_loss",
                    "enabled": True,
                    "params": {"maxDailyLoss": defaults["dailyMaxLoss"]},
                }
            ],
        },
        "arbitration": {"decisionPolicy": "most_restrictive", "allowDegrade": True, "blockOnCritical": True},
        "telemetry": {"emitDecisionTrace": True, "emitRuleBreakdown": True},
    }


def build_order_spec(*, symbols: Iterable[str]) -> dict[str, Any]:
    defaults = asset_defaults(symbols)
    return {
        "schemaVersion": "order.v2",
        "id": "order_spec.marketable_limit_exit_protection",
        "type": "NON_OPTION_ORDER_SPEC",
        "enabled": True,
        "mode": "paper_or_research_only",
        "defaults": {
            "orderType": "limit",
            "timeInForce": "DAY",
            "allowLiveOrders": False,
            "requiresHumanReview": True,
        },
        "capabilities": {
            "allowedOrderTypes": ["MKT", "LMT"],
            "brokerSupportsStopOrders": False,
            "brokerSupportsTakeProfitOrders": False,
        },
        "entry": {"mode": "MARKETABLE_LIMIT", "limitFormula": "bid_ask_mid", "fallback": "REPRICE_ONCE"},
        "exit": {"mode": "MARKETABLE_LIMIT", "limitFormula": "bid_ask_mid", "fallback": "REPRICE_ONCE"},
        "riskGuards": {"maxSlippageTicks": 1, "rejectIfStaleQuoteSeconds": 10},
        "exitProtection": {
            "enabled": True,
            "scope": "strategy_symbol_position",
            "tickSize": defaults["tickSize"],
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
                    "requiresHumanReview": False,
                    "afterAttempts": 3,
                    "afterElapsedMs": 1500,
                },
            },
            "fastMarketGuard": {
                "enabled": True,
                "lookbackMs": 1000,
                "maxAdverseTicks": 12,
                "action": "wide_limit",
                "wideLimitSlippageTicks": 20,
            },
            "failurePolicy": {
                "freezeNewEntriesUntilFlat": True,
                "emitAuditEvent": True,
                "blockOnMissingQuote": True,
                "blockOnUnsupportedOrderType": True,
            },
            "telemetry": {"emitExecutionTrace": True, "emitAttemptEvents": True},
        },
    }


def build_simulation_spec(*, symbols: Iterable[str], timeframe: str) -> dict[str, Any]:
    return {
        "enabled": True,
        "defaultProfileId": "default_historical_replay",
        "profiles": [
            {
                "profileId": "default_historical_replay",
                "name": "Default Historical Replay",
                "simulationType": "HISTORICAL_REPLAY",
                "dataSource": {
                    "type": "HISTORICAL_BARS",
                    "subscriptionRefs": [
                        {"symbol": symbol, "stream": "bars", "timeframe": timeframe}
                        for symbol in [str(item).strip().upper() for item in symbols if str(item).strip()]
                    ],
                    "lookbackDays": 60,
                },
                "executionModel": {
                    "fillModel": "NEXT_BAR_OPEN",
                    "slippageModel": "FIXED_TICKS",
                    "fixedSlippageTicks": 1,
                    "commissionModel": "IBKR_DEFAULT",
                },
                "riskModel": {"useRiskSpec": True},
                "exitModel": {"useEESpec": True},
                "orderModel": {"useOrderSpec": True},
            }
        ],
    }


def workflow_runtime_specs(
    *,
    workflow_id: str,
    symbols: Iterable[str],
    timeframe: str,
    asset_class: str | None = None,
    include_ee_spec: bool = True,
    default_exit_type: str = "fixed",
) -> dict[str, Any]:
    specs = {
        "riskSpec": build_minimal_risk_spec(workflow_id=workflow_id, symbols=symbols, asset_class=asset_class),
        "orderSpec": build_order_spec(symbols=symbols),
    }
    if include_ee_spec:
        specs["eeSpec"] = build_exit_engine_spec(
            default_exit_type,
            workflow_id=workflow_id,
            timeframe=timeframe,
            symbols=symbols,
        )
    return specs


def apply_runtime_and_simulation_specs(
    workflow: dict[str, Any],
    *,
    symbols: Iterable[str],
    timeframe: str,
    asset_class: str | None = None,
    include_ee_spec: bool = True,
) -> dict[str, Any]:
    patched = copy.deepcopy(workflow)
    workflow_id = str(patched.get("workflowId") or "")
    patched["runtimeSpecs"] = {
        **dict(patched.get("runtimeSpecs") or {}),
        **workflow_runtime_specs(
            workflow_id=workflow_id,
            symbols=symbols,
            timeframe=timeframe,
            asset_class=asset_class,
            include_ee_spec=include_ee_spec,
        ),
    }
    patched["simulationSpec"] = build_simulation_spec(symbols=symbols, timeframe=timeframe)
    return patched
