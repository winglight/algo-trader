from __future__ import annotations

from src.strategy.orders_client import AsyncOrdersClient, StrategyOrderExecutor


def test_build_risk_summary_includes_permitted_reason_without_evaluations() -> None:
    executor = StrategyOrderExecutor(AsyncOrdersClient("http://127.0.0.1:8101"))

    summary = executor._build_risk_summary(
        {
            "risk_engine": {
                "permitted": True,
                "evaluations": [],
            }
        }
    )

    assert summary == "risk_engine: permitted (no blocking events returned)"


def test_build_risk_summary_includes_evaluation_message() -> None:
    executor = StrategyOrderExecutor(AsyncOrdersClient("http://127.0.0.1:8101"))

    summary = executor._build_risk_summary(
        {
            "risk_engine": {
                "permitted": False,
                "reason": "risk_global_halt",
                "evaluations": [
                    {
                        "code": "global_halt:daily",
                        "passed": False,
                        "message": "Global halt is active; order submission is blocked until cleared",
                        "current_value": None,
                        "threshold": None,
                    }
                ],
            }
        }
    )

    assert "global_halt:daily" in summary
    assert "Global halt is active; order submission is blocked until cleared" in summary


def test_build_blocked_risk_alert_payload_prefers_risk_engine_message_and_unique_id() -> None:
    executor = StrategyOrderExecutor(AsyncOrdersClient("http://127.0.0.1:8101"))

    payload = executor._build_blocked_risk_alert_payload(
        strategy_id="1",
        strategy_name="Demo",
        symbol="M2K",
        side="BUY",
        quantity=1.0,
        current_position=0.0,
        message="risk_global_halt",
        reason="risk_global_halt",
        risk_checks={
            "risk_engine": {
                "permitted": False,
                "reason": "risk_global_halt",
                "evaluations": [
                    {
                        "code": "global_halt:daily",
                        "passed": False,
                        "message": "全局风控已暂停开仓/下单；触发条件：当日PnL -1200.00 ≤ 阈值 -1000.00；剩余中断：2小时",
                        "details": {
                            "rule_id": "global_halt:daily",
                            "level": "critical",
                            "metrics": {
                                "event": "GLOBAL_TRADING_HALTED",
                                "daily_pnl": -1200.0,
                                "remaining_duration": "2小时",
                            },
                            "actions": [
                                {
                                    "action": "BLOCK_ORDER",
                                    "symbol": "M2K",
                                    "side": "BUY",
                                    "quantity": 1.0,
                                }
                            ],
                        },
                    }
                ],
            }
        },
    )

    assert payload["id"].startswith("1:M2K:global_halt:daily:")
    assert payload["rule_id"] == "global_halt:daily"
    assert payload["message"].startswith("全局风控已暂停开仓/下单")
    assert payload["level"] == "critical"
    assert payload["metrics"]["event"] == "GLOBAL_TRADING_HALTED"
    assert payload["metrics"]["remaining_duration"] == "2小时"
