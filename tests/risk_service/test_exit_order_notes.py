from __future__ import annotations

from datetime import datetime, timezone

from ati_shared_sdk.common.orders import OrderSide
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel, RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService


def test_strategy_exit_submission_includes_trigger_message_and_threshold_metadata() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="13",
            symbol="M2K",
            enabled=True,
            stop_loss_offset=1.0,
            take_profit_offset=2.0,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"15","exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )
    action = RiskAction(
        action=RiskActionType.CLOSE_POSITION,
        symbol="M2K",
        side=OrderSide.SELL,
        quantity=1.0,
        description="Exit position due to risk rule",
    )
    event = RiskEvent(
        rule_id="13",
        symbol="M2K",
        message="Price 2627.00 fell 0.22 below stop threshold 2627.22",
        level=RiskEventLevel.CRITICAL,
        created_at=datetime.now(timezone.utc),
        metrics={
            "market_price": 2627.0,
            "avg_cost": 2629.724,
            "position": 1.0,
            "stop_threshold": 2627.2168571428574,
            "atr_value": 2.5071428571428567,
        },
        actions=(action,),
    )

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert "Price 2627.00 fell 0.22 below stop threshold 2627.22" in (submission.notes or "")
    assert "strategy_exit_stop_loss" in (submission.notes or "")
    metadata = (submission.raw_payload or {}).get("metadata") or {}
    assert metadata.get("stop_threshold") == 2627.2168571428574
    assert metadata.get("atr_value") == 2.5071428571428567


def test_stock_exit_submission_routes_via_smart_and_preserves_primary_exchange() -> None:
    service = RiskService(RiskServiceSettings())
    action = RiskAction(
        action=RiskActionType.CLOSE_POSITION,
        symbol="SPY",
        side=OrderSide.SELL,
        quantity=10.0,
        description="Exit position due to risk rule",
    )
    event = RiskEvent(
        rule_id="spy-exit",
        symbol="SPY",
        message="Position 301.00 breaches net limit 50.00",
        level=RiskEventLevel.CRITICAL,
        created_at=datetime.now(timezone.utc),
        metrics={"position": 301.0},
        actions=(action,),
    )

    position = type(
        "Position",
        (),
        {
            "account": "DU123",
            "sec_type": "STK",
            "exchange": "ARCA",
            "currency": "USD",
            "avg_cost": 740.0,
        },
    )()

    submission = service._build_order_submission(event, action, position=position)

    assert submission is not None
    assert submission.exchange == "SMART"
    assert submission.primary_exchange == "ARCA"
