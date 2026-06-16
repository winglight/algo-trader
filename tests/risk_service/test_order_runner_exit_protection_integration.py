from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.common.orders import OrderSide
from src.orders.models import OrderType
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService, _PendingOrder


class _OrdersClient:
    def __init__(self) -> None:
        self.cancellations: list[dict] = []

    async def cancel_order(self, **payload):
        self.cancellations.append(payload)
        return {"id": payload.get("id"), "status": "Cancelled"}


def _order_spec() -> dict:
    return {
        "schemaVersion": "order.v2",
        "orderSpecId": "order.mnq.exit.v1",
        "enabled": True,
        "defaults": {"orderType": "limit", "timeInForce": "DAY"},
        "capabilities": {"allowedOrderTypes": ["MKT", "LMT"]},
        "exitProtection": {
            "enabled": True,
            "tickSize": 0.25,
            "trigger": {"mode": "pre_cross", "preExitTicks": 4},
            "execution": {
                "primaryOrderType": "LMT",
                "maxInitialSlippageTicks": 8,
                "retry": {
                    "enabled": True,
                    "timeoutMs": 400,
                    "maxAttempts": 3,
                    "widenTicksPerAttempt": 4,
                },
                "marketFallback": {"enabled": False, "requiresHumanReview": True},
            },
        },
    }


def _live_settings(**overrides) -> RiskServiceSettings:
    return RiskServiceSettings(
        order_runner_exit_protection_enabled=True,
        order_runner_exit_protection_shadow_mode=False,
        **overrides,
    )


def _event(order_spec: dict | None = None, *, attempt: int = 1) -> RiskEvent:
    metrics = {
        "origin_strategy_id": "spec-deployment:1",
        "origin_metrics_owner_id": "spec-deployment:1",
        "decision_trace_id": "dt-1",
        "ee_rule_id": "strategy_ee",
        "market_price": 30929.25,
        "target_price": 30931.5,
        "stop_threshold": 30931.5,
        "position_side": "long",
        "order_runner_attempt": attempt,
    }
    if order_spec is not None:
        metrics["order_spec"] = order_spec
    return RiskEvent(
        rule_id="spec-ee:1:strategy_ee",
        symbol="MNQ",
        message="Strategy EE strategy_ee requested EXIT_POSITION: current_stop_crossed",
        level=RiskEventLevel.CRITICAL,
        created_at=datetime.now(timezone.utc),
        metrics=metrics,
        actions=(
            RiskAction(
                action=RiskActionType.CLOSE_POSITION,
                symbol="MNQ",
                side=OrderSide.SELL,
                quantity=4,
                description="current_stop_crossed",
            ),
        ),
    )


def test_spec_ee_exit_uses_order_runner_limit_when_order_spec_is_present() -> None:
    service = RiskService(_live_settings())
    event = _event(_order_spec())
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_type is OrderType.LIMIT
    assert submission.limit_price == 30929.5
    assert submission.stop_price is None
    assert submission.exec_plan_id
    assert submission.order_spec_id == "order.mnq.exit.v1"
    assert submission.pricing_policy == "order_runner_exit_protection"
    metadata = submission.raw_payload["metadata"]
    assert metadata["order_runner"] is True
    assert metadata["target_stop_price"] == 30931.5
    assert metadata["attempt"] == 1


def test_spec_ee_exit_without_order_spec_keeps_legacy_market_submission() -> None:
    service = RiskService(RiskServiceSettings())
    event = _event(None)
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_type is OrderType.MARKET
    assert submission.limit_price is None
    assert submission.exec_plan_id is None


def test_order_runner_retry_attempt_widens_limit_without_market_fallback() -> None:
    service = RiskService(_live_settings())
    event = _event(_order_spec(), attempt=2)
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_type is OrderType.LIMIT
    assert submission.limit_price == 30928.5
    metadata = submission.raw_payload["metadata"]
    assert metadata["attempt"] == 2
    assert metadata["fallback_used"] is False


def test_order_runner_blocks_market_fallback_when_review_is_required() -> None:
    service = RiskService(_live_settings())
    spec = _order_spec()
    spec["exitProtection"]["execution"]["marketFallback"]["enabled"] = True
    event = _event(spec, attempt=4)
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is None


def test_order_runner_submission_ack_updates_active_execution_state() -> None:
    service = RiskService(_live_settings())
    event = _event(_order_spec())
    action = event.actions[0]
    submission = service._build_order_submission(event, action)
    assert submission is not None

    service._record_order_runner_submission_ack(
        pending=_PendingOrder(event=event, action=action, submission=submission),
        order_id=42,
        order_status="Submitted",
    )

    state = next(iter(service._order_runner_exit_states.values()))
    assert state.plan_id == submission.exec_plan_id
    assert state.order_id == 42
    assert state.client_order_id == submission.client_order_id
    audit = service._order_runner_execution_audit[submission.exec_plan_id]
    assert audit.status == "submitted"
    assert audit.order_id == 42
    assert audit.client_order_id == submission.client_order_id


