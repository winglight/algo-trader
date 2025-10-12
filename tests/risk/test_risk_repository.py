from __future__ import annotations

import pytest

from src.risk.models import LossLimit, PositionLimit, RiskRule, TrailingStopConfig
from tests.risk.conftest import _create_risk_repository


@pytest.mark.anyio("asyncio")
async def test_upsert_and_get_rule() -> None:
    repository, engine = await _create_risk_repository()
    try:
        rule = RiskRule(
            rule_id="rule-1",
            symbol="AAPL",
            position_limit=PositionLimit(max_net=5, max_long=10),
            loss_limit=LossLimit(max_unrealized=500.0),
            trailing_stop=TrailingStopConfig(price_distance=1.5),
            stop_loss_price=98.5,
            take_profit_price=112.0,
            max_loss_percent=0.05,
            max_time_span=90,
            auto_trailing=True,
            atr_params={"lookback": 14, "multiplier": 3.0},
            rule_type="trailing",
            notes="initial",
        )

        stored = await repository.upsert_rule(rule)
        assert stored.symbol == "AAPL"
        assert stored.position_limit is not None
        assert stored.position_limit.max_net == 5
        assert stored.loss_limit is not None
        assert stored.trailing_stop is not None
        assert stored.stop_loss_price == pytest.approx(98.5)
        assert stored.take_profit_price == pytest.approx(112.0)
        assert stored.max_loss_percent == pytest.approx(0.05)
        assert stored.max_time_span == 90
        assert stored.auto_trailing is True
        assert stored.atr_params == {"lookback": 14, "multiplier": 3.0}
        assert stored.rule_type == "trailing"

        fetched = await repository.get_rule("rule-1")
        assert fetched is not None
        assert fetched.notes == "initial"
        assert fetched.stop_loss_price == pytest.approx(98.5)
        assert fetched.auto_trailing is True

        updated_rule = RiskRule(
            rule_id=rule.rule_id,
            symbol=rule.symbol,
            enabled=rule.enabled,
            position_limit=rule.position_limit,
            loss_limit=rule.loss_limit,
            stop_loss_offset=rule.stop_loss_offset,
            take_profit_offset=rule.take_profit_offset,
            trailing_stop=rule.trailing_stop,
            stop_loss_price=rule.stop_loss_price,
            take_profit_price=115.0,
            max_loss_percent=0.04,
            max_time_span=120,
            auto_trailing=False,
            atr_params={"lookback": 21},
            rule_type="fixed",
            notes="updated",
        )
        updated = await repository.upsert_rule(updated_rule)
        assert updated.notes == "updated"
        assert updated.take_profit_price == pytest.approx(115.0)
        assert updated.auto_trailing is False
        assert updated.rule_type == "fixed"

        repeated = await repository.upsert_rule(updated_rule)
        assert repeated.notes == "updated"
        assert repeated.atr_params == {"lookback": 21}

    finally:
        await engine.dispose()


@pytest.mark.anyio("asyncio")
async def test_list_and_delete_rules() -> None:
    repository, engine = await _create_risk_repository()
    try:
        for idx in range(3):
            await repository.upsert_rule(
                RiskRule(
                    rule_id=f"rule-{idx}",
                    symbol=None,
                    position_limit=PositionLimit(max_net=idx + 1),
                    enabled=bool(idx % 2),
                )
            )

        rules = await repository.list_rules()
        assert len(rules) == 3
        assert {rule.rule_id for rule in rules} == {"rule-0", "rule-1", "rule-2"}

        await repository.delete_rule("rule-1")
        remaining = await repository.list_rules()
        assert {rule.rule_id for rule in remaining} == {"rule-0", "rule-2"}

    finally:
        await engine.dispose()
