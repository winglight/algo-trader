from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

from src.orders.models import OrderSide, OrderSource
from src.risk.engine import PositionRiskContext
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel, RiskRule
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.strategy.orders_client import OrderSubmissionRequest, OrdersClientUnavailable


@dataclass(slots=True)
class _StubOrdersClient:
    fail_next: bool = False
    submissions: list[OrderSubmissionRequest] = field(default_factory=list, init=False)
    attempts: int = 0

    async def submit_order(self, submission: OrderSubmissionRequest) -> dict[str, object]:
        self.attempts += 1
        if self.fail_next:
            self.fail_next = False
            raise OrdersClientUnavailable("temporary")
        self.submissions.append(submission)
        return {"order": {"id": "test"}}


def _sample_event(
    quantity: float = 1.0,
    symbol: str = "ES",
    *,
    action_type: RiskActionType = RiskActionType.REDUCE_POSITION,
) -> RiskEvent:
    return RiskEvent(
        rule_id="risk-rule",
        symbol=symbol,
        message="Reduce position",
        level=RiskEventLevel.WARNING,
        created_at=datetime.now(timezone.utc),
        metrics=None,
        actions=(
            RiskAction(
                action=action_type,
                symbol=symbol,
                side=OrderSide.SELL,
                quantity=quantity,
                description="Reduce position to comply with limit",
            ),
        ),
    )


@pytest.mark.anyio("asyncio")
async def test_risk_service_dispatches_orders_when_actions_present(
    risk_settings_factory,
) -> None:
    client = _StubOrdersClient()
    service = RiskService(settings=risk_settings_factory(), orders_client=client)
    service.engine.upsert_rule(
        RiskRule(
            id="risk-rule",
            symbol="ES",
            notes="ES Max Exposure Limit",
            rule_type="exposure",
        )
    )

    await service._handle_events((_sample_event(),))

    assert client.submissions
    submission = client.submissions[0]
    assert submission.symbol == "ES"
    assert submission.quantity == pytest.approx(1.0)
    assert submission.order_source is OrderSource.RISK
    assert submission.rule_id == "SL"
    assert submission.strategy_name == "ES Max Exposure Limit"
    assert submission.notes is not None
    assert "ES Max Exposure Limit" in submission.notes
    assert "Reduce position" in submission.notes
    assert not service._order_queue
    stored_rule = service.engine.get_rule("risk-rule")
    assert stored_rule is not None
    assert stored_rule.enabled


def _close_event(quantity: float = 1.0, symbol: str = "ES") -> RiskEvent:
    return RiskEvent(
        rule_id="risk-rule",
        symbol=symbol,
        message="Close position",
        level=RiskEventLevel.CRITICAL,
        created_at=datetime.now(timezone.utc),
        metrics=None,
        actions=(
            RiskAction(
                action=RiskActionType.CLOSE_POSITION,
                symbol=symbol,
                side=OrderSide.SELL,
                quantity=quantity,
                description="Close position due to risk limit",
            ),
        ),
    )


@pytest.mark.anyio("asyncio")
async def test_risk_service_deactivates_rule_after_close_action(
    risk_settings_factory,
) -> None:
    client = _StubOrdersClient()
    service = RiskService(settings=risk_settings_factory(), orders_client=client)
    service.engine.upsert_rule(
        RiskRule(
            id="risk-rule",
            symbol="ES",
            notes="ES Max Exposure Limit",
            rule_type="exposure",
        )
    )

    await service._handle_events((_close_event(),))

    stored_rule = service.engine.get_rule("risk-rule")
    assert stored_rule is not None
    assert not stored_rule.enabled


@pytest.mark.anyio("asyncio")
async def test_risk_service_retries_orders_on_transient_failure(
    risk_settings_factory,
) -> None:
    client = _StubOrdersClient(fail_next=True)
    service = RiskService(settings=risk_settings_factory(), orders_client=client)

    await service._handle_events((_sample_event(2.0),))

    assert client.attempts == 1
    assert not client.submissions
    assert len(service._order_queue) == 1

    await service._handle_events(())

    assert client.attempts == 2
    assert len(client.submissions) == 1
    assert client.submissions[0].quantity == pytest.approx(2.0)
    assert not service._order_queue


@pytest.mark.anyio("asyncio")
async def test_risk_service_deactivates_rule_after_close_event(
    risk_settings_factory,
) -> None:
    client = _StubOrdersClient()
    service = RiskService(settings=risk_settings_factory(), orders_client=client)
    rule = RiskRule(
        id="risk-rule",
        symbol="ES",
        notes="ES Max Exposure Limit",
        rule_type="exposure",
    )
    service.engine.upsert_rule(rule)

    close_event = _sample_event(action_type=RiskActionType.CLOSE_POSITION)

    def _mock_evaluate_position(_: PositionRiskContext) -> tuple[RiskEvent, ...]:
        return (close_event,)

    service.engine.evaluate_position = _mock_evaluate_position  # type: ignore[method-assign]

    context = PositionRiskContext(symbol="ES", quantity=5.0, avg_cost=100.0)

    events = await service.evaluate_position(context)

    assert events == (close_event,)
    assert client.submissions
    assert not service._order_queue

    stored_rule = service.engine.get_rule("risk-rule")
    assert stored_rule is not None
    assert not stored_rule.enabled


@pytest.mark.anyio("asyncio")
async def test_risk_service_includes_position_metadata_in_orders(
    risk_settings_factory,
) -> None:
    client = _StubOrdersClient()
    state_store = RiskStateStore()
    await state_store.update_positions(
        {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1.0,
                    "avg_cost": 20000,
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                    "account": "DU12345",
                }
            ],
        }
    )

    service = RiskService(
        settings=risk_settings_factory(),
        orders_client=client,
        state_store=state_store,
    )
    service.engine.upsert_rule(
        RiskRule(
            id="risk-rule",
            symbol="MNQ",
            notes="MNQ Risk Rule",
            rule_type="fixed",
        )
    )

    await service._handle_events((_sample_event(symbol="MNQ"),))

    assert client.submissions
    submission = client.submissions[0]
    assert submission.sec_type == "FUT"
    assert submission.exchange == "CME"
    assert submission.currency == "USD"
    assert submission.account == "DU12345"


@pytest.mark.anyio("asyncio")
async def test_risk_service_deduplicates_orders_per_rule(risk_settings_factory) -> None:
    client = _StubOrdersClient()
    service = RiskService(settings=risk_settings_factory(), orders_client=client)
    service.engine.upsert_rule(
        RiskRule(
            id="risk-rule",
            symbol="ES",
            notes="ES Risk Rule",
            rule_type="composite",
        )
    )

    event1 = _sample_event()
    event2 = _sample_event()

    await service._handle_events((event1, event2))

    assert len(client.submissions) == 1
