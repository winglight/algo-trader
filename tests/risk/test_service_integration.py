from __future__ import annotations

from collections import Counter

import pytest

from src.orders.models import OrderSide
from src.risk.engine import OrderEvaluationContext, PositionRiskContext
from src.risk.models import LossLimit, PositionLimit, RiskRule, TrailingStopConfig
from src.risk.repository import RiskRuleRepository
from src.risk_service.service import RiskService
from tests.risk.conftest import DummyPublisher


@pytest.mark.anyio("asyncio")
async def test_service_tracks_account_and_orders_flow(
    dummy_publisher: DummyPublisher,
    risk_repository: RiskRuleRepository,
    risk_settings_factory,
) -> None:
    settings = risk_settings_factory(publish_metrics=True)
    service = RiskService(
        settings=settings, publisher=dummy_publisher, repository=risk_repository
    )
    await service.startup()

    rule = RiskRule(
        rule_id="intraday-risk",
        symbol="ES",
        position_limit=PositionLimit(max_net=1),
        loss_limit=LossLimit(max_unrealized=30.0),
    )
    persisted_rule = await service.upsert_rule(rule)

    # Orders service submits a BUY order which breaches position limit.
    decision = await service.evaluate_order(
        OrderEvaluationContext(
            symbol="ES",
            side=OrderSide.BUY,
            quantity=2,
            current_position=0,
        )
    )
    assert decision.permitted is False
    assert decision.events[0].rule_id == persisted_rule.rule_id

    # Account snapshot indicates a floating loss that also breaches the loss guard.
    events = await service.evaluate_position(
        PositionRiskContext(
            symbol="ES",
            quantity=2,
            avg_cost=100.0,
            market_price=80.0,
        )
    )
    assert events
    assert events[0].rule_id == persisted_rule.rule_id

    snapshot = await service.performance_snapshot()
    assert snapshot.total_events == 3
    assert snapshot.events_by_level["critical"] == 2
    assert snapshot.events_by_level["warning"] == 1
    assert snapshot.actions["block_order"] == 1
    assert snapshot.actions["reduce_position"] == 1
    assert snapshot.actions["close_position"] == 1
    assert snapshot.tracked_metrics["unrealized_pnl"] == pytest.approx(-40.0)

    # Verify events are kept in reverse chronological order.
    recent = await service.list_recent_events(limit=1)
    assert len(recent) == 1
    assert recent[0].message.startswith("Unrealized loss")

    counts = Counter(channel for channel, _ in dummy_publisher.messages)
    assert counts[settings.alerts_channel] == 3
    assert counts[settings.metrics_channel] == 2

    await service.shutdown()


@pytest.mark.anyio("asyncio")
async def test_service_recovers_state_after_rule_restart(
    dummy_publisher: DummyPublisher,
    risk_repository: RiskRuleRepository,
    risk_settings_factory,
) -> None:
    settings = risk_settings_factory(publish_metrics=False)
    service = RiskService(
        settings=settings, publisher=dummy_publisher, repository=risk_repository
    )

    trailing_rule = RiskRule(
        rule_id="trail",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=2.0),
    )

    await service.startup()
    stored_rule = await service.upsert_rule(trailing_rule)

    # Warm up the rule to record an initial peak and trigger a stop.
    await service.evaluate_position(
        PositionRiskContext(symbol="CL", quantity=1, avg_cost=100.0, market_price=105.0)
    )
    triggered = await service.evaluate_position(
        PositionRiskContext(symbol="CL", quantity=1, avg_cost=100.0, market_price=101.9)
    )
    assert triggered

    # Remove the rule to simulate a restart/resync and verify state is cleared.
    await service.remove_rule(stored_rule.rule_id)
    recreated_rule = await service.upsert_rule(trailing_rule)

    # First evaluation after restart should only capture the new peak without firing events.
    warmup = await service.evaluate_position(
        PositionRiskContext(symbol="CL", quantity=1, avg_cost=100.0, market_price=104.5)
    )
    assert warmup == ()

    # Subsequent retrace beyond the configured distance should trigger a new event.
    events = await service.evaluate_position(
        PositionRiskContext(symbol="CL", quantity=1, avg_cost=100.0, market_price=102.0)
    )
    assert events
    assert events[0].rule_id == recreated_rule.rule_id

    await service.shutdown()

    # Only alerts should be published because metrics are disabled.
    assert all(channel == settings.alerts_channel for channel, _ in dummy_publisher.messages)


@pytest.mark.anyio("asyncio")
async def test_service_startup_loads_persisted_rules(
    dummy_publisher: DummyPublisher,
    risk_repository: RiskRuleRepository,
    risk_settings_factory,
) -> None:
    initial_service = RiskService(
        settings=risk_settings_factory(),
        publisher=dummy_publisher,
        repository=risk_repository,
    )
    await initial_service.startup()
    persisted_rule = await initial_service.upsert_rule(
        RiskRule(
            rule_id="persisted",
            symbol="ES",
            position_limit=PositionLimit(max_net=3),
        )
    )
    await initial_service.shutdown()

    # Instantiate a new service instance sharing the same repository.
    reloaded_service = RiskService(
        settings=risk_settings_factory(),
        publisher=dummy_publisher,
        repository=risk_repository,
    )
    await reloaded_service.startup()
    restored = await reloaded_service.get_rule(persisted_rule.rule_id)
    assert restored is not None
    assert restored.position_limit is not None
    assert restored.position_limit.max_net == 3
    await reloaded_service.shutdown()
