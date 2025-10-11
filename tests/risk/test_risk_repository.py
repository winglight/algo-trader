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
            notes="initial",
        )

        stored = await repository.upsert_rule(rule)
        assert stored.symbol == "AAPL"
        assert stored.position_limit is not None
        assert stored.position_limit.max_net == 5
        assert stored.loss_limit is not None
        assert stored.trailing_stop is not None

        fetched = await repository.get_rule("rule-1")
        assert fetched is not None
        assert fetched.notes == "initial"

        updated_rule = RiskRule(
            rule_id=rule.rule_id,
            symbol=rule.symbol,
            enabled=rule.enabled,
            position_limit=rule.position_limit,
            loss_limit=rule.loss_limit,
            stop_loss_offset=rule.stop_loss_offset,
            take_profit_offset=rule.take_profit_offset,
            trailing_stop=rule.trailing_stop,
            notes="updated",
        )
        updated = await repository.upsert_rule(updated_rule)
        assert updated.notes == "updated"

        repeated = await repository.upsert_rule(updated_rule)
        assert repeated.notes == "updated"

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