@pytest.mark.asyncio
async def test_retry_attempt_cancels_previous_runner_order_before_replace() -> None:
    service = RiskService(_live_settings())
    first_event = _event(_order_spec(), attempt=1)
    first_action = first_event.actions[0]
    first_submission = service._build_order_submission(first_event, first_action)
    assert first_submission is not None
    service._record_order_runner_submission_ack(
        pending=_PendingOrder(event=first_event, action=first_action, submission=first_submission),
        order_id=42,
        order_status="Submitted",
    )

    second_event = _event(_order_spec(), attempt=2)
    second_action = second_event.actions[0]
    second_submission = service._build_order_submission(second_event, second_action)
    assert second_submission is not None
    metadata = second_submission.raw_payload["metadata"]
    assert metadata["cancel_previous_order_id"] == 42

    client = _OrdersClient()
    cancelled = await service._cancel_previous_order_runner_exit_order(
        client,
        _PendingOrder(event=second_event, action=second_action, submission=second_submission),
    )

    assert cancelled is True
    assert client.cancellations == [
        {
            "id": 42,
            "client_order_id": first_submission.client_order_id,
            "reason": "order_runner_replace",
        }
    ]


def test_order_runner_feature_flag_disabled_keeps_legacy_market_submission() -> None:
    service = RiskService(RiskServiceSettings(order_runner_exit_protection_enabled=False))
    event = _event(_order_spec())
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_type is OrderType.MARKET
    assert submission.exec_plan_id is None


def test_order_runner_shadow_mode_generates_plan_without_submission() -> None:
    service = RiskService(
        RiskServiceSettings(
            order_runner_exit_protection_enabled=True,
            order_runner_exit_protection_shadow_mode=True,
            order_runner_exit_protection_symbol_allowlist=("MNQ",),
        )
    )
    event = _event(_order_spec())
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is None
    assert any(item["event"] == "order_runner.exit.shadow_planned" for item in service._exit_logs)


def test_order_runner_symbol_allowlist_miss_keeps_legacy_market_submission() -> None:
    service = RiskService(
        RiskServiceSettings(
            order_runner_exit_protection_enabled=True,
            order_runner_exit_protection_shadow_mode=False,
            order_runner_exit_protection_symbol_allowlist=("MES",),
        )
    )
    event = _event(_order_spec())
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_type is OrderType.MARKET
    assert submission.exec_plan_id is None


def test_order_runner_deployment_allowlist_hit_enables_live_limit_submission() -> None:
    service = RiskService(
        RiskServiceSettings(
            order_runner_exit_protection_enabled=True,
            order_runner_exit_protection_shadow_mode=False,
            order_runner_exit_protection_deployment_allowlist=("1",),
        )
    )
    event = _event(_order_spec())
    event.metrics["deployment_id"] = 1
    action = event.actions[0]

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_type is OrderType.LIMIT
    assert submission.limit_price == 30929.5
    assert submission.exec_plan_id is not None


@pytest.mark.asyncio
async def test_order_runner_fill_audit_updates_exit_summary_slippage() -> None:
    service = RiskService(_live_settings())
    event = _event(_order_spec())
    action = event.actions[0]
    submission = service._build_order_submission(event, action)
    assert submission is not None

    recorded = service.record_order_runner_fill(
        {
            "symbol": "MNQ",
            "exec_plan_id": submission.exec_plan_id,
            "fill_price": 30929.25,
            "filled_quantity": 4,
            "metadata": submission.raw_payload["metadata"],
            "pricing_trace_json": submission.pricing_trace_json,
        }
    )

    assert recorded is True
    summary = await service.exit_engine_summary(symbol="MNQ", include_details=True)
    item = summary["items"][0]
    runner_summary = item["orderRunnerExitProtection"]
    assert runner_summary["planned"] == 1
    assert runner_summary["filled"] == 1
    assert runner_summary["avgRealizedSlippageTicks"] == 9.0
    assert runner_summary["latest"][0]["filledPrice"] == 30929.25


def test_order_runner_market_fallback_requires_recorded_approval() -> None:
    service = RiskService(_live_settings())
    spec = _order_spec()
    spec["exitProtection"]["execution"]["marketFallback"]["enabled"] = True
    event = _event(spec, attempt=4)
    action = event.actions[0]

    assert service._build_order_submission(event, action) is None

    approval = service.approve_order_runner_market_fallback(
        intent_id="dt-1",
        approved_by="operator",
        reason="manual emergency approval",
        symbol="MNQ",
        order_spec_id="order.mnq.exit.v1",
    )
    assert approval["intentId"] == "dt-1"

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_type is OrderType.MARKET
    metadata = submission.raw_payload["metadata"]
    assert metadata["fallback_used"] is True
    assert service.list_order_runner_market_fallback_approvals()[0]["approvedBy"] == "operator"
