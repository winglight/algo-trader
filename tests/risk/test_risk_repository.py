from __future__ import annotations

import pytest

from src.risk.models import (
    AtrTrailingConfig,
    LossLimit,
    PositionLimit,
    RiskRule,
    TrailingStopConfig,
)
from src.risk_service.schemas import RiskRulePayload
from tests.risk.conftest import _create_risk_repository


@pytest.mark.anyio("asyncio")
async def test_upsert_and_get_rule() -> None:
    repository, engine = await _create_risk_repository()
    try:
        rule = RiskRule(
            id="rule-1",
            symbol="AAPL",
            position_limit=PositionLimit(max_net=5, max_long=10),
            loss_limit=LossLimit(max_unrealized=500.0),
            trailing_stop=TrailingStopConfig(price_distance=1.5),
            stop_loss_price=98.5,
            take_profit_price=112.0,
            max_loss_percent=0.05,
            max_time_span=90,
            auto_trailing=True,
            atr_params=AtrTrailingConfig(lookback=14, multiplier=3.0),
            atr_day_percentage=0.3,
            session_decay=0.4,
            rule_type="trailing",
            notes="initial",
        )

        stored = await repository.upsert_rule(rule)
        assert stored.symbol == "AAPL"
        assert stored.id == str(stored.db_id)
        assert stored.position_limit is not None
        assert stored.position_limit.max_net == 5
        assert stored.loss_limit is not None
        assert stored.trailing_stop is not None
        assert stored.stop_loss_price == pytest.approx(98.5)
        assert stored.take_profit_price == pytest.approx(112.0)
        assert stored.max_loss_percent == pytest.approx(0.05)
        assert stored.max_time_span == 90
        assert stored.auto_trailing is True
        assert isinstance(stored.atr_params, AtrTrailingConfig)
        assert stored.atr_params.lookback == 14
        assert stored.atr_params.multiplier == pytest.approx(3.0)
        assert stored.atr_day_percentage == pytest.approx(0.3)
        assert stored.session_decay == pytest.approx(0.4)
        assert stored.rule_type == "trailing"
        assert stored.db_id is not None

        fetched = await repository.get_rule(str(stored.db_id))
        assert fetched is not None
        assert fetched.notes == "initial"
        assert fetched.stop_loss_price == pytest.approx(98.5)
        assert fetched.auto_trailing is True
        assert fetched.atr_day_percentage == pytest.approx(0.3)
        assert fetched.session_decay == pytest.approx(0.4)
        assert fetched.db_id == stored.db_id

        updated_rule = RiskRule(
            id=rule.id,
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
            atr_params=AtrTrailingConfig(lookback=21),
            atr_day_percentage=0.2,
            session_decay=0.25,
            rule_type="fixed",
            notes="updated",
            db_id=stored.db_id,
        )
        updated = await repository.upsert_rule(updated_rule)
        assert updated.notes == "updated"
        assert updated.take_profit_price == pytest.approx(115.0)
        assert updated.auto_trailing is False
        assert updated.atr_day_percentage == pytest.approx(0.2)
        assert updated.session_decay == pytest.approx(0.25)
        assert updated.rule_type == "fixed"
        assert updated.db_id == stored.db_id

        repeated = await repository.upsert_rule(updated_rule)
        assert repeated.notes == "updated"
        assert isinstance(repeated.atr_params, AtrTrailingConfig)
        assert repeated.atr_params.lookback == 21
        assert repeated.atr_day_percentage == pytest.approx(0.2)
        assert repeated.session_decay == pytest.approx(0.25)
        assert repeated.db_id == stored.db_id

    finally:
        await engine.dispose()


def test_risk_rule_payload_roundtrip_preserves_db_id() -> None:
    rule = RiskRule(id="persisted", symbol="ES", db_id=123)

    payload = RiskRulePayload.from_domain(rule)
    assert payload.db_id == 123

    restored = payload.to_domain()
    assert restored.db_id == 123


@pytest.mark.anyio("asyncio")
async def test_list_and_delete_rules() -> None:
    repository, engine = await _create_risk_repository()
    try:
        ids: list[int] = []
        for idx in range(3):
            stored = await repository.upsert_rule(
                RiskRule(
                    id=f"rule-{idx}",
                    symbol=None,
                    position_limit=PositionLimit(max_net=idx + 1),
                    enabled=bool(idx % 2),
                )
            )
            assert stored.db_id is not None
            ids.append(stored.db_id)

        rules = await repository.list_rules()
        assert len(rules) == 3
        assert {rule.db_id for rule in rules} == set(ids)

        await repository.delete_rule(str(ids[1]))
        remaining = await repository.list_rules()
        assert {rule.db_id for rule in remaining} == {ids[0], ids[2]}

    finally:
        await engine.dispose()
