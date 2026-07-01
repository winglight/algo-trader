from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.orders import OrderListResponse, OrderRecordPayload
from src.server.risk import (
    RiskEventsResponse,
    RiskPerformanceSummary,
    RiskRuleListResponse,
    RiskRulePayload,
)
from src.server.routes import orders as orders_routes
from src.server.routes import risk as risk_routes
from src.server.security import AuthenticatedUser, get_current_user
from src.strategy.routes import _compact_strategy_payload
from src.strategy_spec_service.schemas import StrategySpecDeploymentListItem


def _user() -> AuthenticatedUser:
    now = datetime.now(timezone.utc)
    return AuthenticatedUser(
        username="tester",
        roles=(),
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
    )


def test_gateway_order_list_omits_notes() -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)
    app.dependency_overrides[get_current_user] = _user

    class _OrdersClient:
        async def list_orders(self, _params):
            return OrderListResponse(
                items=[
                    OrderRecordPayload(
                        id=1,
                        symbol="MNQ",
                        status="Filled",
                        notes="large detail-only notes",
                    )
                ],
                total=1,
                page=1,
                page_size=100,
                has_next=False,
            )

    app.state.orders_client = _OrdersClient()

    response = TestClient(app).get("/orders", params={"page": 1, "page_size": 100})

    assert response.status_code == 200
    assert "notes" not in response.json()["items"][0]


def test_gateway_risk_overview_omits_rule_notes() -> None:
    app = FastAPI()
    app.include_router(risk_routes.router)
    app.dependency_overrides[get_current_user] = _user

    class _RiskClient:
        async def list_rules(self):
            return RiskRuleListResponse(
                items=[
                    RiskRulePayload(
                        id="rule-1",
                        symbol="MNQ",
                        notes="large detail-only notes",
                    ),
                    RiskRulePayload(
                        id="legacy-global",
                        symbol=None,
                        enabled=False,
                        rule_type="fixed",
                        notes="old global risk rule",
                    ),
                    RiskRulePayload(
                        id="template-1",
                        symbol=None,
                        enabled=False,
                        rule_type="exit_template",
                        notes="exit template",
                    ),
                ]
            )

        async def metrics_summary(self):
            return RiskPerformanceSummary(
                total_events=0,
                events_by_level={},
                actions={},
            )

        async def list_events(self, *, limit):
            return RiskEventsResponse(items=[])

    app.state.risk_client = _RiskClient()

    response = TestClient(app).get("/risk/overview", params={"limit": 30})

    assert response.status_code == 200
    items = response.json()["rules"]["items"]
    assert [item["id"] for item in items] == ["rule-1", "template-1"]
    assert "notes" not in items[0]


def test_compact_strategy_payload_omits_parameters() -> None:
    payload = {
        "id": 7,
        "name": "mnq-candle",
        "parameters": [
            {"name": "symbol", "value": "MNQ"},
            {"name": "slow_lookback", "value": 200},
        ],
        "metrics": {"trades": 3},
    }

    compact = _compact_strategy_payload(payload, sections={"metrics"})

    assert compact["id"] == 7
    assert "parameters" not in compact
    assert compact["metrics"] == {"trades": 3}


def test_spec_deployment_list_item_omits_card_hidden_fields() -> None:
    item = StrategySpecDeploymentListItem.model_validate(
        {
            "deployment_id": 8,
            "package_id": 2,
            "version_id": 3,
            "package_key": "spec.mnq",
            "package_name": "MNQ Spec",
            "deployment_version": 1,
            "version_no": 4,
            "version_label": "v4",
            "runtime_profile_key": "live",
            "status": "running",
            "subscription_bindings": [{"subscriptionId": "MNQ|bar_5m"}],
            "runtime_log_groups": {"items": [{"message": "too large for cards"}]},
            "runtimeLogGroups": {"items": [{"message": "too large for cards"}]},
        }
    )

    payload = item.model_dump(mode="json", by_alias=True)

    assert payload["deploymentId"] == 8
    assert "subscriptionBindings" not in payload
    assert "runtimeLogGroups" not in payload
