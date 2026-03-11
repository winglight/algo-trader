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
