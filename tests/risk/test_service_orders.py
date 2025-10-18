from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

from src.orders.models import OrderSide, OrderSource
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel, RiskRule
from src.risk_service.service import RiskService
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


def _sample_event(quantity: float = 1.0) -> RiskEvent:
    return RiskEvent(
        rule_id="risk-rule",
        symbol="ES",
        message="Reduce position",
        level=RiskEventLevel.WARNING,
        created_at=datetime.now(timezone.utc),
        metrics=None,
        actions=(
            RiskAction(
                action=RiskActionType.REDUCE_POSITION,
                symbol="ES",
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
            rule_id="risk-rule",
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
    assert submission.rule_id == "risk-rule"
    assert submission.strategy_name == "ES Max Exposure Limit"
    assert submission.notes is not None
    assert "ES Max Exposure Limit" in submission.notes
    assert "Reduce position" in submission.notes
    assert not service._order_queue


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
